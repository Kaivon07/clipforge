#!/usr/bin/env bash
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$REPO_DIR"

echo "=== ClipForge Guided Installer ==="

if ! command -v python3 >/dev/null 2>&1; then
  echo "ERROR: Python 3.10+ is required. Install Python from https://www.python.org/downloads/ (or 'brew install python' on macOS)."
  exit 1
fi

if [ ! -d ".venv" ]; then
  echo "[1/4] Creating Python virtual environment (.venv)..."
  python3 -m venv .venv
fi

# shellcheck disable=SC1091
source .venv/bin/activate

echo "[2/4] Installing ClipForge CLI & Python dependencies (from requirements.lock.txt)..."
python -m pip install --upgrade pip -q
if [ -f "requirements.lock.txt" ]; then
  pip install -r requirements.lock.txt -q
  pip install -e . --no-deps -q
else
  pip install -e . -q
fi
if ! pip install "opencv-python-headless>=4.8,<5" -q; then
  echo "Notice: Optional OpenCV extra failed to install; continuing with base install (smart_reframe will use wide_fit fallback)."
fi

echo "[3/4] Checking media engine (Docker or local ffmpeg + yt-dlp + deno)..."
if command -v docker >/dev/null 2>&1 && docker info >/dev/null 2>&1; then
  if [ -t 0 ]; then
    read -r -p "Docker is running. Build/start lightweight clipforge-worker container? [Y/n]: " ans
    ans="${ans:-Y}"
    if [[ "$ans" =~ ^[Yy]$ ]]; then
      docker compose up -d --build
    fi
  else
    echo "Docker detected. Run 'docker compose up -d --build' to start clipforge-worker."
  fi
elif ! command -v ffmpeg >/dev/null 2>&1 || ! command -v deno >/dev/null 2>&1; then
  echo "Notice: Local ffmpeg (>=5.1) or deno is missing."
  echo "  - macOS: brew install ffmpeg yt-dlp deno"
  echo "  - Linux/WSL: install ffmpeg >= 5.1, deno, OR start Docker Desktop and run 'docker compose up -d'"
fi

echo "[4/4] Launching setup & health check..."
if [ ! -f ".env" ] && [ -t 0 ]; then
  .venv/bin/clipforge init
fi
DOCTOR_RC=0
.venv/bin/clipforge doctor || DOCTOR_RC=$?

echo ""
if [ "$DOCTOR_RC" -eq 0 ]; then
  echo "Setup complete! Activate anytime with:"
  echo "  source \"$REPO_DIR/.venv/bin/activate\""
  echo "  clipforge guide       # plain-English walkthrough for YouTube, Instagram & Netlify keys
  clipforge dashboard   # open local web dashboard to view clips, QA frames, queue & stats"
else
  echo "Setup finished the Python environment, but 'clipforge doctor' reported missing tools or credentials above."
  echo "Fix the highlighted items, then re-run: $REPO_DIR/.venv/bin/clipforge doctor"
  exit "$DOCTOR_RC"
fi
