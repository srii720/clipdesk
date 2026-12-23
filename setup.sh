#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "$0")"
WITH_CLIPSAI=0
for arg in "$@"; do
  case "$arg" in
    --with-clipsai) WITH_CLIPSAI=1 ;;
  esac
done

export PATH="/opt/homebrew/bin:/usr/local/bin:$HOME/.local/bin:$PATH"

if ! command -v ffmpeg >/dev/null 2>&1 || ! command -v ffprobe >/dev/null 2>&1; then
  echo "ffmpeg/ffprobe not found. Install with: brew install ffmpeg"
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

if [ "$WITH_CLIPSAI" -eq 1 ]; then
  echo "Installing ClipsAI (downloads PyTorch and WhisperX; expect a few GB on disk)..."
  uv pip install --python .venv/bin/python git+https://github.com/ClipsAI/clipsai.git
else
  echo "Skipping ClipsAI heavy ML dependencies for now."
  echo "FFmpeg clip segmentation works immediately. To add ClipsAI later, run: ./setup.sh --with-clipsai"
fi

echo ""
echo "Setup complete. Start the localhost app with:"
echo "  ./start.sh --open"
