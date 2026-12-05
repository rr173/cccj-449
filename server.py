#!/usr/bin/env python3
"""Top-level entry point for the music-room scheduling HTTP service."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from music_scheduler.http_server import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main())
