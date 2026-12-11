# -*- coding: utf-8 -*-
"""منزّل الفيديوهات - a small phone-first video downloader (Flask + yt-dlp).

Single user, no accounts, no database. Deployable to Render (Dockerfile +
render.yaml) and runnable locally on Windows (start.bat).
"""
from __future__ import annotations

import os
import re
import shutil
import socket
import threading
import time
import uuid
import webbrowser
from collections import deque
from pathlib import Path
from urllib.parse import quote

import yt_dlp
from flask import Flask, Response, abort, jsonify, render_template, request, send_file

APP_DIR = Path(__file__).resolve().parent
DOWNLOAD_DIR = Path(os.environ.get("DOWNLOAD_DIR") or (APP_DIR / "downloads"))
DOWNLOAD_DIR.mkdir(parents=True, exist_ok=True)

# ---------------------------------------------------------------- settings ---
HOSTED = bool(os.environ.get("RENDER") or os.environ.get("HOSTED"))  # no local browser to read cookies from
MAX_CONCURRENT = int(os.environ.get("MAX_CONCURRENT_DOWNLOADS", "2"))
MAX_FILE_MB = int(os.environ.get("MAX_FILE_MB", "400"))
FILE_TTL_SECONDS = int(os.environ.get("FILE_TTL_SECONDS", "900"))      # temp files live 15 min
MAX_COOKIE_BYTES = 512 * 1024

RATE_LIMITS = {                # (max requests, window seconds)
    "info": (40, 600),
    "download": (8, 900),
}

QUALITY_FORMATS = {
    "best": "bv*+ba/b",
    "1080": "bv*[height<=1080]+ba/b[height<=1080]/bv*+ba/b",
    "720": "bv*[height<=720]+ba/b[height<=720]/bv*+ba/b",
    "audio": "ba/b",
    "small": "w",          # smallest video format the site offers (Facebook sd, etc.)
}
QUALITY_LABELS = {
    "best": "أعلى جودة متاحة",
    "1080": "1080p",
    "720": "720p",
    "audio": "صوت فقط MP3",
    "small": "جودة أقل (ملف أصغر)",
}
BROWSERS = {"chrome", "edge", "firefox", "brave", "opera", "vivaldi", "chromium"}

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 2 * 1024 * 1024

jobs: dict[str, dict] = {}
jobs_lock = threading.Lock()
active_jobs = 0
active_lock = threading.Lock()
hits: dict[tuple[str, str], deque] = {}
hits_lock = threading.Lock()

# ------------------------------------------------- hosted cookie firewall ---
# The hosted copy is public and has no login of its own, so session cookies are
# never accepted there: they are account credentials. Any request that carries
# cookie data is refused before it reaches a route, and the payload is neither
# stored, logged nor echoed back. The local Windows copy may still read cookies
# from the user's own browser (they never leave that machine).
COOKIE_REJECT_MESSAGE = (
    "التطبيق ده مش بيستقبل كوكيز. الكوكيز دي بيانات تسجيل دخول لحسابك ومش بتتبعت هنا خالص. "
    "لو الفيديو محتاج تسجيل دخول، نزّله من نسخة اللابتوب."
)
COOKIE_FILE_MARKERS = ("netscape http cookie file", "# http cookie file")


def looks_like_cookie_text(value) -> bool:
    """True for a pasted cookies.txt body (Netscape format), whatever field it came in."""
    if not isinstance(value, str) or not value.strip():
        return False
    text = value[:MAX_COOKIE_BYTES + 4096]
    low = text.lower()
    if any(marker in low for marker in COOKIE_FILE_MARKERS):
        return True
    for line in text.splitlines()[:60]:
        parts = line.split("\t")
        if len(parts) >= 6 and parts[1].strip().upper() in ("TRUE", "FALSE"):
            return True
    return False


