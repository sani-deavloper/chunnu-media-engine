"""Job store (SQLite), background worker and the FFmpeg runners.

Job records live in a small SQLite database so the engine runs with zero
external services. To move to MySQL later, only this module's SQL layer
needs swapping — the API and the job lifecycle stay identical.

Downloads: when a job is created it gets a random download token. Only the
token's SHA-256 hash is stored; the plain token is returned ONCE in the
create response (a "job ticket" the client keeps). The download link
becomes usable when the job finishes and stops working after
CME_DOWNLOAD_TTL_MINUTES.
"""
import hashlib
import json
import re
import secrets
import shutil
import sqlite3
import subprocess
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from . import config
from .probe import ProbeError, run_ffprobe, summarize

_executor: ThreadPoolExecutor | None = None
_lock = threading.Lock()


# ---------------------------------------------------------------------------
# Database
# ---------------------------------------------------------------------------
def _db() -> sqlite3.Connection:
    conn = sqlite3.connect(config.DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    return conn


def init_db() -> None:
    config.ensure_storage()
    with _db() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS sources (
                id TEXT PRIMARY KEY,
                path TEXT NOT NULL,
                original_name TEXT NOT NULL,
                summary TEXT NOT NULL,
                created_at INTEGER NOT NULL,
                expires_at INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS jobs (
                id TEXT PRIMARY KEY,
                source_id TEXT NOT NULL,
                kind TEXT NOT NULL,
                params TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'queued',
                output_path TEXT,
                output_name TEXT,
                output_format TEXT,
                size_bytes INTEGER,
                token_hash TEXT,
                expires_at INTEGER,
                error TEXT,
                created_at INTEGER NOT NULL,
                updated_at INTEGER NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_jobs_token ON jobs(token_hash);
            """
        )


def _now() -> int:
    return int(time.time())


# ---------------------------------------------------------------------------
# Sources (analyzed uploads / URL downloads)
# ---------------------------------------------------------------------------
def create_source(path: Path, original_name: str, summary: dict) -> str:
    source_id = uuid.uuid4().hex
    dest_dir = config.SOURCES_DIR / source_id
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = dest_dir / path.name
    path.replace(dest)
    now = _now()
    with _db() as conn:
        conn.execute(
            "INSERT INTO sources (id, path, original_name, summary, created_at, expires_at)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (source_id, str(dest), original_name, json.dumps(summary),
             now, now + config.SOURCE_TTL_MINUTES * 60),
        )
    return source_id


def get_source(source_id: str) -> dict | None:
    if not re.fullmatch(r"[a-f0-9]{32}", source_id or ""):
        return None
    with _db() as conn:
        row = conn.execute("SELECT * FROM sources WHERE id = ?", (source_id,)).fetchone()
    if row is None or row["expires_at"] < _now():
        return None
    return {
        "id": row["id"],
        "path": Path(row["path"]),
        "original_name": row["original_name"],
        "summary": json.loads(row["summary"]),
        "expires_at": row["expires_at"],
    }


# ---------------------------------------------------------------------------
# Jobs
# ---------------------------------------------------------------------------
def create_job(source_id: str, kind: str, params: dict) -> tuple[str, str]:
    """Create a job and its download token. Returns (job_id, plain_token)."""
    job_id = uuid.uuid4().hex
    token = secrets.token_urlsafe(32)
    now = _now()
    with _db() as conn:
        conn.execute(
            "INSERT INTO jobs (id, source_id, kind, params, status, token_hash,"
            " created_at, updated_at) VALUES (?, ?, ?, ?, 'queued', ?, ?, ?)",
            (job_id, source_id, kind, json.dumps(params),
             hashlib.sha256(token.encode()).hexdigest(), now, now),
        )
    _get_executor().submit(_run_job, job_id)
    return job_id, token


def get_job(job_id: str) -> dict | None:
    if not re.fullmatch(r"[a-f0-9]{32}", job_id or ""):
        return None
    with _db() as conn:
        row = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
    return dict(row) if row else None


def get_job_by_token(token: str) -> dict | None:
    if not token or len(token) > 200:
        return None
    token_hash = hashlib.sha256(token.encode()).hexdigest()
    with _db() as conn:
        row = conn.execute("SELECT * FROM jobs WHERE token_hash = ?", (token_hash,)).fetchone()
    if row is None or row["status"] != "done":
        return None
    if row["expires_at"] is None or row["expires_at"] < _now():
        return None
    return dict(row)


def _update_job(job_id: str, **fields) -> None:
    fields["updated_at"] = _now()
    cols = ", ".join(f"{k} = ?" for k in fields)
    with _db() as conn:
        conn.execute(f"UPDATE jobs SET {cols} WHERE id = ?", (*fields.values(), job_id))


def _get_executor() -> ThreadPoolExecutor:
    global _executor
    with _lock:
        if _executor is None:
            _executor = ThreadPoolExecutor(
                max_workers=config.MAX_WORKERS, thread_name_prefix="cme-worker"
            )
        return _executor


# ---------------------------------------------------------------------------
# FFmpeg runners
# ---------------------------------------------------------------------------
def _safe_stem(name: str) -> str:
    stem = Path(name).stem
    stem = re.sub(r"[^A-Za-z0-9._-]", "_", stem).strip("._") or "media"
    return stem[:60]


def _ffmpeg_args(kind: str, params: dict, src: Path, out: Path) -> list[str]:
    args = [config.FFMPEG, "-y", "-hide_banner", "-loglevel", "error", "-i", str(src)]
    if kind == "convert":
        quality = params.get("quality", "original")
        if quality != "original":
            # The min() expression is single-quoted INSIDE the filter string:
            # ffmpeg's filtergraph parser splits arguments at unquoted commas.
            # min() also guarantees downscale-only — never upscale.
            args += ["-vf", f"scale=-2:'min({int(quality)},ih)'"]
        args += ["-codec:v", "libx264", "-pix_fmt", "yuv420p",
                 "-codec:a", "aac", "-b:a", "160k",
                 "-movflags", "+faststart", str(out)]
    elif kind == "audio":
        bitrate = int(params.get("bitrate", 192))
        args += ["-vn", "-codec:a", "libmp3lame", "-b:a", f"{bitrate}k",
                 "-map_metadata", "0", str(out)]
    elif kind == "compress":
        crf = max(20, min(40, int(params.get("crf", 28))))
        args += ["-codec:v", "libx264", "-pix_fmt", "yuv420p", "-crf", str(crf),
                 "-preset", "medium", "-codec:a", "aac", "-b:a", "128k",
                 "-movflags", "+faststart", str(out)]
    else:  # pragma: no cover
        raise ValueError(f"Unknown job kind {kind}")
    return args


def _run_job(job_id: str) -> None:
    job = get_job(job_id)
    if job is None:
        return
    source = get_source(job["source_id"])
    if source is None:
        _update_job(job_id, status="error",
                    error="The source file has expired. Please analyze it again.")
        return
    params = json.loads(job["params"])
    kind = job["kind"]
    stem = _safe_stem(source["original_name"])
    if kind == "convert":
        q = params.get("quality", "original")
        suffix = "-converted" if q == "original" else f"-converted-{q}p"
        ext, out_format = "mp4", "MP4 (H.264 + AAC)"
    elif kind == "audio":
        suffix, ext, out_format = "-audio", "mp3", "MP3"
    else:
        suffix, ext, out_format = "-compressed", "mp4", "MP4 (H.264 + AAC)"
    job_dir = config.JOBS_DIR / job_id
    job_dir.mkdir(parents=True, exist_ok=True)
    out_path = job_dir / f"output.{ext}"
    _update_job(job_id, status="processing")
    try:
        proc = subprocess.run(
            _ffmpeg_args(kind, params, source["path"], out_path),
            capture_output=True, text=True, timeout=config.JOB_TIMEOUT_SECONDS,
        )
        if proc.returncode != 0 or not out_path.is_file() or out_path.stat().st_size == 0:
            tail = (proc.stderr or "").strip().splitlines()[-2:]
            raise RuntimeError("Conversion failed. " + " ".join(tail)[:300])
        # Verify the output really is media before offering it for download.
        summarize(run_ffprobe(out_path), out_path.stat().st_size)
    except (RuntimeError, ProbeError, subprocess.TimeoutExpired) as exc:
        _update_job(job_id, status="error", error=str(exc)[:500])
        return
    _update_job(
        job_id,
        status="done",
        output_path=str(out_path),
        output_name=f"{stem}{suffix}.{ext}",
        output_format=out_format,
        size_bytes=out_path.stat().st_size,
        expires_at=_now() + config.DOWNLOAD_TTL_MINUTES * 60,
    )


# ---------------------------------------------------------------------------
# Cleanup — expired sources, jobs and their files (also run from cron)
# ---------------------------------------------------------------------------
def cleanup_expired() -> dict:
    now = _now()
    removed = {"sources": 0, "jobs": 0}
    with _db() as conn:
        rows = conn.execute(
            "SELECT id, path FROM sources WHERE expires_at < ?", (now,)
        ).fetchall()
        for row in rows:
            shutil.rmtree(Path(row["path"]).parent, ignore_errors=True)
            conn.execute("DELETE FROM sources WHERE id = ?", (row["id"],))
            removed["sources"] += 1
        rows = conn.execute(
            "SELECT id, output_path FROM jobs"
            " WHERE expires_at IS NOT NULL AND expires_at < ?",
            (now,),
        ).fetchall()
        for row in rows:
            if row["output_path"]:
                shutil.rmtree(Path(row["output_path"]).parent, ignore_errors=True)
            conn.execute("DELETE FROM jobs WHERE id = ?", (row["id"],))
            removed["jobs"] += 1
        # Paranoia sweep: jobs that never finished and are a week old.
        conn.execute(
            "DELETE FROM jobs WHERE expires_at IS NULL AND created_at < ?",
            (now - 7 * 24 * 3600,),
        )
    return removed
