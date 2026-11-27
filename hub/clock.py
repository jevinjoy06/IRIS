"""Clock seam: every autonomy-path time read goes through ``clock.get()``.

``RealClock`` is the default and behaves exactly like the stdlib calls it
wraps. Tests (and the autonomy testbed) install a fake clock with
``use(clock)`` so time-driven code runs without real sleeping.
"""
from __future__ import annotations

import asyncio
import contextlib
import time
from datetime import datetime, timezone
from typing import Iterator, Protocol, runtime_checkable


@runtime_checkable
class Clock(Protocol):
    def now(self) -> datetime:
        """Aware UTC datetime."""

    def local_now(self) -> datetime:
        """Aware datetime in the local timezone."""

    def time(self) -> float:
        """Epoch seconds."""

    def monotonic(self) -> float:
        """Monotonic seconds (arbitrary origin)."""

    async def sleep(self, seconds: float) -> None:
        """Suspend for ``seconds`` of this clock's time."""


class RealClock:
    def now(self) -> datetime:
        return datetime.now(timezone.utc)

    def local_now(self) -> datetime:
        return datetime.now().astimezone()

    def time(self) -> float:
        return time.time()

    def monotonic(self) -> float:
        return time.monotonic()

    async def sleep(self, seconds: float) -> None:
        await asyncio.sleep(seconds)


_REAL = RealClock()
_current: Clock = _REAL


def get() -> Clock:
    return _current


def set_for_tests(clock: Clock | None) -> Clock:
    """Install ``clock`` (None = real); returns the previous clock."""
    global _current
    prev = _current
    _current = clock if clock is not None else _REAL
    return prev


@contextlib.contextmanager
def use(clock: Clock) -> Iterator[Clock]:
    prev = set_for_tests(clock)
    try:
        yield clock
    finally:
        set_for_tests(prev)