def request_carries_cookies() -> bool:
    """True when a request tries to hand us cookie data at all."""
    for key in request.args:
        if "cookie" in key.lower():
            return True
    data = request.get_json(silent=True)
    if isinstance(data, dict):
        for key, value in data.items():
            if "cookie" in str(key).lower() or looks_like_cookie_text(value):
                return True
    if request.form:
        for key, value in request.form.items():
            if "cookie" in str(key).lower() or looks_like_cookie_text(value):
                return True
    raw = request.get_data(cache=True, as_text=True) or ""
    return looks_like_cookie_text(raw)


@app.before_request
def reject_cookies_when_hosted():
    if HOSTED and request_carries_cookies():
        return jsonify(error=COOKIE_REJECT_MESSAGE), 400
    return None


def find_ffmpeg() -> tuple[str | None, str]:
    """Return (binary path, where it came from).

    The pip package imageio-ffmpeg ships its own ffmpeg binary inside the wheel,
    so this works on a host with no apt and no system ffmpeg at all (Render,
    Windows, a bare container). A system ffmpeg is only a last resort.
    """
    env_path = os.environ.get("FFMPEG_PATH")
    if env_path and Path(env_path).is_file():
        return env_path, "env:FFMPEG_PATH"
    try:
        import imageio_ffmpeg

        exe = imageio_ffmpeg.get_ffmpeg_exe()
        if exe and Path(exe).is_file():
            return exe, "pip:imageio-ffmpeg"
    except Exception:
        pass
    exe = shutil.which("ffmpeg")
    if exe:
        return exe, "system"
    return None, "none"


FFMPEG_PATH, FFMPEG_SOURCE = find_ffmpeg()


# --------------------------------------------------------------- utilities ---
def client_ip() -> str:
    fwd = request.headers.get("X-Forwarded-For", "")
    if fwd:
        return fwd.split(",")[0].strip()
    return request.remote_addr or "unknown"


def rate_limited(bucket: str) -> bool:
    limit, window = RATE_LIMITS[bucket]
    key = (client_ip(), bucket)
    now = time.time()
    with hits_lock:
        q = hits.setdefault(key, deque())
        while q and now - q[0] > window:
            q.popleft()
        if len(q) >= limit:
            return True
        q.append(now)
        if len(hits) > 5000:  # keep the dict from growing forever
            for k in [k for k, v in hits.items() if not v or now - v[-1] > window]:
                hits.pop(k, None)
    return False


def normalize_browser(value) -> str | None:
    if not value:
        return None
    value = str(value).strip().lower()
    return value if value in BROWSERS else None


def normalize_url(value: str) -> str:
    url = (value or "").strip().strip('"').strip("'")
    if url and not re.match(r"^https?://", url, re.I):
        url = "https://" + url
    return url[:2000]


def cookie_file_from(text: str | None) -> tuple[str | None, str | None]:
    """Validate pasted cookies.txt and write it to a temp file. Returns (path, error)."""
    if not text or not text.strip():
        return None, None
    raw = text.strip()
    if len(raw.encode("utf-8")) > MAX_COOKIE_BYTES:
        return None, "ملف الكوكيز كبير أوي."
    looks_netscape = "\t" in raw and ("cookie" in raw.lower() or raw.lstrip().startswith("#"))
    if not looks_netscape:
        return None, ("صيغة الكوكيز مش مفهومة. لازم تكون ملف cookies.txt بصيغة Netscape "
                      "(سطور مفصولة بـ Tab).")
    path = DOWNLOAD_DIR / f".cookies-{uuid.uuid4().hex[:10]}.txt"
    path.write_text(raw + "\n", encoding="utf-8")
    return str(path), None


def build_opts(cookies_browser: str | None = None, cookiefile: str | None = None,
               extra: dict | None = None) -> dict:
    opts = {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "noprogress": True,
        "socket_timeout": 30,
        "retries": 3,
        "extractor_retries": 2,
        "max_filesize": MAX_FILE_MB * 1024 * 1024,
        "consoletitle": False,
        "nocheckcertificate": False,
        "geo_bypass": True,
    }
    if FFMPEG_PATH:
        opts["ffmpeg_location"] = FFMPEG_PATH
    if cookies_browser:
        opts["cookiesfrombrowser"] = (cookies_browser,)
    if cookiefile and not HOSTED:
        opts["cookiefile"] = cookiefile
    if extra:
        opts.update(extra)
    return opts


