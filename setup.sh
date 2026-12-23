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

if ! command -v deno >/dev/null 2>&1 && ! command -v node >/dev/null 2>&1; then
  echo "A supported JavaScript runtime is required for YouTube. Install one with: brew install deno"
  exit 1
fi
if ! command -v deno >/dev/null 2>&1 && command -v node >/dev/null 2>&1; then
  node_major="$(node -p 'Number(process.versions.node.split(".")[0])')"
  if (( node_major < 22 )); then
    echo "Node.js 22 or newer is required for YouTube. Install Deno with: brew install deno"
    exit 1
  fi
fi

echo "Installing yt-dlp with YouTube and browser-compatibility support..."
uv pip install --python .venv/bin/python 'yt-dlp[default,curl-cffi]'

echo ""
echo "Setup complete. Start the localhost app with:"
echo "  ./start.sh --open"
