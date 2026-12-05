"""Minute parsing for integer-minute scheduling coordinates.

The core scheduler always uses integer minutes.  API callers may additionally
supply ``HH:MM`` minute-of-day values or ISO-8601 timestamps; these are
converted once at the service boundary.
"""

from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Any


def parse_minute(value: Any, field: str = "minute", *,
                 minimum: int | None = None,
                 maximum: int | None = None,
                 default: int | None = None) -> int:
    if value is None or value == "":
        if default is not None:
            return default
        raise ValueError(f"{field} is required")
    if isinstance(value, bool):
        raise ValueError(f"{field} must be an integer minute value")
    if isinstance(value, int):
        result = value
    elif isinstance(value, float):
        if not value.is_integer():
            raise ValueError(f"{field} must be an integer minute count")
        result = int(value)
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            raise ValueError(f"{field} must not be empty")
        try:
            result = int(text)
        except ValueError:
            clock = re.fullmatch(r"(\d{1,2}):(\d{2})(?::(\d{2}))?", text)
            if clock:
                hour, minute, _second = clock.groups()
                if int(hour) > 23 or int(minute) > 59:
                    raise ValueError(f"{field} has an invalid HH:MM value: {text}")
                result = int(hour) * 60 + int(minute)
            else:
                try:
                    normalized = text.replace("Z", "+00:00")
                    parsed = datetime.fromisoformat(normalized)
                except ValueError as exc:
                    raise ValueError(
                        f"{field} must be integer minutes, HH:MM, or ISO-8601"
                    ) from exc
                if parsed.tzinfo is None:
                    # The local simulation model has no timezone context; use
                    # UTC so naive timestamps are deterministic.
                    parsed = parsed.replace(tzinfo=timezone.utc)
                result = int(parsed.timestamp() // 60)
    else:
        raise ValueError(f"{field} must be an integer minute value")

    if minimum is not None and result < minimum:
        raise ValueError(f"{field} must be >= {minimum}")
    if maximum is not None and result > maximum:
        raise ValueError(f"{field} must be <= {maximum}")
    return result
