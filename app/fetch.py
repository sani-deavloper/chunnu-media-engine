"""Safe download of a direct media-file URL into engine storage.

- SSRF guard runs before the first request and again on EVERY redirect hop
  (max 3 redirects).
- The body is streamed to disk with a hard size cap.
- The caller must still verify the result with ffprobe — a URL is never
  trusted just because of its name or Content-Type.
"""
import urllib.error
import urllib.request
from pathlib import Path

from fastapi import HTTPException

from . import config
from .security import assert_public_url

MAX_REDIRECTS = 3


class _GuardedRedirectHandler(urllib.request.HTTPRedirectHandler):
    def __init__(self) -> None:
        self.hops = 0

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        self.hops += 1
        if self.hops > MAX_REDIRECTS:
            raise HTTPException(status_code=400, detail="The URL redirected too many times.")
        assert_public_url(newurl)  # re-check every hop (SSRF + YouTube refusal)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def download_url(url: str, dest: Path) -> str:
    """Download `url` to `dest` (streaming, size-capped). Returns final URL."""
    assert_public_url(url)
    handler = _GuardedRedirectHandler()
    opener = urllib.request.build_opener(handler)
    req = urllib.request.Request(
        url, headers={"User-Agent": "ChunnuMediaEngine/1.0 (+media processing)"}
    )
    try:
        with opener.open(req, timeout=config.URL_DOWNLOAD_TIMEOUT) as resp:
            ctype = (resp.headers.get_content_type() or "").lower()
            if ctype and not (
                ctype.startswith("video/") or ctype.startswith("audio/")
                or ctype == "application/octet-stream"
            ):
                raise HTTPException(
                    status_code=400,
                    detail="That URL did not return a media file. Paste a direct "
                           "link to a media file you own or are authorised to use.",
                )
            written = 0
            with dest.open("wb") as fh:
                while True:
                    chunk = resp.read(1024 * 1024)
                    if not chunk:
                        break
                    written += len(chunk)
                    if written > config.MAX_UPLOAD_BYTES:
                        fh.close()
                        dest.unlink(missing_ok=True)
                        raise HTTPException(
                            status_code=413,
                            detail=f"The file is larger than the {config.MAX_UPLOAD_MB} MB limit.",
                        )
                    fh.write(chunk)
            return resp.geturl()
    except HTTPException:
        raise
    except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError, OSError) as exc:
        dest.unlink(missing_ok=True)
        raise HTTPException(status_code=400, detail=f"The file could not be downloaded: {exc}")
