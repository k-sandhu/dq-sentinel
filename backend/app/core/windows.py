"""Maintenance windows (#61): "this dataset is mid-load, hold the alarms".

A window is ``{"days": [0..6], "start": "HH:MM", "end": "HH:MM", "tz": "UTC"}``
evaluated in its own IANA timezone (stdlib zoneinfo, DST-correct). ``days`` are
Python weekdays (0=Monday) of the day the window *starts*; ``start > end`` wraps
past midnight (23:00-01:00 on Monday covers Monday 23:00 to Tuesday 01:00).

Windows never stop a check from running or its results from persisting: they
only hold outbound notifications and stamp the run so the suppression is
visible (core/notify.py).
"""

from __future__ import annotations

from datetime import UTC, datetime, time
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


def parse_hhmm(value: str) -> time:
    hh, mm = value.split(":")
    if len(hh) != 2 or len(mm) != 2:
        raise ValueError(f"time must be HH:MM, got {value!r}")
    return time(int(hh), int(mm))


def valid_tz(name: str) -> bool:
    try:
        ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        return False
    return True


def _matches(window: dict, now_utc: datetime) -> bool:
    try:
        tz = ZoneInfo(window.get("tz") or "UTC")
        start = parse_hhmm(window["start"])
        end = parse_hhmm(window["end"])
    except (KeyError, ValueError, ZoneInfoNotFoundError):
        return False  # malformed stored entry: never suppress on garbage
    if start == end:
        return False  # zero-length window
    days = set(window.get("days") or [])
    local = now_utc.astimezone(tz)
    t = local.time()
    if start < end:
        return local.weekday() in days and start <= t < end
    # Wrap past midnight: the evening part of a listed day, or the early-morning
    # part of the day after a listed day.
    if t >= start and local.weekday() in days:
        return True
    return t < end and (local.weekday() - 1) % 7 in days


def in_window(windows: list[dict] | None, now: datetime) -> bool:
    """True if ``now`` (naive = UTC) falls inside any of ``windows``."""
    if not windows:
        return False
    now_utc = now if now.tzinfo else now.replace(tzinfo=UTC)
    return any(_matches(w, now_utc) for w in windows if isinstance(w, dict))
