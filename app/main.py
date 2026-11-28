"""Chunnu Media Engine — FastAPI application.

Endpoints (all under /api/v1/media, X-API-Key auth except download):
  POST /analyze    multipart upload OR JSON/form {"url": "<direct media URL>"}
  POST /convert    {"source_id", "quality": "original"|360|480|720|1080}
  POST /audio      {"source_id", "bitrate": 128|192|256|320}
  POST /compress   {"source_id", "crf": 20..40}
  GET  /status?job_id=
  GET  /download?token=     (token is the credential — no API key needed)

Only user-owned / authorised media is processed. YouTube URLs are refused.
"""
import shutil
import uuid
from datetime import datetime, timezone
from pathlib import Path

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse

from . import config, jobs
from .fetch import download_url
from .probe import (MP3_BITRATES, ProbeError, processing_options, run_ffprobe,
                    summarize)
from .security import is_youtube_url, rate_limit, require_api_key

app = FastAPI(title="Chunnu Media Engine", version="1.0.0")


# ---------------------------------------------------------------------------
# Consistent JSON errors: {"success": false, "error": "..."}
# ---------------------------------------------------------------------------
@app.exception_handler(HTTPException)
async def http_error_handler(_request: Request, exc: HTTPException):
    return JSONResponse(
        status_code=exc.status_code,
        content={"success": False, "error": str(exc.detail)},
    )


@app.on_event("startup")
def _startup() -> None:
    if not config.API_KEY:
        raise RuntimeError(
            "CME_API_KEY is not set. Refusing to start an unauthenticated "
            "media engine. Set it in the environment or in engine/.env."
        )
    jobs.init_db()
    jobs.cleanup_expired()


def _iso(ts: int | None) -> str | None:
    if ts is None:
        return None
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat()


def _ext_from_name(name: str) -> str:
    ext = Path(name).suffix.lower().lstrip(".")
    return ext if ext else "bin"


async def _read_params(request: Request) -> tuple[dict, dict]:
    """Accept JSON bodies and form/multipart bodies uniformly.

    Returns (fields, files) where files maps field name -> (filename, bytes
    are NOT loaded; for uploads we use the form parts directly in analyze).
    """
    ctype = (request.headers.get("content-type") or "").lower()
    if ctype.startswith("application/json"):
        try:
            data = await request.json()
        except Exception:
            raise HTTPException(status_code=400, detail="Invalid JSON body.")
        return (data if isinstance(data, dict) else {}), {}
    return {}, {}


# ---------------------------------------------------------------------------
# Health (no auth — used by monitoring and the PHP integration check)
# ---------------------------------------------------------------------------
@app.get("/health")
def health():
    return {
        "success": True,
        "service": "chunnu-media-engine",
        "ffmpeg": shutil.which(config.FFMPEG) is not None,
        "ffprobe": shutil.which(config.FFPROBE) is not None,
    }


# ---------------------------------------------------------------------------
# Module 1+2: Media Analyzer + Quality Manager
# ---------------------------------------------------------------------------
@app.post("/api/v1/media/analyze", dependencies=[Depends(require_api_key), Depends(rate_limit)])
async def analyze(request: Request):
    ctype = (request.headers.get("content-type") or "").lower()
    tmp_name = f"incoming-{uuid.uuid4().hex}"
    tmp_dir = config.SOURCES_DIR / "_incoming"
    tmp_dir.mkdir(parents=True, exist_ok=True)
    tmp_path = tmp_dir / tmp_name
    original_name = "upload"

    try:
        if ctype.startswith("multipart/form-data") or ctype.startswith("application/x-www-form-urlencoded"):
            form = await request.form()
            upload = form.get("file")
            url = form.get("url")
            if upload is not None and getattr(upload, "filename", None):
                original_name = upload.filename
                written = 0
                with tmp_path.open("wb") as fh:
                    while True:
                        chunk = await upload.read(1024 * 1024)
                        if not chunk:
                            break
                        written += len(chunk)
                        if written > config.MAX_UPLOAD_BYTES:
                            raise HTTPException(
                                status_code=413,
                                detail=f"The file is larger than the {config.MAX_UPLOAD_MB} MB limit.",
                            )
                        fh.write(chunk)
            elif url:
                original_name = Path(str(url).split("?")[0]).name or "remote-file"
                download_url(str(url), tmp_path)
            else:
                raise HTTPException(status_code=400, detail="Upload a file or provide a direct media URL.")
        else:
            fields, _ = await _read_params(request)
            url = fields.get("url")
            if not url:
                raise HTTPException(status_code=400, detail="Provide a file upload or a JSON {\"url\": ...}.")
            if is_youtube_url(str(url)):
                # Clear, early refusal (assert_public_url would also catch it).
                raise HTTPException(
                    status_code=400,
                    detail="YouTube URLs are not accepted by the media engine. "
                           "YouTube videos are previewed on the website with the "
                           "official player only; the engine processes files you "
                           "own or are authorised to use.",
                )
            original_name = Path(str(url).split("?")[0]).name or "remote-file"
            download_url(str(url), tmp_path)

        if not tmp_path.is_file() or tmp_path.stat().st_size == 0:
            raise HTTPException(status_code=400, detail="No media data was received.")
        # Verify by content (ffprobe), never by filename.
        summary = summarize(run_ffprobe(tmp_path), tmp_path.stat().st_size)
    except ProbeError as exc:
        tmp_path.unlink(missing_ok=True)
        raise HTTPException(status_code=400, detail=str(exc))
    except HTTPException:
        tmp_path.unlink(missing_ok=True)
        raise

    ext = _ext_from_name(original_name)
    stored = tmp_dir / f"{tmp_name}.{ext}"
    tmp_path.replace(stored)
    source_id = jobs.create_source(stored, original_name, summary)
    source = jobs.get_source(source_id)
    return {
        "success": True,
        "source_id": source_id,
        "source_expires_at": _iso(source["expires_at"] if source else None),
        "media": summary,
        "options": processing_options(summary),
    }


