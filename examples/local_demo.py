#!/usr/bin/env python3
"""Run the built-in local room-model scenario without starting HTTP.

Usage: python3 examples/local_demo.py
"""

from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from music_scheduler.service import Service  # noqa: E402


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="music-demo-") as tmp:
        service = Service(Path(tmp) / "state.json")
        seeded = service.seed_demo({"base_minute": 1000, "reset": True})
        plan = seeded["initial_plan"]
        summary = {
            "base_minute": seeded["base_minute"],
            "rooms": [room["id"] for room in seeded["rooms"]],
            "doors": [door["id"] for door in seeded["doors"]],
            "courses": [course["id"] for course in seeded["courses"]],
            "plan_status": plan["status"],
            "assignments": [
                {
                    "course_id": item["course_id"],
                    "phase_index": item["phase_index"],
                    "room_id": item["room_id"],
                    "start": item["start"],
                    "end": item["end"],
                    "state": item["state"],
                }
                for item in plan["assignments"]
            ],
            "required_relocations": plan["required_relocations"],
        }
        print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
