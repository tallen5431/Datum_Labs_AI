#!/usr/bin/env bash
# Datum Labs AI launcher. The HTTP Server Manager passes HOST/PORT in the environment.
set -euo pipefail
APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$APP_DIR"

VENV_PY="$APP_DIR/.venv/bin/python"
if [[ ! -x "$VENV_PY" ]]; then
  SYS_PY="${PY_EXE:-$(command -v python3 || true)}"
  [[ -z "$SYS_PY" ]] && { echo "[ERROR] No python3 found."; exit 1; }
  echo "[SETUP] Creating virtual environment..."
  "$SYS_PY" -m venv "$APP_DIR/.venv"
fi
# A half-made .venv (python3-venv missing) has python but no pip: rebuild it once.
if ! "$VENV_PY" -m pip --version >/dev/null 2>&1; then
  echo "[SETUP] Repairing virtual environment..."
  "${PY_EXE:-python3}" -m venv --clear "$APP_DIR/.venv" && "$VENV_PY" -m pip --version >/dev/null 2>&1 \
    || { echo "[ERROR] Python can't make a virtual environment. Run: sudo apt install python3-venv"; exit 1; }
fi

# Don't let a network hiccup at boot stop the app if deps are already present.
if ! "$VENV_PY" -m pip install -q -r requirements.txt; then
  "$VENV_PY" -c 'import flask, requests, waitress' 2>/dev/null \
    && echo "[WARN] pip failed; dependencies already present, starting anyway." \
    || { echo "[ERROR] Could not install dependencies."; exit 1; }
fi

# .env is read by the app itself (config.load_env_file); values the manager passes win.
[[ -f "$APP_DIR/.env" ]] || echo "[WARN] No .env file - copy .env.example to .env and fill it in."

export PYTHONUNBUFFERED=1
echo "[RUN] Starting Datum Labs AI"
exec "$VENV_PY" "$APP_DIR/app.py"
