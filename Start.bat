@echo off
REM Datum Labs AI launcher for Windows.
cd /d "%~dp0"
if not exist .venv\Scripts\python.exe (
  echo [SETUP] Creating virtual environment...
  python -m venv .venv || exit /b 1
)
.venv\Scripts\python.exe -m pip install -q -r requirements.txt
set PYTHONUNBUFFERED=1
echo [RUN] Starting Datum Labs AI
.venv\Scripts\python.exe app.py
