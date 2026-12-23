#!/usr/bin/env python3
"""Clipdesk: native localhost bridge for yt-dlp and Postiz AI clipping.

Zero third-party Python dependencies are required to run this server.
It downloads source videos locally, then delegates clip selection, captions,
rendering, and draft creation to a connected Postiz instance.
"""

from __future__ import annotations

import datetime as dt
import http.client
from concurrent.futures import ThreadPoolExecutor
import json
import mimetypes
import os
import re
import shutil
import subprocess
import threading
import urllib.error
import urllib.parse
import urllib.request
import uuid
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

ROOT_DIR = Path(__file__).resolve().parent
STATIC_DIR = ROOT_DIR / "static"
WORKSPACE_DIR = ROOT_DIR / "workspace"
JOBS_DIR = WORKSPACE_DIR / "jobs"
CONFIG_PATH = WORKSPACE_DIR / "config.json"
QUEUE_PATH = WORKSPACE_DIR / "queue.json"
DEFAULT_POSTIZ_DIR = (
    Path("/Users/srijan/tools/postiz-app")
    if Path("/Users/srijan/tools/postiz-app").is_dir()
    else Path.home() / "tools" / "postiz-app"
)

HOST = os.environ.get("CLIPDESK_HOST", "127.0.0.1")
PORT = int(os.environ.get("CLIPDESK_PORT", "8787"))

EXTRA_BIN_PATHS = [
    str(ROOT_DIR / ".venv" / "bin"),
    "/opt/homebrew/bin",
    "/usr/local/bin",
    str(Path.home() / ".local" / "bin"),
]

STATE_LOCK = threading.Lock()
JOBS: dict[str, dict[str, Any]] = {}
QUEUE: list[dict[str, Any]] = []
JOB_EXECUTOR = ThreadPoolExecutor(max_workers=1, thread_name_prefix="clipdesk-job")

DEFAULT_CONFIG: dict[str, Any] = {
    "postiz_url": "http://localhost:3000",
    "postiz_frontend_url": "http://localhost:4200",
    "postiz_api_key": "",
    "postiz_dir": str(DEFAULT_POSTIZ_DIR),
    "default_max_clips": 3,
    "default_platforms": ["youtube", "instagram", "x"],
}

mimetypes.add_type("video/mp4", ".mp4")
mimetypes.add_type("application/javascript", ".js")
mimetypes.add_type("text/css", ".css")


def now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


def extended_env() -> dict[str, str]:
    env = os.environ.copy()
    parts = [p for p in EXTRA_BIN_PATHS if p and Path(p).is_dir()]
    existing = env.get("PATH", "")
    if existing:
        parts.append(existing)
    env["PATH"] = ":".join(parts)
    return env


def find_binary(name: str) -> str | None:
    venv_bin = ROOT_DIR / ".venv" / "bin" / name
    if venv_bin.is_file() and os.access(venv_bin, os.X_OK):
        return str(venv_bin)
    for folder in ("/opt/homebrew/bin", "/usr/local/bin", str(Path.home() / ".local" / "bin")):
        candidate = Path(folder) / name
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    return shutil.which(name)


def safe_load_json(path: Path, default: Any) -> Any:
    if not path.is_file():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return default


def safe_write_json(path: Path, data: Any, private: bool = False) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    tmp.replace(path)
    if private:
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass


def load_config() -> dict[str, Any]:
    raw = safe_load_json(CONFIG_PATH, {})
    cfg = dict(DEFAULT_CONFIG)
    if isinstance(raw, dict):
        for key in DEFAULT_CONFIG:
            if key in raw and raw[key] is not None:
                cfg[key] = raw[key]
    return cfg


def public_config(cfg: dict[str, Any]) -> dict[str, Any]:
    out = dict(cfg)
    key = str(cfg.get("postiz_api_key") or "")
    out["postiz_api_key_set"] = bool(key)
    out["postiz_api_key_masked"] = (key[:4] + "..." + key[-4:]) if len(key) > 8 else ("****" if key else "")
    out.pop("postiz_api_key", None)
    return out


def init_workspace() -> None:
    JOBS_DIR.mkdir(parents=True, exist_ok=True)
    if not CONFIG_PATH.is_file():
        safe_write_json(CONFIG_PATH, DEFAULT_CONFIG, private=True)
    loaded_queue = safe_load_json(QUEUE_PATH, [])
    if isinstance(loaded_queue, list):
        QUEUE.clear()
        QUEUE.extend(loaded_queue)
    for job_file in sorted(JOBS_DIR.glob("*/job.json")):
        data = safe_load_json(job_file, None)
        if isinstance(data, dict) and data.get("id"):
            if data.get("status") in {"queued", "downloading", "uploading", "transcribing", "clipping", "rendering"}:
                data["status"] = "error"
                data["error"] = "Server restarted before this job finished."
                data["updated_at"] = now_iso()
                safe_write_json(job_file, data)
            JOBS[data["id"]] = data


