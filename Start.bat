@echo off
REM Datum Labs AI launcher for Windows.
cd /d "%~dp0"
if not exist .venv\Scripts\python.exe (
  echo [SETUP] Creating virtual environment...
  python -m venv .venv || exit /b 1
)
.venv\Scripts\python.exe -m pip install -q -r requirements.txt
if exist .env (
  for /f "usebackq eol=# tokens=1,* delims==" %%a in (".env") do if not defined %%a set "%%a=%%b"
)
if not defined HOST set HOST=0.0.0.0
if not defined PORT set PORT=8075
set PYTHONUNBUFFERED=1
echo [RUN] Starting Datum Labs AI on %HOST%:%PORT%
.venv\Scripts\python.exe app.py
