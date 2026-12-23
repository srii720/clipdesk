#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "$0")"
export PATH="/opt/homebrew/bin:/usr/local/bin:$HOME/.local/bin:$PATH"

if ! command -v ffmpeg >/dev/null 2>&1; then
  echo "ffmpeg not found. Install with: brew install ffmpeg"
  exit 1
fi

if ! command -v uv >/dev/null 2>&1; then
  echo "uv not found. Install with: brew install uv"
  exit 1
fi

echo "Creating .venv with Python 3.11 (no Docker needed)..."
uv venv --python 3.11 .venv

echo "Installing yt-dlp into .venv..."
uv pip install --python .venv/bin/python yt-dlp

echo ""
echo "Setup complete. Start the localhost app with:"
echo "  ./start.sh --open"
