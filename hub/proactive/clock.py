"""A tiny injectable clock for the proactive layer.

Everything time-dependent in ``hub.proactive`` (plays, runner, feedback, budgets) takes a
``Clock`` so tests can drive "a Tuesday 08:05" deterministically. ``SystemClock`` is the
production default; ``FakeClock`` only moves when told to.
"""
from __future__ import annotations

import time
from datetime import datetime, timedelta


class Clock:
    """Wall clock. ``now()`` is a timezone-aware local datetime; ``time()`` epoch seconds."""

    def now(self) -> datetime:
        return datetime.now().astimezone()

    def time(self) -> float:
        return self.now().timestamp()

    def monotonic(self) -> float:
        return time.monotonic()


SystemClock = Clock


class FakeClock(Clock):
    """Deterministic clock. ``start`` may be naive (taken as local time) or aware."""

    def __init__(self, start: datetime | str | None = None):
        if start is None:
            start = datetime(2026, 11, 19, 8, 0)
        if isinstance(start, str):
            start = datetime.fromisoformat(start)
        self._now = start.astimezone() if start.tzinfo else start.astimezone()
        self._mono = 0.0

    def now(self) -> datetime:
        return self._now

    def monotonic(self) -> float:
        return self._mono

    def advance(self, seconds: float = 0, *, minutes: float = 0, hours: float = 0, days: float = 0) -> datetime:
        delta = timedelta(seconds=seconds, minutes=minutes, hours=hours, days=days)
        self._now = self._now + delta
        self._mono += delta.total_seconds()
        return self._now

    def set(self, value: datetime | str) -> datetime:
        if isinstance(value, str):
            value = datetime.fromisoformat(value)
        self._now = value.astimezone()
        return self._now


def parse_window(value: str) -> tuple[int, int] | None:
    """'23:00-07:30' -> (minute_of_day_start, minute_of_day_end); '' or junk -> None.
    The window may wrap midnight (start > end)."""
    import re

    m = re.match(r"^\s*(\d{1,2}):(\d{2})\s*-\s*(\d{1,2}):(\d{2})\s*$", value or "")
    if not m:
        m2 = re.match(r"^\s*(\d{1,2})\s*-\s*(\d{1,2})\s*$", value or "")
        if not m2:
            return None
        h1, mi1, h2, mi2 = int(m2.group(1)), 0, int(m2.group(2)), 0
    else:
        h1, mi1, h2, mi2 = (int(g) for g in m.groups())
    if not (0 <= h1 <= 24 and 0 <= h2 <= 24 and 0 <= mi1 < 60 and 0 <= mi2 < 60):
        return None
    start, end = (h1 * 60 + mi1) % 1440, (h2 * 60 + mi2) % 1440
    if start == end:
        return None
    return start, end


def in_window(window: tuple[int, int] | None, now: datetime) -> bool:
    if not window:
        return False
    start, end = window
    m = now.hour * 60 + now.minute
    return start <= m < end if start < end else (m >= start or m < end)