def friendly_error(exc: Exception, browser: str | None = None) -> str:
    msg = re.sub(r"^ERROR:\s*", "", str(exc)).strip()
    low = msg.lower()
    if "sign in to confirm" in low or "not a bot" in low:
        if HOSTED:
            return ("الموقع طالب تأكيد إنك مش بوت، وده مش بيعدّي من النسخة الأونلاين. "
                    "نزّل الفيديو من نسخة اللابتوب.")
        return ("الموقع طالب تأكيد إنك مش بوت. جرّب من تاني بعد شوية، أو استخدم كوكيز "
                "حسابك من المتصفح، أو نزّل الفيديو من نسخة اللابتوب.")
    if "larger than max-filesize" in low or "max-filesize" in low or "too large" in low:
        return f"الفيديو أكبر من الحد المسموح ({MAX_FILE_MB} ميجا). جرّب جودة أقل أو الصوت فقط."
    if "failed to decrypt" in low or "dpapi" in low or "keyring" in low:
        return ("مش قادر أقرا كوكيز المتصفح. اقفل المتصفح خالص وجرّب تاني، أو جرّب Firefox، "
                "أو استخدم ملف cookies.txt.")
    if "cookiefile" in low or ("cookie" in low and "file" in low):
        return "ملف الكوكيز فيه مشكلة. جرّب تصدّره تاني من المتصفح."
    if "could not find" in low and "cookies" in low:
        return "مش لاقي كوكيز المتصفح ده. افتحه، سجّل دخول على الموقع، وبعدين جرّب تاني."
    if "login" in low or "logged-in" in low or "authentication" in low or "cookies" in low \
            or "rate-limit" in low or "empty media response" in low:
        if HOSTED:
            return ("الفيديو ده محتاج تسجيل دخول، والنسخة الأونلاين مش بتاخد كوكيز حسابك. "
                    "نزّله من نسخة اللابتوب.")
        return ("الفيديو ده محتاج تسجيل دخول. علّم على \"اقرا الكوكيز من المتصفح\" تحت، "
                "أو نزّله من نسخة اللابتوب.")
    if "private" in low:
        return "الفيديو خاص (Private). الحسابات الخاصة مش بتتحمّل."
    if "unsupported url" in low:
        return "اللينك ده مش مدعوم. جرّب لينك فيديو من فيسبوك أو إنستجرام أو تيك توك أو يوتيوب."
    if "unable to download webpage" in low or "timed out" in low or "connection" in low \
            or "getaddrinfo" in low or "ssl" in low:
        return "مشكلة في الاتصال بالموقع. جرّب تاني بعد شوية."
    if "video unavailable" in low or "not available" in low or "404" in low or "removed" in low:
        return "الفيديو مش متاح (اتشال أو اللينك غلط)."
    if "requested format is not available" in low:
        return "الجودة اللي اخترتها مش متاحة للفيديو ده. جرّب \"أعلى جودة متاحة\"."
    if "ffmpeg" in low:
        return "مشكلة في ffmpeg (بيستخدم في دمج الصوت مع الصورة). جرّب تاني."
    return "حصل خطأ: " + (msg[:300] if msg else "غير معروف")


def sweep_files() -> None:
    """Delete finished job files (and stray cookie files) older than the TTL."""
    now = time.time()
    for p in DOWNLOAD_DIR.glob("*"):
        try:
            if not p.is_file():
                continue
            age = now - p.stat().st_mtime
            if p.name.startswith(".cookies-") and age > 300:
                p.unlink()
            elif age > FILE_TTL_SECONDS:
                p.unlink()
        except OSError:
            pass
    with jobs_lock:
        for jid in [k for k, v in jobs.items() if now - v["created"] > FILE_TTL_SECONDS * 2]:
            jobs.pop(jid, None)


def sweeper() -> None:
    while True:
        time.sleep(120)
        sweep_files()


