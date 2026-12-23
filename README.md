# Clipdesk

A native localhost workbench (no Docker) that connects `yt-dlp`, `ClipsAI` (with `ffmpeg` fallback), and `Postiz` in one browser tab. Paste a video link, generate previewable clips, edit captions, and stage or send drafts to your local Postiz backend.

## Quick start (native, no Docker)

1. Install `yt-dlp` into a local `.venv` using `uv`:
   ```bash
   ./setup.sh
   ```
   The default FFmpeg workflow is the fast, low-memory choice for an 8 GB M1 Mac. To also install ClipsAI's topic-based clipper (downloads PyTorch and WhisperX and uses more memory):
   ```bash
   ./setup.sh --with-clipsai
   ```
2. Start the localhost server and open your browser:
   ```bash
   ./start.sh --open
   ```
   It runs on `127.0.0.1` port `8787`.

Clipdesk uses FFmpeg segmentation by default. In the job form, enable **Use ClipsAI topic analysis** when you want topic-based clip selection and can wait longer for local transcription. Jobs are processed one at a time to keep memory use predictable. On macOS, FFmpeg uses Apple's VideoToolbox H.264 encoder when the installed build supports it, with a software fallback.

## Connecting Postiz (no Docker)

Your cloned repo is at `~/tools/postiz-app`. Once you run its backend and frontend natively (default backend `localhost:3000`, frontend `localhost:4200`) with local Postgres and Redis:

1. Generate an API key inside Postiz.
2. Open the **Settings & Setup** tab in Clipdesk.
3. Paste your Postiz backend URL and API key, then save.
4. From any clip in **Jobs & Clips**, click **Add to Postiz Queue**, adjust the caption, schedule, and integration ID, and click **Send to Postiz**.

Even when Postiz is offline, every queued clip and caption draft is saved locally in `workspace/queue.json`.

## Files

- `server.py`: Zero-dependency Python 3 HTTP server with Range streaming for local MP4 previews.
- `static/index.html`, `static/styles.css`, `static/app.js`: Frontend interface with light and dark themes.
- `setup.sh`: Creates `.venv` with `uv` and installs `yt-dlp` (and optionally `ClipsAI`).
- `start.sh`: Starts the server on `127.0.0.1:8787`.
- `workspace/`: Created automatically for downloaded videos, rendered clips, `config.json`, and `queue.json`.
