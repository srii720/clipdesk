#!/usr/bin/env python3
"""Clipdesk: native localhost bridge for yt-dlp, ClipsAI/ffmpeg, and Postiz.

Zero third-party Python dependencies are required to run this server.
It automatically detects locally installed yt-dlp, ClipsAI, ffmpeg/ffprobe,
and a local Postiz backend (without Docker).
"""

from __future__ import annotations

import datetime as dt
from concurrent.futures import ThreadPoolExecutor
import html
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
    "default_aspect": "9:16",
    "default_max_clips": 3,
    "default_clip_seconds": 35,
    "default_platforms": ["youtube", "instagram", "x"],
}

mimetypes.add_type("video/mp4", ".mp4")
mimetypes.add_type("text/vtt", ".vtt")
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


def find_python_for_clipsai() -> str | None:
    candidates: list[str] = []
    venv_py = ROOT_DIR / ".venv" / "bin" / "python"
    if venv_py.is_file():
        candidates.append(str(venv_py))
    sys_py = shutil.which("python3")
    if sys_py:
        candidates.append(sys_py)
    for py in candidates:
        try:
            proc = subprocess.run(
                [py, "-c", "import importlib.util; print('ok' if importlib.util.find_spec('clipsai') else '')"],
                capture_output=True,
                text=True,
                timeout=8,
                env=extended_env(),
            )
            if proc.returncode == 0 and "ok" in proc.stdout:
                return py
        except (OSError, subprocess.SubprocessError):
            continue
    return None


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
            if data.get("status") in {"queued", "downloading", "transcribing", "clipping", "rendering"}:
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
    ffprobe_bin = find_binary("ffprobe")
    uv_bin = find_binary("uv")
    node_bin = find_binary("node")
    pnpm_bin = find_binary("pnpm")
    clipsai_py = find_python_for_clipsai()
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
            "clipsai": {
                "ready": bool(clipsai_py),
                "python": clipsai_py,
                "fallback": bool(ffmpeg_bin),
                "hint": "Run ./setup.sh --with-clipsai for topic-based clipping. FFmpeg segmentation works immediately.",
            },
            "ffmpeg": {
                "ready": bool(ffmpeg_bin and ffprobe_bin),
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
                "hint": "Drafts save locally in Postiz Queue. Start your local Postiz backend and add an API key to publish directly.",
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


def parse_vtt_segments(vtt_path: Path) -> list[dict[str, Any]]:
    try:
        text = vtt_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []

    time_re = re.compile(
        r"(?:(\d+):)?(\d{2}):(\d{2})\.(\d{3})\s*-->\s*(?:(\d+):)?(\d{2}):(\d{2})\.(\d{3})"
    )

    def to_seconds(h: str | None, m: str, s: str, ms: str) -> float:
        return int(h or 0) * 3600 + int(m) * 60 + int(s) + int(ms) / 1000.0

    segments: list[dict[str, Any]] = []
    last_text = ""
    blocks = re.split(r"\n\s*\n", text)
    for block in blocks:
        lines = [line.strip() for line in block.splitlines() if line.strip()]
        if not lines:
            continue
        match = None
        text_lines: list[str] = []
        for idx, line in enumerate(lines):
            m = time_re.search(line)
            if m:
                match = m
                text_lines = lines[idx + 1 :]
                break
        if not match or not text_lines:
            continue
        start = to_seconds(match.group(1), match.group(2), match.group(3), match.group(4))
        end = to_seconds(match.group(5), match.group(6), match.group(7), match.group(8))
        raw_line = " ".join(text_lines)
        clean = re.sub(r"<[^>]+>", "", raw_line)
        clean = html.unescape(re.sub(r"\s+", " ", clean)).strip()
        if not clean or clean == last_text:
            continue
        last_text = clean
        segments.append({"start": round(start, 2), "end": round(end, 2), "text": clean})
    return segments


def snippet_for_window(segments: list[dict[str, Any]], start: float, end: float, max_chars: int = 280) -> str:
    if not segments:
        return ""
    picked = [s["text"] for s in segments if s["end"] >= start and s["start"] <= end]
    joined = re.sub(r"\s+", " ", " ".join(picked)).strip()
    if len(joined) > max_chars:
        joined = joined[: max_chars - 3].rsplit(" ", 1)[0] + "..."
    return joined


def ffprobe_duration(ffprobe_bin: str, video_path: Path) -> float:
    proc = subprocess.run(
        [
            ffprobe_bin,
            "-v",
            "error",
            "-show_entries",
            "format=duration",
            "-of",
            "default=noprint_wrappers=1:nokey=1",
            str(video_path),
        ],
        capture_output=True,
        text=True,
        timeout=20,
        env=extended_env(),
    )
    if proc.returncode != 0:
        return 0.0
    try:
        return max(0.0, float(proc.stdout.strip()))
    except ValueError:
        return 0.0


def find_h264_encoder(ffmpeg_bin: str) -> str:
    """Prefer Apple's hardware encoder when this FFmpeg build provides it."""
    try:
        proc = subprocess.run(
            [ffmpeg_bin, "-hide_banner", "-encoders"],
            capture_output=True,
            text=True,
            timeout=5,
            env=extended_env(),
        )
        if proc.returncode == 0 and "h264_videotoolbox" in proc.stdout:
            return "h264_videotoolbox"
    except (OSError, subprocess.SubprocessError):
        pass
    return "libx264"


def video_encoder_args(encoder: str) -> list[str]:
    if encoder == "h264_videotoolbox":
        return ["-c:v", encoder, "-b:v", "4M"]
    return ["-c:v", "libx264", "-preset", "veryfast", "-crf", "23", "-threads", "4"]


def run_clipsai_finder(python_bin: str, video_path: Path, max_clips: int, clip_seconds: int) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    script = r"""
import json, sys
from clipsai import ClipFinder, Transcriber

video_path = sys.argv[1]
max_clips = int(sys.argv[2])
target_len = float(sys.argv[3])

transcriber = Transcriber()
transcription = transcriber.transcribe(audio_file_path=video_path)
clipfinder = ClipFinder()
clips = clipfinder.find_clips(transcription=transcription)

out_clips = []
for c in clips:
    dur = float(c.end_time) - float(c.start_time)
    if dur < 6:
        continue
    out_clips.append({
        "start": round(float(c.start_time), 2),
        "end": round(min(float(c.end_time), float(c.start_time) + max(target_len * 1.6, 60.0)), 2),
        "title": "",
    })
    if len(out_clips) >= max_clips:
        break

segs = []
for s in getattr(transcription, "sentences", []) or []:
    segs.append({
        "start": round(float(s.start_time), 2),
        "end": round(float(s.end_time), 2),
        "text": str(s.text).strip(),
    })

print(json.dumps({"clips": out_clips, "segments": segs}))
"""
    proc = subprocess.run(
        [python_bin, "-c", script, str(video_path), str(max_clips), str(clip_seconds)],
        capture_output=True,
        text=True,
        timeout=900,
        env=extended_env(),
    )
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr.strip() or proc.stdout.strip() or "ClipsAI failed")
    payload = json.loads(proc.stdout.strip().splitlines()[-1])
    return payload.get("clips", []), payload.get("segments", [])


