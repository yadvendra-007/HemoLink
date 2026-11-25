#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"

echo "============================================"
echo "  HemoLink Production - Auto Setup & Start"
echo "============================================"

if ! command -v python3 >/dev/null 2>&1; then
  echo "[ERROR] python3 is not installed or not in PATH."
  exit 1
fi

if [ ! -x ".venv/bin/python" ]; then
  echo "[1/5] Creating virtual environment..."
  python3 -m venv .venv
else
  echo "[1/5] Virtual environment already exists."
fi

# shellcheck disable=SC1091
source .venv/bin/activate

echo "[2/5] Installing dependencies..."
pip install -q -r requirements.txt

if [ ! -f ".env" ]; then
  if [ -f ".env.example" ]; then
    echo "[3/5] Creating .env from .env.example..."
    cp .env.example .env
    echo "[NOTE] Remember to replace the default keys in .env before public deployment."
  else
    echo "[WARN] Neither .env nor .env.example found. Using default dev settings."
  fi
else
  echo "[3/5] .env file found."
fi

echo "[4/5] Running automated tests..."
python -m pytest -v

echo "[5/5] Starting HemoLink server at http://localhost:8000 ..."
if command -v open >/dev/null 2>&1; then
  (sleep 2 && open "http://localhost:8000") &
elif command -v xdg-open >/dev/null 2>&1; then
  (sleep 2 && xdg-open "http://localhost:8000") &
fi

exec uvicorn backend.app.main:app --host 0.0.0.0 --port 8000