# ------------------------------------------------------------------- routes ---
@app.get("/")
def index():
    return render_template("index.html", hosted=HOSTED)


@app.get("/api/health")
def api_health():
    return jsonify(
        ok=True,
        hosted=HOSTED,
        accepts_cookies=not HOSTED,
        ffmpeg=bool(FFMPEG_PATH),
        ffmpeg_source=FFMPEG_SOURCE,
        ffmpeg_path=FFMPEG_PATH,
        yt_dlp=yt_dlp.version.__version__,
        max_file_mb=MAX_FILE_MB,
        file_ttl_minutes=FILE_TTL_SECONDS // 60,
    )


def is_video_format(f: dict) -> bool:
    """True for a format that carries video. Some sites (Facebook) report no codec at all."""
    vcodec = f.get("vcodec")
    if vcodec and vcodec != "none":
        return True
    if vcodec is None and f.get("acodec") in (None, "none") and \
            (f.get("ext") or "").lower() in ("mp4", "webm", "mkv", "mov", "avi", "flv", "3gp"):
        return True
    return False


def max_height_of(info: dict, video_fmts: list) -> int | None:
    heights = [f.get("height") for f in video_fmts if isinstance(f.get("height"), int)]
    if isinstance(info.get("height"), int):
        heights.append(info["height"])
    for f in video_fmts:
        res = f.get("resolution") or ""
        m = re.search(r"(\d{3,4})p", str(res))
        if m:
            heights.append(int(m.group(1)))
    return max(heights) if heights else None


@app.post("/api/info")
def api_info():
    if rate_limited("info"):
        return jsonify(error="طلبات كتير في وقت قصير. استنى دقيقة وجرّب تاني."), 429
    data = request.get_json(silent=True) or {}
    url = normalize_url(data.get("url", ""))
    browser = None if HOSTED else normalize_browser(data.get("cookies_browser"))
    cookiefile, cerr = (None, None) if HOSTED else cookie_file_from(data.get("cookies"))
    if cerr:
        return jsonify(error=cerr), 400
    if not url:
        return jsonify(error="حط لينك الفيديو الأول."), 400

    try:
        with yt_dlp.YoutubeDL(build_opts(browser, cookiefile)) as ydl:
            info = ydl.extract_info(url, download=False)
    except Exception as exc:  # noqa: BLE001 - surfaced to the user in Arabic
        return jsonify(error=friendly_error(exc, browser)), 400
    finally:
        if cookiefile:
            Path(cookiefile).unlink(missing_ok=True)

    if not info:
        return jsonify(error="مفيش معلومات عن الفيديو ده."), 400
    if info.get("_type") == "playlist":
        entries = [e for e in (info.get("entries") or []) if e]
        if not entries:
            return jsonify(error="اللينك ده مالقيتش فيه فيديو."), 400
        info = entries[0]

    formats = info.get("formats") or []
    video_fmts = [f for f in formats if is_video_format(f)]
    max_height = max_height_of(info, video_fmts)

    options = [{"key": "best", "label": QUALITY_LABELS["best"],
                "note": f"حتى {max_height}p" if max_height else "الأعلى المتاح"}]
    if max_height and max_height >= 1080:
        options.append({"key": "1080", "label": QUALITY_LABELS["1080"], "note": "Full HD"})
    if max_height and max_height >= 720:
        options.append({"key": "720", "label": QUALITY_LABELS["720"], "note": "HD"})
    if not max_height and len(video_fmts) >= 2:
        options.append({"key": "small", "label": QUALITY_LABELS["small"], "note": "أسرع تحميل"})
    options.append({"key": "audio", "label": QUALITY_LABELS["audio"], "note": "MP3"})

    thumb = info.get("thumbnail") or ""
    if not thumb:
        thumbs = info.get("thumbnails") or []
        if thumbs:
            thumb = thumbs[-1].get("url") or ""
    thumb_proxy = "/api/thumb?u=" + quote(thumb, safe="") if thumb else ""

    return jsonify(
        url=info.get("webpage_url") or url,
        title=info.get("title") or "فيديو",
        uploader=info.get("uploader") or info.get("channel") or "",
        duration=info.get("duration") or 0,
        extractor=info.get("extractor_key") or info.get("extractor") or "",
        thumbnail=thumb_proxy,
        max_height=max_height,
        options=options,
    )


