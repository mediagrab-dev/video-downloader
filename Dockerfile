# منزّل الفيديوهات - container image (Render / any Docker host)
FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PORT=8080 \
    HOSTED=1 \
    DOWNLOAD_DIR=/tmp/video-downloads \
    MAX_CONCURRENT_DOWNLOADS=2 \
    MAX_FILE_MB=400 \
    FILE_TTL_SECONDS=900

# No apt ffmpeg needed: the pip package imageio-ffmpeg ships its own binary,
# and the app points yt-dlp at it. curl is only for the container healthcheck.
RUN apt-get update \
 && apt-get install -y --no-install-recommends ca-certificates curl passwd \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

RUN mkdir -p /tmp/video-downloads && useradd -m appuser && chown -R appuser:appuser /app /tmp/video-downloads
USER appuser

EXPOSE 8080

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s \
  CMD curl -fsS "http://127.0.0.1:${PORT}/api/health" || exit 1

# single worker: download jobs live in memory
CMD ["sh", "-c", "gunicorn --workers 1 --threads 8 --timeout 600 --bind 0.0.0.0:${PORT} app:app"]