def save_job(job: dict[str, Any]) -> None:
    job["updated_at"] = now_iso()
    job_dir = JOBS_DIR / job["id"]
    job_dir.mkdir(parents=True, exist_ok=True)
    safe_write_json(job_dir / "job.json", job)


def append_log(job_id: str, message: str, status: str | None = None, progress: int | None = None) -> None:
    ts = dt.datetime.now().strftime("%H:%M:%S")
    with STATE_LOCK:
        job = JOBS.get(job_id)
        if not job:
            return
        job.setdefault("logs", []).append(f"[{ts}] {message}")
        if len(job["logs"]) > 200:
            job["logs"] = job["logs"][-200:]
        if status is not None:
            job["status"] = status
        if progress is not None:
            job["progress"] = max(0, min(100, int(progress)))
        save_job(job)


def check_postiz_reachable(base_url: str, api_key: str) -> dict[str, Any]:
    url = base_url.rstrip("/")
    if not url.startswith(("http://", "https://")):
        return {"reachable": False, "detail": "Invalid URL scheme"}
    probe_urls = [f"{url}/public/v1/integrations", f"{url}/api/public/v1/integrations", url]
    for target in probe_urls:
        headers = {"Accept": "application/json"}
        if api_key and "integrations" in target:
            headers["Authorization"] = api_key
        req = urllib.request.Request(target, headers=headers, method="GET")
        try:
            with urllib.request.urlopen(req, timeout=2.5) as resp:
                return {
                    "reachable": True,
                    "endpoint": target,
                    "status_code": resp.status,
                    "auth_ok": ("integrations" in target and bool(api_key) and resp.status == 200),
                }
        except urllib.error.HTTPError as exc:
            if exc.code in (401, 403):
                return {
                    "reachable": True,
                    "endpoint": target,
                    "status_code": exc.code,
                    "auth_ok": False,
                    "detail": "Postiz responded, check API key",
                }
            if exc.code != 404:
                return {
                    "reachable": True,
                    "endpoint": target,
                    "status_code": exc.code,
                    "auth_ok": False,
                }
        except (urllib.error.URLError, TimeoutError, OSError):
            continue
    return {"reachable": False, "detail": f"No response at {url}"}


def get_system_status() -> dict[str, Any]:
    cfg = load_config()
    ytdlp_bin = find_binary("yt-dlp")
    ffmpeg_bin = find_binary("ffmpeg")
    uv_bin = find_binary("uv")
    node_bin = find_binary("node")
    pnpm_bin = find_binary("pnpm")
    postiz_dir = Path(cfg.get("postiz_dir") or DEFAULT_POSTIZ_DIR)
    postiz_probe = check_postiz_reachable(str(cfg.get("postiz_url") or ""), str(cfg.get("postiz_api_key") or ""))

    ytdlp_ver = None
    if ytdlp_bin:
        try:
            res = subprocess.run([ytdlp_bin, "--version"], capture_output=True, text=True, timeout=4, env=extended_env())
            if res.returncode == 0:
                ytdlp_ver = res.stdout.strip()
        except (OSError, subprocess.SubprocessError):
            pass

    ffmpeg_ver = None
    if ffmpeg_bin:
        try:
            res = subprocess.run([ffmpeg_bin, "-version"], capture_output=True, text=True, timeout=4, env=extended_env())
            if res.returncode == 0:
                first_line = res.stdout.splitlines()[0] if res.stdout else ""
                ffmpeg_ver = first_line.replace("ffmpeg version ", "").split(" ")[0]
        except (OSError, subprocess.SubprocessError):
            pass

    return {
        "tools": {
            "yt_dlp": {
                "ready": bool(ytdlp_bin),
                "path": ytdlp_bin,
                "version": ytdlp_ver,
                "hint": "Run ./setup.sh to install yt-dlp into .venv via uv.",
            },
            "ffmpeg": {
                "ready": bool(ffmpeg_bin),
                "path": ffmpeg_bin,
                "version": ffmpeg_ver,
                "hint": "Install via Homebrew: brew install ffmpeg",
            },
            "postiz": {
                "ready": bool(postiz_probe.get("reachable")),
                "local_repo_found": postiz_dir.is_dir(),
                "local_repo_path": str(postiz_dir),
                "api_url": cfg.get("postiz_url"),
                "frontend_url": cfg.get("postiz_frontend_url"),
                "api_key_set": bool(cfg.get("postiz_api_key")),
                "node_ready": bool(node_bin),
                "pnpm_ready": bool(pnpm_bin),
                "probe": postiz_probe,
                "hint": "Connect Postiz to create clips and drafts in its media library.",
            },
        },
        "runtime": {
            "uv": uv_bin,
            "node": node_bin,
            "pnpm": pnpm_bin,
            "workspace": str(WORKSPACE_DIR),
        },
    }


