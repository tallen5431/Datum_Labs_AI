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

# Don't let a network hiccup at boot stop the app if deps are already present.
if ! "$VENV_PY" -m pip install -q -r requirements.txt; then
  "$VENV_PY" -c 'import flask, requests, waitress' 2>/dev/null \
    && echo "[WARN] pip failed; dependencies already present, starting anyway." \
    || { echo "[ERROR] Could not install dependencies."; exit 1; }
fi

# Load .env if present (values already in the environment win).
# Tolerates Windows line endings, spaces around '=', and quoted values.
if [[ -f "$APP_DIR/.env" ]]; then
  while IFS= read -r line || [[ -n "$line" ]]; do
    line="${line%$'\r'}"
    [[ "$line" =~ ^[[:space:]]*(#|$) ]] && continue
    [[ "$line" == *=* ]] || continue
    key="${line%%=*}"; key="${key//[[:space:]]/}"
    val="${line#*=}"; val="${val#"${val%%[![:space:]]*}"}"
    if [[ "$val" =~ ^\"(.*)\"$ || "$val" =~ ^\'(.*)\'$ ]]; then val="${BASH_REMATCH[1]}"; fi
    [[ "$key" =~ ^[A-Za-z_][A-Za-z0-9_]*$ ]] || continue
    if [[ -z "${!key:-}" ]]; then export "$key=$val"; fi
  done < "$APP_DIR/.env"
  echo "[SETUP] Loaded settings from .env"
else
  echo "[WARN] No .env file - copy .env.example to .env and fill it in."
fi

export PYTHONUNBUFFERED=1
export HOST="${HOST:-0.0.0.0}"
export PORT="${PORT:-8075}"
echo "[RUN] Starting Datum Labs AI on ${HOST}:${PORT}"
exec "$VENV_PY" "$APP_DIR/app.py"
