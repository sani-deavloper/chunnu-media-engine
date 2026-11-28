"""Security: API-key auth, per-IP rate limiting, YouTube refusal, SSRF guard."""
import hmac
import ipaddress
import socket
import time
from collections import defaultdict, deque
from urllib.parse import urlparse

from fastapi import HTTPException, Request

from . import config

# Hosts that are always refused: the engine never touches YouTube content.
YOUTUBE_HOSTS = (
    "youtube.com",
    "youtu.be",
    "youtube-nocookie.com",
    "googlevideo.com",
)


def require_api_key(request: Request) -> None:
    """Dependency: every /api/v1/media/* route except download needs the key."""
    provided = request.headers.get("x-api-key", "")
    if not config.API_KEY or not hmac.compare_digest(provided, config.API_KEY):
        raise HTTPException(status_code=401, detail="Missing or invalid API key.")


class RateLimiter:
    """Simple in-memory sliding-window limiter (per process, per IP)."""

    def __init__(self, limit_per_minute: int):
        self.limit = limit_per_minute
        self.hits: dict[str, deque] = defaultdict(deque)

    def check(self, ip: str) -> None:
        now = time.monotonic()
        window = self.hits[ip]
        while window and window[0] < now - 60:
            window.popleft()
        if len(window) >= self.limit:
            raise HTTPException(
                status_code=429,
                detail="Too many requests. Please wait a minute and try again.",
            )
        window.append(now)


rate_limiter = RateLimiter(config.RATE_LIMIT_PER_MINUTE)


def rate_limit(request: Request) -> None:
    rate_limiter.check(request.client.host if request.client else "unknown")


def is_youtube_url(url: str) -> bool:
    try:
        host = (urlparse(url).hostname or "").lower()
    except ValueError:
        return False
    return any(host == h or host.endswith("." + h) for h in YOUTUBE_HOSTS)


def assert_public_url(url: str) -> None:
    """SSRF guard: http/https only, and EVERY resolved IP must be public.

    Raises HTTPException(400) when the URL is unacceptable. Called before a
    download starts and again for every redirect hop.
    """
    parts = urlparse(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise HTTPException(status_code=400, detail="Only http(s) URLs are accepted.")
    host = parts.hostname
    if is_youtube_url(url):
        raise HTTPException(
            status_code=400,
            detail=(
                "YouTube URLs are not accepted by the media engine. "
                "YouTube videos are previewed on the website with the official "
                "player only; the engine processes files you own or are "
                "authorised to use."
            ),
        )
    # Literal IP hosts are checked directly; names are resolved.
    try:
        ipaddress.ip_address(host)
        ips = [host]
    except ValueError:
        try:
            infos = socket.getaddrinfo(host, None, proto=socket.IPPROTO_TCP)
        except socket.gaierror:
            raise HTTPException(status_code=400, detail="The URL host could not be resolved.")
        ips = sorted({info[4][0] for info in infos})
        if not ips:
            raise HTTPException(status_code=400, detail="The URL host could not be resolved.")
    for raw in ips:
        ip = ipaddress.ip_address(raw)
        if (
            ip.is_private
            or ip.is_loopback
            or ip.is_link_local
            or ip.is_reserved
            or ip.is_multicast
            or ip.is_unspecified
        ):
            raise HTTPException(
                status_code=400,
                detail="URLs pointing to private, loopback or reserved addresses are not allowed.",
            )