@app.get("/api/thumb")
def api_thumb():
    import urllib.request

    src = request.args.get("u", "")
    if not src.lower().startswith(("http://", "https://")):
        abort(400)
    req = urllib.request.Request(src, headers={
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                      "(KHTML, like Gecko) Chrome/124.0 Safari/537.36",
        "Accept": "image/*,*/*",
    })
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            data = resp.read(6 * 1024 * 1024)
            ctype = resp.headers.get("Content-Type", "image/jpeg")
    except Exception:
        abort(404)
    return Response(data, mimetype=ctype, headers={"Cache-Control": "public, max-age=3600"})


def run_job(job: dict, cookiefile: str | None) -> None:
    global active_jobs
    outtmpl = str(DOWNLOAD_DIR / (job["id"] + ".%(ext)s"))

    def progress_hook(d):
        if d.get("status") == "downloading":
            total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
            done = d.get("downloaded_bytes") or 0
            job["status"] = "downloading"
            job["stage"] = "downloading"
            job["progress"] = round(min(99.0, done / total * 100), 1) if total else None
            job["downloaded"] = done
            job["speed"] = d.get("speed")
            job["eta"] = d.get("eta")
        elif d.get("status") == "finished":
            job["progress"] = 100
            job["status"] = "processing"
            job["stage"] = "processing"

    def pp_hook(_d):
        job["status"] = "processing"
        job["stage"] = "processing"

    extra = {
        "format": QUALITY_FORMATS[job["quality"]],
        "outtmpl": outtmpl,
        "merge_output_format": "mp4",
        "progress_hooks": [progress_hook],
        "postprocessor_hooks": [pp_hook],
        "overwrites": True,
        "windowsfilenames": True,
    }
    if job["quality"] == "audio":
        extra["postprocessors"] = [
            {"key": "FFmpegExtractAudio", "preferredcodec": "mp3", "preferredquality": "192"}
        ]
    else:
        extra["postprocessors"] = [{"key": "FFmpegVideoRemuxer", "preferedformat": "mp4"}]

    try:
        with yt_dlp.YoutubeDL(build_opts(job["browser"], cookiefile, extra)) as ydl:
            info = ydl.extract_info(job["url"], download=True) or {}
            if info.get("_type") == "playlist":
                entries = [e for e in (info.get("entries") or []) if e]
                info = entries[0] if entries else {}
            job["title"] = info.get("title") or job.get("title") or "فيديو"
    except Exception as exc:  # noqa: BLE001
        job["status"] = "error"
        job["error"] = friendly_error(exc, job["browser"])
        return
    finally:
        if cookiefile:
            Path(cookiefile).unlink(missing_ok=True)
        with active_lock:
            active_jobs = max(0, active_jobs - 1)

    files = [p for p in DOWNLOAD_DIR.glob(job["id"] + ".*") if p.is_file()]
    if not files:
        job["status"] = "error"
        job["error"] = "التحميل خلص بس الملف مش موجود. جرّب تاني."
        return
    preferred = [".mp4", ".mp3", ".m4a", ".webm", ".mkv", ".mov"]
    files.sort(key=lambda p: (preferred.index(p.suffix.lower())
                              if p.suffix.lower() in preferred else 99, len(p.name)))
    final = files[0]
    job["file"] = str(final)
    job["size"] = final.stat().st_size
    job["filename"] = safe_filename(job.get("title") or "video", final.suffix)
    job["status"] = "done"
    job["progress"] = 100
    job["stage"] = "done"


def safe_filename(title: str, suffix: str) -> str:
    name = re.sub(r'[\\/:*?"<>|\r\n\t]+', " ", title).strip()
    name = re.sub(r"\s+", " ", name)
    return (name[:90] or "video") + suffix