def validate_url(raw: str) -> str:
    url = raw.strip()
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ValueError("Paste a full http or https link.")
    return url


def run_job_pipeline(job_id: str) -> None:
    with STATE_LOCK:
        job = JOBS.get(job_id)
        if not job:
            return
        url = job["url"]
        max_clips = int(job["max_clips"])
        fit = str(job.get("fit") or "crop")
        integrations = list(job.get("integrations") or [])

    job_dir = JOBS_DIR / job_id
    job_dir.mkdir(parents=True, exist_ok=True)
    ytdlp_bin = find_binary("yt-dlp")
    if not ytdlp_bin:
        raise_job_error(job_id, "yt-dlp is missing. Run ./setup.sh to install it into .venv.")
        return

    cfg = load_config()
    if not str(cfg.get("postiz_api_key") or "").strip():
        raise_job_error(job_id, "Connect Postiz in Settings and save an API key before processing.")
        return

    try:
        append_log(job_id, "Downloading the source video for Postiz", status="downloading", progress=10)
        output_tpl = str(job_dir / "source.%(ext)s")
        # yt-dlp's YouTube challenge solver needs an explicitly enabled JS
        # runtime. Prefer Deno, then Node.js.
        js_runtime = None
        for runtime_name in ("deno", "node"):
            runtime_path = find_binary(runtime_name)
            if runtime_path:
                js_runtime = (runtime_name, runtime_path)
                break
        if not js_runtime:
            raise RuntimeError(
                "YouTube downloads need Deno or Node.js. Install Deno with `brew install deno`, "
                "then run `./setup.sh` again."
            )
        cmd = [
            ytdlp_bin,
            "--no-js-runtimes",
            "--js-runtimes",
            f"{js_runtime[0]}:{js_runtime[1]}",
            "--no-playlist",
            "--write-info-json",
            "-f",
            "bestvideo[ext=mp4][height<=1080]+bestaudio[ext=m4a]/best[ext=mp4][height<=1080]/best[height<=1080]",
            "--merge-output-format",
            "mp4",
            "-o",
            output_tpl,
            url,
        ]
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=600, env=extended_env())
        if proc.returncode != 0:
            err_tail = (proc.stderr or proc.stdout or "yt-dlp download failed").strip().splitlines()[-6:]
            raise RuntimeError("yt-dlp failed: " + " | ".join(err_tail))

        source_video = job_dir / "source.mp4"
        if not source_video.is_file():
            matches = [p for p in job_dir.glob("source.*") if p.suffix.lower() in {".mp4", ".mov"}]
            if not matches:
                raise RuntimeError("yt-dlp finished without saving an MP4 or MOV video for Postiz.")
            source_video = matches[0]

        info_json = job_dir / "source.info.json"
        raw_meta = safe_load_json(info_json, {}) if info_json.is_file() else {}
        meta = raw_meta if isinstance(raw_meta, dict) else {}
        duration = float(meta.get("duration") or 0)
        if duration > 180 * 60:
            raise RuntimeError("Postiz clipping supports source videos up to 180 minutes.")
        if source_video.stat().st_size > 1024 * 1024 * 1024:
            raise RuntimeError("Postiz accepts source videos up to 1 GB. Choose a shorter or lower-resolution video.")

        with STATE_LOCK:
            current = JOBS[job_id]
            current["title"] = meta.get("title") or "Untitled video"
            current["uploader"] = meta.get("uploader") or meta.get("channel") or ""
            current["duration"] = duration
            current["source_url"] = f"/media/{job_id}/{source_video.name}"
            current["metadata"] = {
                "title": current["title"],
                "uploader": current["uploader"],
                "duration": duration,
                "webpage_url": meta.get("webpage_url") or url,
                "description": (meta.get("description") or "")[:600],
            }
            save_job(current)

        append_log(job_id, "Uploading the source to the Postiz media library", status="uploading", progress=30)
        uploaded = postiz_upload_source(cfg, source_video)
        source_media_url = str(uploaded.get("path") or "")
        if not source_media_url:
            raise RuntimeError("Postiz uploaded the source but did not return a media URL.")

        append_log(job_id, "Starting Postiz AI clipping and draft creation", status="clipping", progress=42)
        clipping = postiz_api_request(
            cfg,
            "POST",
            "/clipping",
            {"url": source_media_url, "clips": max_clips, "fit": fit, "integrations": integrations},
            timeout=40,
        )
        clipping_id = str(clipping.get("id") or "") if isinstance(clipping, dict) else ""
        if not clipping_id:
            raise RuntimeError("Postiz did not return a clipping ID.")

        with STATE_LOCK:
            current = JOBS[job_id]
            current["postiz_clipping_id"] = clipping_id
            current["postiz_source_url"] = source_media_url
            save_job(current)

        postiz_steps = {
            "analysing": ("clipping", 50),
            "transcribing": ("transcribing", 62),
            "picking": ("clipping", 74),
            "rendering": ("rendering", 84),
        }
        last_status = ""
        while True:
            result = postiz_api_request(
                cfg,
                "GET",
                f"/clipping/{urllib.parse.quote(clipping_id, safe='')}",
                timeout=40,
            )
            if not isinstance(result, dict):
                raise RuntimeError("Postiz returned an invalid clipping status response.")
            postiz_status = str(result.get("status") or "unknown").lower()
            local_status, progress = postiz_steps.get(postiz_status, ("clipping", 50))
            if postiz_status != last_status:
                append_log(job_id, f"Postiz clipping: {postiz_status}", status=local_status, progress=progress)
                last_status = postiz_status
            if postiz_status in {"completed", "failed"}:
                break
            threading.Event().wait(30)

        if postiz_status == "failed":
            raise RuntimeError(str(result.get("error") or "Postiz could not clip this video."))

        postiz_clips = result.get("clips") if isinstance(result.get("clips"), list) else []
        rendered_clips: list[dict[str, Any]] = []
        for idx, clip in enumerate(postiz_clips, start=1):
            if not isinstance(clip, dict) or str(clip.get("status") or "completed") != "completed":
                continue
            clip_url = str(clip.get("path") or "")
            if not clip_url:
                continue
            start = float(clip.get("start") or 0)
            end = float(clip.get("end") or start)
            rendered_clips.append(
                {
                    "id": str(clip.get("id") or f"postiz_clip_{idx:02d}"),
                    "index": idx,
                    "title": str(clip.get("title") or f"Postiz clip {idx}"),
                    "start": start,
                    "end": end,
                    "duration": max(0.0, round(end - start, 2)),
                    "aspect": "9:16",
                    "video_url": clip_url,
                    "thumbnail_url": str(clip.get("thumbnail") or ""),
                    "file_path": "",
                    "size_bytes": 0,
                    "transcript": "",
                    "suggested_caption": str(clip.get("content") or ""),
                    "postiz_status": str(clip.get("status") or "completed"),
                }
            )

        if not rendered_clips:
            raise RuntimeError("Postiz finished without any completed clips. Check the clipping in Postiz for details.")

        with STATE_LOCK:
            current = JOBS[job_id]
            current["clip_method"] = "postiz"
            current["clips"] = rendered_clips
            current["postiz_url"] = str(cfg.get("postiz_frontend_url") or "http://localhost:4200")
            current["error"] = None
            save_job(current)
        append_log(
            job_id,
            f"Postiz created {len(rendered_clips)} clip(s) and draft posts for the selected channels.",
            status="ready",
            progress=100,
        )
    except Exception as exc:
        message = str(exc)
        if "Clipping is not available" in message:
            message = (
                "Postiz clipping is not enabled on this instance. Self-hosted Postiz needs Cloudflare storage, "
                "RunPod ingest and clipper endpoints, Deepgram and OpenAI keys, and its Temporal worker configured."
            )
        raise_job_error(job_id, message)