def _get_source_or_404(source_id: str) -> dict:
    source = jobs.get_source(source_id or "")
    if source is None:
        raise HTTPException(
            status_code=404,
            detail="Source not found or expired. Please analyze the file again.",
        )
    return source


async def _fields(request: Request) -> dict:
    ctype = (request.headers.get("content-type") or "").lower()
    if ctype.startswith("application/json"):
        fields, _ = await _read_params(request)
        return fields
    form = await request.form()
    return dict(form)


def _create_job_response(source_id: str, kind: str, params: dict) -> dict:
    job_id, token = jobs.create_job(source_id, kind, params)
    return {
        "success": True,
        "job_id": job_id,
        "status": "queued",
        # Returned ONCE — the client keeps it to build the download URL.
        # Only its SHA-256 hash is stored server-side.
        "download_token": token,
        "download_path": "/api/v1/media/download?token=" + token,
    }


# ---------------------------------------------------------------------------
# Module 3: Video Converter
# ---------------------------------------------------------------------------
@app.post("/api/v1/media/convert", dependencies=[Depends(require_api_key), Depends(rate_limit)])
async def convert(request: Request):
    fields = await _fields(request)
    source = _get_source_or_404(str(fields.get("source_id", "")))
    summary = source["summary"]
    if not summary.get("has_video"):
        raise HTTPException(status_code=400, detail="This source has no video stream to convert.")
    allowed = {str(o["value"]) for o in processing_options(summary)["qualities"]}
    quality = str(fields.get("quality", "original"))
    if quality not in allowed:
        raise HTTPException(
            status_code=400,
            detail=f"Quality {quality} is not available for this source. "
                   f"Available: {', '.join(sorted(allowed))}.",
        )
    params = {"quality": quality if quality == "original" else int(quality)}
    return _create_job_response(source["id"], "convert", params)


# ---------------------------------------------------------------------------
# Module 4: MP3 Engine
# ---------------------------------------------------------------------------
@app.post("/api/v1/media/audio", dependencies=[Depends(require_api_key), Depends(rate_limit)])
async def audio(request: Request):
    fields = await _fields(request)
    source = _get_source_or_404(str(fields.get("source_id", "")))
    summary = source["summary"]
    if not summary.get("has_audio"):
        raise HTTPException(status_code=400, detail="This source has no audio stream to extract.")
    try:
        bitrate = int(fields.get("bitrate", 192))
    except (TypeError, ValueError):
        bitrate = -1
    if bitrate not in MP3_BITRATES:
        raise HTTPException(
            status_code=400,
            detail=f"Bitrate must be one of {', '.join(str(b) for b in MP3_BITRATES)} kbps.",
        )
    return _create_job_response(source["id"], "audio", {"bitrate": bitrate})


# ---------------------------------------------------------------------------
# Module 3b: Video Compressor
# ---------------------------------------------------------------------------
@app.post("/api/v1/media/compress", dependencies=[Depends(require_api_key), Depends(rate_limit)])
async def compress(request: Request):
    fields = await _fields(request)
    source = _get_source_or_404(str(fields.get("source_id", "")))
    if not source["summary"].get("has_video"):
        raise HTTPException(status_code=400, detail="This source has no video stream to compress.")
    try:
        crf = int(fields.get("crf", 28))
    except (TypeError, ValueError):
        crf = 28
    crf = max(20, min(40, crf))
    return _create_job_response(source["id"], "compress", {"crf": crf})


# ---------------------------------------------------------------------------
# Module 5: Download Manager — status + expiring download
# ---------------------------------------------------------------------------
@app.get("/api/v1/media/status", dependencies=[Depends(require_api_key), Depends(rate_limit)])
def status(job_id: str = ""):
    job = jobs.get_job(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Job not found.")
    out = {
        "success": True,
        "job_id": job["id"],
        "kind": job["kind"],
        "status": job["status"],
    }
    if job["status"] == "error":
        out["error"] = job["error"]
    if job["status"] == "done":
        out["result"] = {
            "file_name": job["output_name"],
            "format": job["output_format"],
            "size_bytes": job["size_bytes"],
            "size_mb": round((job["size_bytes"] or 0) / 1048576, 2),
            "download_path": "/api/v1/media/download",
            "expires_at": _iso(job["expires_at"]),
        }
    return out


@app.get("/api/v1/media/download", dependencies=[Depends(rate_limit)])
def download(token: str = ""):
    job = jobs.get_job_by_token(token)
    if job is None:
        raise HTTPException(status_code=404, detail="Download link is invalid or has expired.")
    path = Path(job["output_path"])
    if not path.is_file():
        raise HTTPException(status_code=404, detail="The processed file is no longer available.")
    return FileResponse(
        path,
        media_type="application/octet-stream",
        filename=job["output_name"] or path.name,
    )
