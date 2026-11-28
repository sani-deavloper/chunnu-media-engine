"""Chunnu Media Engine — FastAPI + FFmpeg media processing backend.

Processes ONLY media files the user owns or is authorised to use
(direct uploads or direct media-file URLs). YouTube URLs are refused:
no extraction, downloading or caching of YouTube content, ever.
"""