def raise_job_error(job_id: str, message: str) -> None:
    with STATE_LOCK:
        job = JOBS.get(job_id)
        if job:
            job["error"] = message
            save_job(job)
    append_log(job_id, f"Error: {message}", status="error", progress=0)


def postiz_upload_and_create(item: dict[str, Any], cfg: dict[str, Any]) -> dict[str, Any]:
    base_url = str(cfg.get("postiz_url") or "").rstrip("/")
    api_key = str(cfg.get("postiz_api_key") or "").strip()
    if not base_url:
        raise RuntimeError("Set your Postiz backend URL in Settings first.")
    if not api_key:
        raise RuntimeError("Add your Postiz API key in Settings before publishing.")

    file_path = Path(str(item.get("file_path") or ""))
    if not file_path.is_file():
        raise RuntimeError("Clip file is missing on disk.")

    boundary = "----ClipdeskBoundary" + uuid.uuid4().hex
    file_bytes = file_path.read_bytes()
    body_parts = [
        f"--{boundary}\r\n".encode("utf-8"),
        f'Content-Disposition: form-data; name="file"; filename="{file_path.name}"\r\n'.encode("utf-8"),
        b"Content-Type: video/mp4\r\n\r\n",
        file_bytes,
        f"\r\n--{boundary}--\r\n".encode("utf-8"),
    ]
    multipart_body = b"".join(body_parts)

    upload_candidates = [f"{base_url}/public/v1/upload", f"{base_url}/api/public/v1/upload"]
    uploaded: dict[str, Any] | None = None
    last_err = ""
    api_prefix = "/public/v1"

    for endpoint in upload_candidates:
        req = urllib.request.Request(
            endpoint,
            data=multipart_body,
            headers={
                "Authorization": api_key,
                "Content-Type": f"multipart/form-data; boundary={boundary}",
                "Accept": "application/json",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                uploaded = json.loads(resp.read().decode("utf-8"))
                if "/api/public/v1" in endpoint:
                    api_prefix = "/api/public/v1"
                break
        except urllib.error.HTTPError as exc:
            last_err = f"HTTP {exc.code}: {exc.read().decode('utf-8', errors='replace')[:240]}"
            if exc.code != 404:
                raise RuntimeError(f"Postiz upload failed ({last_err})") from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            last_err = str(exc)

    if uploaded is None:
        raise RuntimeError(f"Could not reach Postiz upload endpoint at {base_url}: {last_err}")

    scheduled_at = item.get("scheduled_at") or (dt.datetime.now(dt.timezone.utc) + dt.timedelta(hours=1)).isoformat()
    caption = str(item.get("caption") or "").strip()
    hashtags = str(item.get("hashtags") or "").strip()
    full_text = f"{caption}\n\n{hashtags}".strip() if hashtags else caption

    payload = {
        "type": "schedule" if item.get("scheduled_at") else "draft",
        "date": scheduled_at,
        "shortLink": False,
        "tags": [],
        "posts": [
            {
                "integration": {"id": item.get("integration_id", "")},
                "value": [
                    {
                        "content": full_text,
                        "image": [{"id": uploaded.get("id"), "path": uploaded.get("path")}],
                    }
                ],
                "settings": {},
            }
        ],
    }
    post_req = urllib.request.Request(
        f"{base_url}{api_prefix}/posts",
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Authorization": api_key,
            "Content-Type": "application/json",
            "Accept": "application/json",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(post_req, timeout=30) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")[:300]
        raise RuntimeError(f"Uploaded video, but Postiz post creation returned HTTP {exc.code}: {detail}") from exc


def postiz_api_request(
    cfg: dict[str, Any], method: str, route: str, payload: dict[str, Any] | None = None, timeout: int = 30
) -> Any:
    base_url = str(cfg.get("postiz_url") or "").rstrip("/")
    api_key = str(cfg.get("postiz_api_key") or "").strip()
    if not base_url or not api_key:
        raise RuntimeError("Connect Postiz and save its API key in Settings first.")

    encoded = json.dumps(payload).encode("utf-8") if payload is not None else None
    prefixes = ("/public/v1", "/api/public/v1")
    last_error = ""
    for index, prefix in enumerate(prefixes):
        req = urllib.request.Request(
            f"{base_url}{prefix}{route}",
            data=encoded,
            headers={
                "Authorization": api_key,
                "Accept": "application/json",
                **({"Content-Type": "application/json"} if encoded is not None else {}),
            },
            method=method,
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read()
                return json.loads(raw.decode("utf-8")) if raw else {}
        except urllib.error.HTTPError as exc:
            raw_error = exc.read().decode("utf-8", errors="replace")
            try:
                parsed_error = json.loads(raw_error)
                detail = parsed_error.get("message") or parsed_error.get("msg") or parsed_error
            except (json.JSONDecodeError, AttributeError):
                detail = raw_error[:500]
            last_error = f"Postiz returned HTTP {exc.code}: {detail}"
            if exc.code == 404 and index == 0:
                continue
            raise RuntimeError(last_error) from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise RuntimeError(f"Could not reach Postiz at {base_url}: {exc}") from exc
    raise RuntimeError(last_error or f"Postiz API route was not found at {base_url}.")


def postiz_upload_source(cfg: dict[str, Any], file_path: Path) -> dict[str, Any]:
    """Upload a large source video to Postiz without buffering it all in RAM."""
    base_url = str(cfg.get("postiz_url") or "").rstrip("/")
    api_key = str(cfg.get("postiz_api_key") or "").strip()
    parsed = urllib.parse.urlsplit(base_url)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname or not api_key:
        raise RuntimeError("Set a valid Postiz URL and API key in Settings first.")

    boundary = "----ClipdeskBoundary" + uuid.uuid4().hex
    prefix = (
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="file"; filename="{file_path.name}"\r\n'
        "Content-Type: video/mp4\r\n\r\n"
    ).encode("utf-8")
    suffix = f"\r\n--{boundary}--\r\n".encode("utf-8")
    file_size = file_path.stat().st_size
    endpoint_path = f"{parsed.path.rstrip('/')}/public/v1/upload"
    connection_type = http.client.HTTPSConnection if parsed.scheme == "https" else http.client.HTTPConnection
    connection = connection_type(parsed.hostname, parsed.port, timeout=300)
    try:
        connection.putrequest("POST", endpoint_path)
        connection.putheader("Authorization", api_key)
        connection.putheader("Accept", "application/json")
        connection.putheader("Content-Type", f"multipart/form-data; boundary={boundary}")
        connection.putheader("Content-Length", str(len(prefix) + file_size + len(suffix)))
        connection.endheaders()
        connection.send(prefix)
        with file_path.open("rb") as source:
            while True:
                chunk = source.read(1024 * 1024)
                if not chunk:
                    break
                connection.send(chunk)
        connection.send(suffix)
        response = connection.getresponse()
        raw = response.read(1024 * 1024).decode("utf-8", errors="replace")
        if not 200 <= response.status < 300:
            raise RuntimeError(f"Postiz upload failed with HTTP {response.status}: {raw[:500]}")
        data = json.loads(raw)
        if not isinstance(data, dict):
            raise RuntimeError("Postiz returned an invalid upload response.")
        return data
    except (OSError, http.client.HTTPException) as exc:
        raise RuntimeError(f"Could not upload the source video to Postiz: {exc}") from exc
    finally:
        connection.close()


class ClipdeskHandler(BaseHTTPRequestHandler):
    server_version = "Clipdesk/1.0"

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        return

    def send_json(self, code: int, payload: Any) -> None:
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(raw)

    def read_json_body(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0:
            return {}
        if length > 2 * 1024 * 1024:
            raise ValueError("Request body is too large.")
        raw = self.rfile.read(length)
        data = json.loads(raw.decode("utf-8"))
        if not isinstance(data, dict):
            raise ValueError("Expected a JSON object.")
        return data

    def serve_file(self, file_path: Path, allow_range: bool = False) -> None:
        if not file_path.is_file():
            self.send_json(HTTPStatus.NOT_FOUND, {"error": "File not found."})
            return
        size = file_path.stat().st_size
        mime, _ = mimetypes.guess_type(str(file_path))
        content_type = mime or "application/octet-stream"

        range_header = self.headers.get("Range") if allow_range else None
        if range_header and range_header.startswith("bytes="):
            match = re.match(r"bytes=(\d*)-(\d*)", range_header)
            if match:
                start_str, end_str = match.groups()
                start = int(start_str) if start_str else 0
                end = int(end_str) if end_str else size - 1
                end = min(end, size - 1)
                if 0 <= start <= end:
                    chunk_len = end - start + 1
                    self.send_response(HTTPStatus.PARTIAL_CONTENT)
                    self.send_header("Content-Type", content_type)
                    self.send_header("Accept-Ranges", "bytes")
                    self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
                    self.send_header("Content-Length", str(chunk_len))
                    self.end_headers()
                    with file_path.open("rb") as fh:
                        fh.seek(start)
                        remaining = chunk_len
                        while remaining > 0:
                            buf = fh.read(min(65536, remaining))
                            if not buf:
                                break
                            self.wfile.write(buf)
                            remaining -= len(buf)
                    return

        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(size))
        if allow_range:
            self.send_header("Accept-Ranges", "bytes")
        self.end_headers()
        with file_path.open("rb") as fh:
            shutil.copyfileobj(fh, self.wfile)

    def do_GET(self) -> None:  # noqa: N802
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path

        if path == "/api/status":
            self.send_json(HTTPStatus.OK, get_system_status())
            return

        if path == "/api/config":
            self.send_json(HTTPStatus.OK, public_config(load_config()))
            return

        if path == "/api/postiz/integrations":
            try:
                integrations = postiz_api_request(load_config(), "GET", "/integrations")
            except Exception as exc:
                self.send_json(HTTPStatus.BAD_GATEWAY, {"error": str(exc)})
                return
            if not isinstance(integrations, list):
                integrations = []
            available = [item for item in integrations if isinstance(item, dict) and not item.get("disabled")]
            self.send_json(HTTPStatus.OK, {"integrations": available})
            return

        if path == "/api/jobs":
            with STATE_LOCK:
                items = sorted(JOBS.values(), key=lambda j: j.get("created_at", ""), reverse=True)
            self.send_json(HTTPStatus.OK, {"jobs": items})
            return

        if path.startswith("/api/jobs/"):
            job_id = path.split("/api/jobs/", 1)[1].strip("/")
            with STATE_LOCK:
                job = JOBS.get(job_id)
            if not job:
                self.send_json(HTTPStatus.NOT_FOUND, {"error": "Job not found."})
                return
            self.send_json(HTTPStatus.OK, job)
            return

        if path == "/api/queue":
            with STATE_LOCK:
                items = list(reversed(QUEUE))
            self.send_json(HTTPStatus.OK, {"items": items})
            return

        if path.startswith("/media/"):
            rel = urllib.parse.unquote(path[len("/media/") :])
            target = (JOBS_DIR / rel).resolve()
            if JOBS_DIR.resolve() not in target.parents:
                self.send_json(HTTPStatus.FORBIDDEN, {"error": "Invalid media path."})
                return
            self.serve_file(target, allow_range=True)
            return

        if path in {"/", "/index.html"}:
            self.serve_file(STATIC_DIR / "index.html")
            return

        static_rel = path.lstrip("/")
        static_target = (STATIC_DIR / static_rel).resolve()
        if STATIC_DIR.resolve() in static_target.parents and static_target.is_file():
            self.serve_file(static_target)
            return

        self.send_json(HTTPStatus.NOT_FOUND, {"error": "Route not found."})

    def do_POST(self) -> None:  # noqa: N802
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path

        try:
            body = self.read_json_body()
        except Exception as exc:
            self.send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
            return

        if path == "/api/config":
            cfg = load_config()
            for key in ("postiz_url", "postiz_frontend_url", "postiz_dir"):
                if key in body and isinstance(body[key], str):
                    cfg[key] = body[key].strip()
            if "postiz_api_key" in body and isinstance(body["postiz_api_key"], str):
                if body["postiz_api_key"].strip() == "__CLEAR__":
                    cfg["postiz_api_key"] = ""
                elif body["postiz_api_key"].strip():
                    cfg["postiz_api_key"] = body["postiz_api_key"].strip()
            if "default_max_clips" in body:
                cfg["default_max_clips"] = max(1, min(10, int(body["default_max_clips"])))
            if "default_platforms" in body and isinstance(body["default_platforms"], list):
                cfg["default_platforms"] = [str(p) for p in body["default_platforms"][:8]]
            safe_write_json(CONFIG_PATH, cfg, private=True)
            self.send_json(HTTPStatus.OK, public_config(cfg))
            return

        if path == "/api/jobs":
            try:
                url = validate_url(str(body.get("url") or ""))
            except ValueError as exc:
                self.send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                return

            cfg = load_config()
            try:
                max_clips = max(1, min(10, int(body.get("max_clips") or cfg["default_max_clips"])))
            except (TypeError, ValueError):
                self.send_json(HTTPStatus.BAD_REQUEST, {"error": "Clip count must be a number."})
                return
            fit = str(body.get("fit") or "crop")
            if fit not in {"crop", "blur"}:
                fit = "crop"
            integrations_raw = body.get("integrations")
            integrations = list(dict.fromkeys(str(value) for value in integrations_raw if str(value))) if isinstance(integrations_raw, list) else []
            if not integrations:
                self.send_json(HTTPStatus.BAD_REQUEST, {"error": "Select at least one Postiz channel so Postiz can create draft posts for the clips."})
                return

            job_id = dt.datetime.now().strftime("%Y%m%d_%H%M%S_") + uuid.uuid4().hex[:6]
            job: dict[str, Any] = {
                "id": job_id,
                "url": url,
                "title": url,
                "uploader": "",
                "status": "queued",
                "progress": 4,
                "max_clips": max_clips,
                "fit": fit,
                "integrations": integrations,
                "clip_method": "postiz",
                "duration": 0,
                "thumbnail_url": "",
                "source_url": "",
                "clips": [],
                "logs": [f"[{dt.datetime.now().strftime('%H:%M:%S')}] Job queued."],
                "error": None,
                "created_at": now_iso(),
                "updated_at": now_iso(),
            }
            with STATE_LOCK:
                JOBS[job_id] = job
                save_job(job)

            JOB_EXECUTOR.submit(run_job_pipeline, job_id)
            self.send_json(HTTPStatus.CREATED, job)
            return

        if path == "/api/queue":
            job_id = str(body.get("job_id") or "")
            clip_id = str(body.get("clip_id") or "")
            with STATE_LOCK:
                job = JOBS.get(job_id)
                if not job:
                    self.send_json(HTTPStatus.NOT_FOUND, {"error": "Job not found."})
                    return
                clip = next((c for c in job.get("clips", []) if c["id"] == clip_id), None)
                if not clip:
                    self.send_json(HTTPStatus.NOT_FOUND, {"error": "Clip not found."})
                    return
                item = {
                    "id": uuid.uuid4().hex[:10],
                    "job_id": job_id,
                    "clip_id": clip_id,
                    "job_title": job.get("title", ""),
                    "clip_title": clip.get("title", ""),
                    "video_url": clip.get("video_url", ""),
                    "thumbnail_url": clip.get("thumbnail_url", ""),
                    "file_path": clip.get("file_path", ""),
                    "caption": str(body.get("caption") or clip.get("suggested_caption") or ""),
                    "hashtags": str(body.get("hashtags") or "#shorts #clips"),
                    "platforms": body.get("platforms") if isinstance(body.get("platforms"), list) else ["youtube"],
                    "scheduled_at": str(body.get("scheduled_at") or ""),
                    "integration_id": str(body.get("integration_id") or ""),
                    "status": "draft",
                    "last_response": None,
                    "created_at": now_iso(),
                    "updated_at": now_iso(),
                }
                QUEUE.append(item)
                safe_write_json(QUEUE_PATH, QUEUE)
            self.send_json(HTTPStatus.CREATED, item)
            return

        if path == "/api/queue/update":
            item_id = str(body.get("id") or "")
            with STATE_LOCK:
                item = next((q for q in QUEUE if q["id"] == item_id), None)
                if not item:
                    self.send_json(HTTPStatus.NOT_FOUND, {"error": "Queue item not found."})
                    return
                for field in ("caption", "hashtags", "scheduled_at", "integration_id"):
                    if field in body and isinstance(body[field], str):
                        item[field] = body[field]
                if "platforms" in body and isinstance(body["platforms"], list):
                    item["platforms"] = [str(p) for p in body["platforms"]]
                item["updated_at"] = now_iso()
                safe_write_json(QUEUE_PATH, QUEUE)
            self.send_json(HTTPStatus.OK, item)
            return

        if path == "/api/postiz/publish":
            item_id = str(body.get("id") or "")
            with STATE_LOCK:
                item = next((q for q in QUEUE if q["id"] == item_id), None)
                if not item:
                    self.send_json(HTTPStatus.NOT_FOUND, {"error": "Queue item not found."})
                    return
                snapshot = dict(item)
            try:
                resp = postiz_upload_and_create(snapshot, load_config())
            except Exception as exc:
                with STATE_LOCK:
                    item = next((q for q in QUEUE if q["id"] == item_id), None)
                    if item:
                        item["status"] = "failed"
                        item["last_response"] = str(exc)
                        item["updated_at"] = now_iso()
                        safe_write_json(QUEUE_PATH, QUEUE)
                self.send_json(HTTPStatus.BAD_GATEWAY, {"error": str(exc)})
                return

            with STATE_LOCK:
                item = next((q for q in QUEUE if q["id"] == item_id), None)
                if item:
                    item["status"] = "sent"
                    item["last_response"] = resp
                    item["updated_at"] = now_iso()
                    safe_write_json(QUEUE_PATH, QUEUE)
            self.send_json(HTTPStatus.OK, {"ok": True, "response": resp, "item": item})
            return

        self.send_json(HTTPStatus.NOT_FOUND, {"error": "Route not found."})

    def do_DELETE(self) -> None:  # noqa: N802
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path

        if path.startswith("/api/jobs/"):
            job_id = path.split("/api/jobs/", 1)[1].strip("/")
            with STATE_LOCK:
                removed = JOBS.pop(job_id, None)
            if not removed:
                self.send_json(HTTPStatus.NOT_FOUND, {"error": "Job not found."})
                return
            job_dir = (JOBS_DIR / job_id).resolve()
            if JOBS_DIR.resolve() in job_dir.parents and job_dir.exists():
                shutil.rmtree(job_dir, ignore_errors=True)
            self.send_json(HTTPStatus.OK, {"deleted": job_id})
            return

        if path.startswith("/api/queue/"):
            item_id = path.split("/api/queue/", 1)[1].strip("/")
            with STATE_LOCK:
                before = len(QUEUE)
                QUEUE[:] = [q for q in QUEUE if q["id"] != item_id]
                safe_write_json(QUEUE_PATH, QUEUE)
            if len(QUEUE) == before:
                self.send_json(HTTPStatus.NOT_FOUND, {"error": "Queue item not found."})
                return
            self.send_json(HTTPStatus.OK, {"deleted": item_id})
            return

        self.send_json(HTTPStatus.NOT_FOUND, {"error": "Route not found."})


def main() -> None:
    init_workspace()
    httpd = ThreadingHTTPServer((HOST, PORT), ClipdeskHandler)
    print(f"Clipdesk listening at http://{HOST}:{PORT}", flush=True)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nStopping Clipdesk...", flush=True)
    finally:
        httpd.server_close()


if __name__ == "__main__":
    main()
