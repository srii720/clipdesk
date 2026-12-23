#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "$0")"
export PATH="/opt/homebrew/bin:/usr/local/bin:$HOME/.local/bin:$PATH"

PORT="${CLIPDESK_PORT:-8787}"
HOST="${CLIPDESK_HOST:-127.0.0.1}"

if [ -x ".venv/bin/python" ]; then
  PY=".venv/bin/python"
elif command -v python3 >/dev/null 2>&1; then
  PY="$(command -v python3)"
else
  echo "Python 3 not found. Install with Homebrew or run ./setup.sh"
  exit 1
fi

URL="http://${HOST}:${PORT}"
if [ "${1:-}" = "--open" ]; then
  (sleep 0.7 && open "$URL" >/dev/null 2>&1 || true) &
fi

exec "$PY" server.py
