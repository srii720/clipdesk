# Clipdesk

A small localhost app that accepts a video link, downloads the source on your Mac, and hands it to Postiz for AI clip selection, captions, vertical rendering, and draft creation.

## Quick start

1. Install `ffmpeg`, `uv`, and either Deno or Node.js 22+ with Homebrew; the setup script installs `yt-dlp` with YouTube challenge solving and browser compatibility support into a local Python environment.
2. Set up Clipdesk:
   ```bash
   ./setup.sh
   ```
3. Start the localhost app:
   ```bash
   ./start.sh --open
   ```
   Clipdesk runs at `http://127.0.0.1:8787`.

## Connect Postiz

1. Start Postiz and connect the social channels you want to use.
2. Create a Postiz API key.
3. In Clipdesk, open **Settings & Setup**, enter the Postiz backend URL and API key, then save. The app loads your connected channels.
4. Paste a video link, choose the Postiz channels, the number of clips, and the vertical framing, then click **Process link**.
5. Clipdesk downloads the source and uploads it to Postiz. Postiz analyzes and clips it, adds captions, and creates a draft for each clip in every selected channel. Review and schedule or publish those drafts in Postiz.

Postiz's clipping API creates drafts; it does not schedule or publish them. The Postiz clipping service must be enabled for your instance. A self-hosted instance needs Cloudflare storage, RunPod ingest and clipper endpoints, Deepgram and OpenAI keys, and a running Temporal worker. See [Postiz clipping documentation](https://docs.postiz.com/cli/clipping) and [Postiz self-hosting documentation](https://docs.postiz.com/self-host/installation/development).

## Local data

The API key is stored in `workspace/config.json`, which Git ignores. Downloaded source videos and job details stay in `workspace/jobs/`, also Git-ignored. The source is uploaded to Postiz when you start clipping; Postiz stores the generated clips in its media library.

## Files

- `server.py`: Local API, source download, Postiz upload, clipping status, and job history.
- `static/`: Browser interface.
- `setup.sh`: Creates a Python 3.11 environment and installs `yt-dlp` with YouTube challenge solving and browser compatibility support.
- `start.sh`: Starts the server on `127.0.0.1:8787`.