@app.post("/api/download")
def api_download():
    global active_jobs
    if rate_limited("download"):
        return jsonify(error="حمّلت كتير في وقت قصير. استنى ربع ساعة وجرّب تاني."), 429
    data = request.get_json(silent=True) or {}
    url = normalize_url(data.get("url", ""))
    quality = str(data.get("quality") or "best").lower()
    if quality not in QUALITY_FORMATS:
        quality = "best"
    browser = None if HOSTED else normalize_browser(data.get("cookies_browser"))
    if not url:
        return jsonify(error="حط لينك الفيديو الأول."), 400

    cookiefile, cerr = (None, None) if HOSTED else cookie_file_from(data.get("cookies"))
    if cerr:
        return jsonify(error=cerr), 400

    with active_lock:
        if active_jobs >= MAX_CONCURRENT:
            if cookiefile:
                Path(cookiefile).unlink(missing_ok=True)
            return jsonify(error="في تحميلات شغالة دلوقتي. استنى شوية وجرّب تاني."), 429
        active_jobs += 1

    job_id = uuid.uuid4().hex[:12]
    job = {
        "id": job_id,
        "url": url,
        "quality": quality,
        "browser": browser,
        "title": (str(data.get("title") or ""))[:200],
        "status": "starting",
        "stage": "starting",
        "progress": 0,
        "speed": None,
        "eta": None,
        "downloaded": 0,
        "file": None,
        "size": None,
        "error": None,
        "created": time.time(),
    }
    with jobs_lock:
        jobs[job_id] = job
    threading.Thread(target=run_job, args=(job, cookiefile), daemon=True).start()
    return jsonify(job_id=job_id)


@app.get("/api/progress/<job_id>")
def api_progress(job_id: str):
    job = jobs.get(job_id)
    if not job:
        return jsonify(error="التحميل ده مش موجود أو انتهت صلاحيته."), 404
    return jsonify(
        id=job["id"], status=job["status"], stage=job["stage"], progress=job["progress"],
        speed=job["speed"], eta=job["eta"], size=job["size"], error=job["error"],
        downloaded=job.get("downloaded") or 0,
        filename=job.get("filename"), title=job.get("title"),
    )


@app.get("/api/file/<job_id>")
def api_file(job_id: str):
    job = jobs.get(job_id)
    if not job or not job.get("file"):
        abort(404)
    path = Path(job["file"])
    if not path.is_file():
        abort(404)
    return send_file(path, as_attachment=True, download_name=job.get("filename") or path.name)


def lan_url() -> str:
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return "127.0.0.1"


def pick_port(start: int = 5000) -> int:
    for port in range(start, start + 20):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                s.bind(("0.0.0.0", port))
                return port
            except OSError:
                continue
    return start


def main() -> None:
    sweep_files()
    threading.Thread(target=sweeper, daemon=True).start()
    port = int(os.environ.get("PORT") or 0) or pick_port(5000)
    ip = lan_url()
    print()
    print("  ===============================================")
    print("   منزّل الفيديوهات شغال")
    print(f"   على اللابتوب :  http://127.0.0.1:{port}")
    print(f"   من الموبايل  :  http://{ip}:{port}")
    print("   (الموبايل لازم يكون على نفس الواي فاي)")
    print("   للقفل: اقفل الشباك ده أو اضغط Ctrl+C")
    print("  ===============================================")
    print()
    if FFMPEG_PATH:
        print(f"   ffmpeg      :  {FFMPEG_SOURCE}")
        print(f"                  {FFMPEG_PATH}")
    else:
        print("  تنبيه: ffmpeg مش موجود، دمج الصوت مع الصورة ممكن يفشل.")
    print()
    if "--no-browser" not in os.sys.argv:
        threading.Timer(1.2, lambda: webbrowser.open(f"http://127.0.0.1:{port}/")).start()
    app.run(host="0.0.0.0", port=port, threaded=True, debug=False)


if __name__ == "__main__":
    main()