def build_fallback_windows(duration: float, max_clips: int, clip_seconds: int, segments: list[dict[str, Any]]) -> list[dict[str, Any]]:
    if duration <= 0:
        return []
    clip_len = min(float(clip_seconds), duration)
    if duration <= clip_len + 2:
        return [{"start": 0.0, "end": round(duration, 2)}]

    usable_start = min(8.0, duration * 0.05) if duration > 90 else 0.0
    usable_end = duration - (min(8.0, duration * 0.05) if duration > 90 else 0.0)
    span = max(clip_len, usable_end - usable_start)
    count = max(1, min(max_clips, int(span // max(clip_len * 0.85, 10.0)) or 1))
    if count == 1:
        start = usable_start
        return [{"start": round(start, 2), "end": round(min(duration, start + clip_len), 2)}]

    step = (span - clip_len) / (count - 1)
    windows: list[dict[str, Any]] = []
    for idx in range(count):
        start = usable_start + idx * step
        if segments:
            nearest = min(segments, key=lambda s: abs(s["start"] - start))
            if abs(nearest["start"] - start) <= 4.0 and nearest["start"] + 8.0 < duration:
                start = max(0.0, float(nearest["start"]))
        end = min(duration, start + clip_len)
        windows.append({"start": round(start, 2), "end": round(end, 2)})
    return windows


def format_timestamp(seconds: float) -> str:
    total = int(max(0, round(seconds)))
    h, rem = divmod(total, 3600)
    m, s = divmod(rem, 60)
    if h:
        return f"{h}:{m:02d}:{s:02d}"
    return f"{m}:{s:02d}"


def build_default_caption(video_title: str, snippet: str, clip_index: int) -> str:
    clean_title = (video_title or "New clip").strip()
    if snippet:
        lead = snippet[:180].rstrip(".")
        return f"{lead}.\n\nFrom: {clean_title} (Clip {clip_index})"
    return f"{clean_title} - Clip {clip_index}"


def run_job_pipeline(job_id: str) -> None:
    with STATE_LOCK:
        job = JOBS.get(job_id)
        if not job:
            return
        url = job["url"]
        aspect = job["aspect"]
        max_clips = int(job["max_clips"])
        clip_seconds = int(job["clip_seconds"])
        use_clipsai = bool(job.get("use_clipsai", True))

    job_dir = JOBS_DIR / job_id
    job_dir.mkdir(parents=True, exist_ok=True)
    clips_dir = job_dir / "clips"
    clips_dir.mkdir(parents=True, exist_ok=True)

    ytdlp_bin = find_binary("yt-dlp")
    ffmpeg_bin = find_binary("ffmpeg")
    ffprobe_bin = find_binary("ffprobe")
    video_encoder = find_h264_encoder(ffmpeg_bin) if ffmpeg_bin else "libx264"

    if not ytdlp_bin:
        append_log(job_id, "yt-dlp is missing. Run ./setup.sh to install it into .venv.", status="error", progress=0)
        with STATE_LOCK:
            JOBS[job_id]["error"] = "yt-dlp is not installed yet. Run ./setup.sh in this folder, then try again."
            save_job(JOBS[job_id])
        return
    if not ffmpeg_bin or not ffprobe_bin:
        append_log(job_id, "ffmpeg/ffprobe is missing. Install via: brew install ffmpeg", status="error", progress=0)
        with STATE_LOCK:
            JOBS[job_id]["error"] = "ffmpeg or ffprobe is missing. Install with Homebrew: brew install ffmpeg."
            save_job(JOBS[job_id])
        return

    try:
        append_log(job_id, f"Downloading metadata, subtitles, and video from {url}", status="downloading", progress=12)
        output_tpl = str(job_dir / "source.%(ext)s")
        cmd = [
            ytdlp_bin,
            "--no-playlist",
            "--write-info-json",
            "--write-thumbnail",
            "--write-sub",
            "--write-auto-sub",
            "--sub-lang",
            "en.*,en",
            "--sub-format",
            "vtt",
            "-f",
            "bestvideo[ext=mp4][height<=1080]+bestaudio[ext=m4a]/best[ext=mp4]/best",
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
            matches = [p for p in job_dir.glob("source.*") if p.suffix.lower() in {".mp4", ".mkv", ".webm", ".mov"}]
            if not matches:
                raise RuntimeError("yt-dlp finished without saving a playable video file.")
            source_video = matches[0]

        info_json = job_dir / "source.info.json"
        meta: dict[str, Any] = {}
        if info_json.is_file():
            raw_meta = safe_load_json(info_json, {})
            if isinstance(raw_meta, dict):
                meta = {
                    "title": raw_meta.get("title") or "Untitled video",
                    "uploader": raw_meta.get("uploader") or raw_meta.get("channel") or "",
                    "duration": raw_meta.get("duration") or 0,
                    "webpage_url": raw_meta.get("webpage_url") or url,
                    "description": (raw_meta.get("description") or "")[:600],
                }
        duration = float(meta.get("duration") or 0) or ffprobe_duration(ffprobe_bin, source_video)
        meta["duration"] = round(duration, 2)

        thumb_files = [p for p in job_dir.glob("source.*") if p.suffix.lower() in {".jpg", ".jpeg", ".png", ".webp"}]
        thumb_rel = f"/media/{job_id}/{thumb_files[0].name}" if thumb_files else ""

        vtt_files = sorted(job_dir.glob("source*.vtt"))
        segments: list[dict[str, Any]] = []
        if vtt_files:
            segments = parse_vtt_segments(vtt_files[0])
            append_log(job_id, f"Loaded {len(segments)} subtitle lines from {vtt_files[0].name}")

        with STATE_LOCK:
            JOBS[job_id]["title"] = meta.get("title", "Untitled video")
            JOBS[job_id]["uploader"] = meta.get("uploader", "")
            JOBS[job_id]["duration"] = duration
            JOBS[job_id]["thumbnail_url"] = thumb_rel
            JOBS[job_id]["source_url"] = f"/media/{job_id}/{source_video.name}"
            JOBS[job_id]["metadata"] = meta
            save_job(JOBS[job_id])

        append_log(job_id, "Analyzing video for clip boundaries", status="clipping", progress=45)
        clip_method = "ffmpeg-segmenter"
        windows: list[dict[str, Any]] = []
        clipsai_py = find_python_for_clipsai() if use_clipsai else None

        if clipsai_py:
            try:
                append_log(job_id, "Running ClipsAI transcriber and clip finder", status="transcribing", progress=52)
                found_windows, found_segs = run_clipsai_finder(clipsai_py, source_video, max_clips, clip_seconds)
                if found_segs:
                    segments = found_segs
                if found_windows:
                    windows = found_windows
                    clip_method = "clipsai"
                    append_log(job_id, f"ClipsAI selected {len(windows)} clip windows.")
                else:
                    append_log(job_id, "ClipsAI returned no clip windows; falling back to FFmpeg segmentation.")
            except Exception as exc:
                append_log(job_id, f"ClipsAI unavailable for this run ({exc}); using FFmpeg segmentation.")

        if not windows:
            windows = build_fallback_windows(duration, max_clips, clip_seconds, segments)
            append_log(job_id, f"Prepared {len(windows)} clip windows with FFmpeg segmenter.")

        if not windows:
            raise RuntimeError("Could not compute clip segments from this video.")

        rendered_clips: list[dict[str, Any]] = []
        total = len(windows)
        for idx, win in enumerate(windows, start=1):
            start = float(win["start"])
            end = float(win["end"])
            clip_len = max(1.0, end - start)
            clip_id = f"clip_{idx:02d}"
            out_mp4 = clips_dir / f"{clip_id}.mp4"
            out_jpg = clips_dir / f"{clip_id}.jpg"
            pct = 60 + int((idx - 1) / max(1, total) * 35)
            append_log(
                job_id,
                f"Rendering {clip_id} ({format_timestamp(start)} to {format_timestamp(end)}, {aspect})",
                status="rendering",
                progress=pct,
            )

            vf_filters = []
            if aspect == "9:16":
                vf_filters.append("crop='min(iw,ih*9/16)':'min(ih,iw*16/9)'")
                vf_filters.append("scale=720:1280:force_original_aspect_ratio=increase,crop=720:1280")
            else:
                vf_filters.append("scale='min(1280,iw)':-2")

            ff_cmd = [
                ffmpeg_bin,
                "-y",
                "-ss",
                f"{start:.2f}",
                "-i",
                str(source_video),
                "-t",
                f"{clip_len:.2f}",
                "-vf",
                ",".join(vf_filters),
                *video_encoder_args(video_encoder),
                "-c:a",
                "aac",
                "-b:a",
                "128k",
                "-movflags",
                "+faststart",
                str(out_mp4),
            ]
            ff_proc = subprocess.run(ff_cmd, capture_output=True, text=True, timeout=300, env=extended_env())
            if ff_proc.returncode != 0 and video_encoder == "h264_videotoolbox":
                append_log(job_id, "Apple hardware encoding failed; retrying this clip with the software encoder.")
                codec_start = ff_cmd.index("-c:v")
                codec_end = ff_cmd.index("-c:a")
                ff_cmd[codec_start:codec_end] = video_encoder_args("libx264")
                ff_proc = subprocess.run(ff_cmd, capture_output=True, text=True, timeout=300, env=extended_env())
            if ff_proc.returncode != 0:
                raise RuntimeError(f"FFmpeg failed on {clip_id}: " + (ff_proc.stderr or "")[-240:])

            subprocess.run(
                [
                    ffmpeg_bin,
                    "-y",
                    "-ss",
                    f"{min(1.0, clip_len / 2):.2f}",
                    "-i",
                    str(out_mp4),
                    "-frames:v",
                    "1",
                    "-q:v",
                    "4",
                    str(out_jpg),
                ],
                capture_output=True,
                text=True,
                timeout=30,
                env=extended_env(),
            )

            snippet = snippet_for_window(segments, start, end)
            clip_title = win.get("title") or f"Clip {idx} ({format_timestamp(start)} to {format_timestamp(end)})"
            rendered_clips.append(
                {
                    "id": clip_id,
                    "index": idx,
                    "title": clip_title,
                    "start": start,
                    "end": end,
                    "duration": round(clip_len, 2),
                    "aspect": aspect,
                    "video_url": f"/media/{job_id}/clips/{out_mp4.name}",
                    "thumbnail_url": f"/media/{job_id}/clips/{out_jpg.name}" if out_jpg.is_file() else thumb_rel,
                    "file_path": str(out_mp4),
                    "size_bytes": out_mp4.stat().st_size if out_mp4.is_file() else 0,
                    "transcript": snippet,
                    "suggested_caption": build_default_caption(meta.get("title", ""), snippet, idx),
                }
            )

        with STATE_LOCK:
            job = JOBS[job_id]
            job["clip_method"] = clip_method
            job["clips"] = rendered_clips
            job["transcript_count"] = len(segments)
            job["error"] = None
            save_job(job)

        append_log(job_id, f"Finished: {len(rendered_clips)} clips ready to preview or queue in Postiz.", status="ready", progress=100)

    except Exception as exc:
        with STATE_LOCK:
            job = JOBS.get(job_id)
            if job:
                job["error"] = str(exc)
                save_job(job)
        append_log(job_id, f"Error: {exc}", status="error", progress=0)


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
            for key in ("postiz_url", "postiz_frontend_url", "postiz_dir", "default_aspect"):
                if key in body and isinstance(body[key], str):
                    cfg[key] = body[key].strip()
            if "postiz_api_key" in body and isinstance(body["postiz_api_key"], str):
                if body["postiz_api_key"].strip() == "__CLEAR__":
                    cfg["postiz_api_key"] = ""
                elif body["postiz_api_key"].strip():
                    cfg["postiz_api_key"] = body["postiz_api_key"].strip()
            if "default_max_clips" in body:
                cfg["default_max_clips"] = max(1, min(10, int(body["default_max_clips"])))
            if "default_clip_seconds" in body:
                cfg["default_clip_seconds"] = max(10, min(180, int(body["default_clip_seconds"])))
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
            aspect = str(body.get("aspect") or cfg["default_aspect"])
            if aspect not in {"9:16", "16:9"}:
                aspect = "9:16"
            try:
                max_clips = max(1, min(10, int(body.get("max_clips") or cfg["default_max_clips"])))
                clip_seconds = max(10, min(180, int(body.get("clip_seconds") or cfg["default_clip_seconds"])))
            except (TypeError, ValueError):
                self.send_json(HTTPStatus.BAD_REQUEST, {"error": "Clip count and length must be numbers."})
                return

            job_id = dt.datetime.now().strftime("%Y%m%d_%H%M%S_") + uuid.uuid4().hex[:6]
            job: dict[str, Any] = {
                "id": job_id,
                "url": url,
                "title": url,
                "uploader": "",
                "status": "queued",
                "progress": 4,
                "aspect": aspect,
                "max_clips": max_clips,
                "clip_seconds": clip_seconds,
                "use_clipsai": bool(body.get("use_clipsai", False)),
                "clip_method": "",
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
