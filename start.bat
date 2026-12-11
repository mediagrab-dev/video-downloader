@echo off
REM Local fallback launcher (Windows). Double-click this file.
setlocal
cd /d "%~dp0"
set "PYEXE=python"
where python >nul 2>nul
if errorlevel 1 (
  where py >nul 2>nul
  if errorlevel 1 (
    echo Python is not installed. Install it from https://www.python.org/downloads/ and tick "Add python.exe to PATH".
    pause
    exit /b 1
  )
  set "PYEXE=py -3"
)
if not exist ".venv\Scripts\python.exe" (
  echo [1/3] Creating the virtual environment...
  %PYEXE% -m venv .venv
  if errorlevel 1 ( echo Could not create the virtual environment. & pause & exit /b 1 )
)
if not exist ".venv\.ready" (
  echo [2/3] Installing requirements, this takes a couple of minutes the first time...
  ".venv\Scripts\python.exe" -m pip install --upgrade pip >nul
  ".venv\Scripts\python.exe" -m pip install -r requirements.txt
  if errorlevel 1 ( echo Install failed. Check the internet connection and run start.bat again. & pause & exit /b 1 )
  echo ok> ".venv\.ready"
)
echo [3/3] Starting the server...
echo Close this window to stop it.
echo.
".venv\Scripts\python.exe" app.py
pause
