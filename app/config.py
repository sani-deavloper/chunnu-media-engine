"""Engine configuration — everything comes from environment variables.

A minimal .env loader is included so no extra dependency is needed:
if a file named .env exists in the engine root, its KEY=VALUE lines are
loaded (existing environment variables always win).
"""
import os
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent


def _load_dotenv() -> None:
    env_file = BASE_DIR / ".env"
    if not env_file.is_file():
        return
    for raw in env_file.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


_load_dotenv()


def _int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, default))
    except (TypeError, ValueError):
        return default


# --- Service ---------------------------------------------------------------
API_KEY = os.environ.get("CME_API_KEY", "")
HOST = os.environ.get("CME_HOST", "127.0.0.1")
PORT = _int("CME_PORT", 8077)

# --- Storage ---------------------------------------------------------------
STORAGE_DIR = Path(os.environ.get("CME_STORAGE_DIR", str(BASE_DIR / "storage")))
SOURCES_DIR = STORAGE_DIR / "sources"
JOBS_DIR = STORAGE_DIR / "jobs"
DB_PATH = STORAGE_DIR / "engine.db"

# --- Limits / TTLs ---------------------------------------------------------
MAX_UPLOAD_MB = _int("CME_MAX_UPLOAD_MB", 500)
MAX_UPLOAD_BYTES = MAX_UPLOAD_MB * 1024 * 1024
DOWNLOAD_TTL_MINUTES = _int("CME_DOWNLOAD_TTL_MINUTES", 60)
SOURCE_TTL_MINUTES = _int("CME_SOURCE_TTL_MINUTES", 120)
RATE_LIMIT_PER_MINUTE = _int("CME_RATE_LIMIT_PER_MINUTE", 30)
MAX_WORKERS = _int("CME_MAX_WORKERS", 2)
JOB_TIMEOUT_SECONDS = _int("CME_JOB_TIMEOUT_SECONDS", 1800)
URL_DOWNLOAD_TIMEOUT = _int("CME_URL_DOWNLOAD_TIMEOUT", 120)

# --- Binaries ---------------------------------------------------------------
FFMPEG = os.environ.get("CME_FFMPEG", "ffmpeg")
FFPROBE = os.environ.get("CME_FFPROBE", "ffprobe")


def ensure_storage() -> None:
    SOURCES_DIR.mkdir(parents=True, exist_ok=True)
    JOBS_DIR.mkdir(parents=True, exist_ok=True)
