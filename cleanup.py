#!/usr/bin/env python3
"""Standalone cleanup for the Chunnu Media Engine.

Deletes expired sources, finished-job outputs and their database rows.
Run it from cron (see deploy/cleanup.cron) — the engine also cleans up
once at startup, but a busy server should not rely on restarts.

Usage:  .venv/bin/python cleanup.py
"""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from app import jobs  # noqa: E402


def main() -> int:
    jobs.init_db()
    removed = jobs.cleanup_expired()
    print(json.dumps({"removed": removed}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
