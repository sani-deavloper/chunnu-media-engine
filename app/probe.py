"""Media analysis with ffprobe + the Quality Manager.

The Quality Manager is honest by construction: it only offers output
resolutions that are <= the ACTUAL source height (plus "original").
It never invents a resolution the source does not support.
"""
import json
import subprocess
from pathlib import Path

from . import config

# Container families accepted (verified from ffprobe output, never from the
# filename alone). ffprobe reports e.g. "mov,mp4,m4a,3gp,3g2,mj2".
ALLOWED_FORMAT_TOKENS = {
    "mp4", "mov", "m4a", "matroska", "webm", "avi", "mpeg", "mp3", "wav", "ogg",
}
ALLOWED_EXTENSIONS = {"mp4", "webm", "mov", "mkv", "avi", "mpg", "mpeg",
                      "mp3", "m4a", "ogg", "wav"}
QUALITY_HEIGHTS = (360, 480, 720, 1080)
MP3_BITRATES = (128, 192, 256, 320)


class ProbeError(Exception):
    pass


def run_ffprobe(path: Path) -> dict:
    try:
        proc = subprocess.run(
            [config.FFPROBE, "-v", "error", "-print_format", "json",
             "-show_format", "-show_streams", str(path)],
            capture_output=True, text=True, timeout=60,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ProbeError(f"ffprobe could not run: {exc}")
    if proc.returncode != 0:
        raise ProbeError("The file could not be read as media (ffprobe failed).")
    try:
        return json.loads(proc.stdout)
    except json.JSONDecodeError:
        raise ProbeError("The file could not be read as media (bad probe output).")


def summarize(probe: dict, size_bytes: int) -> dict:
    """Turn raw ffprobe JSON into the engine's stable media summary."""
    fmt = probe.get("format", {}) or {}
    format_name = (fmt.get("format_name") or "").lower()
    tokens = {t.strip() for t in format_name.split(",") if t.strip()}
    if not tokens & ALLOWED_FORMAT_TOKENS:
        raise ProbeError(
            "Unsupported media format. Upload mp4, webm, mov, mkv, avi, mpg, "
            "mp3, m4a, ogg or wav files that you own or are authorised to use."
        )
    duration = None
    try:
        duration = round(float(fmt.get("duration")), 2)
    except (TypeError, ValueError):
        pass

    video = None
    audios = []
    for stream in probe.get("streams", []):
        if stream.get("codec_type") == "video" and video is None:
            # Skip attached pictures (cover art in audio files).
            if stream.get("disposition", {}).get("attached_pic") == 1:
                continue
            video = {
                "codec": stream.get("codec_name"),
                "width": stream.get("width"),
                "height": stream.get("height"),
            }
        elif stream.get("codec_type") == "audio":
            audios.append({
                "codec": stream.get("codec_name"),
                "channels": stream.get("channels"),
                "bit_rate": int(stream["bit_rate"]) if str(stream.get("bit_rate", "")).isdigit() else None,
            })
    if video is None and not audios:
        raise ProbeError("No video or audio stream was found in this file.")

    return {
        "format": format_name,
        "duration_seconds": duration,
        "size_bytes": size_bytes,
        "size_mb": round(size_bytes / 1048576, 2),
        "video": video,
        "audio": audios,
        "has_video": video is not None,
        "has_audio": len(audios) > 0,
    }


def quality_options(summary: dict) -> list[dict]:
    """Output options generated from the ACTUAL source — never more."""
    options: list[dict] = []
    video = summary.get("video")
    if video and video.get("height"):
        height = int(video["height"])
        options.append({"value": "original", "label": f"Original ({height}p)"})
        for h in QUALITY_HEIGHTS:
            if h <= height:
                options.append({"value": h, "label": f"{h}p"})
    return options


def processing_options(summary: dict) -> dict:
    return {
        "qualities": quality_options(summary),
        "mp3_bitrates": list(MP3_BITRATES) if summary.get("has_audio") or summary.get("has_video") else [],
    }
