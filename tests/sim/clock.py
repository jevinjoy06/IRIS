"""SimClock: a ``hub.clock.Clock`` whose time only moves when the test advances it.

``sleep(s)`` parks the caller until simulated time reaches ``now + s``. ``advance`` / ``run_until`` wake sleepers
in time order and *drain the event loop* between wakeups, so everything a wakeup unblocks runs (at that same
simulated instant) before the next sleeper fires. Nothing sleeps for real.
"""
from __future__ import annotations

import asyncio
import heapq
import itertools
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

MONO_ORIGIN = 1000.0
MAX_DRAIN_YIELDS = 2000


def parse_start(start: "str | datetime", tz: str = "UTC") -> datetime:
    """Aware datetime from an ISO string/datetime; a naive value is taken as local time in ``tz``."""
    zone = ZoneInfo(tz) if tz != "UTC" else timezone.utc
    dt = datetime.fromisoformat(start) if isinstance(start, str) else start
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=zone)
    return dt


async def drain_loop() -> None:
    """Yield to the event loop until no other task is immediately runnable."""
    loop = asyncio.get_running_loop()
    quiet = 0
    for _ in range(MAX_DRAIN_YIELDS):
        await asyncio.sleep(0)
        ready = getattr(loop, "_ready", None)
        if ready is not None and len(ready) == 0:
            quiet += 1
            if quiet >= 2:
                return
        else:
            quiet = 0


class SimClock:
    def __init__(self, start: "str | datetime" = "2026-11-20T09:00", tz: str = "UTC") -> None:
        self.tz_name = tz
        self.tz = ZoneInfo(tz) if tz != "UTC" else timezone.utc
        self._start = parse_start(start, tz).astimezone(timezone.utc)
        self._offset = 0.0
        self._sleepers: list[tuple[float, int, asyncio.Future]] = []
        self._seq = itertools.count()
        self.wakeups = 0

    # -- hub.clock.Clock ---------------------------------------------------------------------------------
    def now(self) -> datetime:
        return self._start + timedelta(seconds=self._offset)

    def local_now(self) -> datetime:
        return self.now().astimezone(self.tz)

    def time(self) -> float:
        return self.now().timestamp()

    def monotonic(self) -> float:
        return MONO_ORIGIN + self._offset

    async def sleep(self, seconds: float) -> None:
        if seconds <= 0:
            await asyncio.sleep(0)
            return
        fut = asyncio.get_running_loop().create_future()
        heapq.heappush(self._sleepers, (self._offset + seconds, next(self._seq), fut))
        await fut

    # -- driving -----------------------------------------------------------------------------------------
    @property
    def pending_sleepers(self) -> int:
        return sum(1 for _, _, f in self._sleepers if not f.done())

    def at(self, hhmm_or_iso: str) -> datetime:
        """An aware instant: ``HH:MM`` is on the scenario's first local date, else an ISO datetime."""
        text = hhmm_or_iso.strip()
        if len(text) <= 5 and ":" in text:
            h, m = (int(p) for p in text.split(":"))
            local = self._start.astimezone(self.tz)  # HH:MM is always on the scenario's first local day
            return local.replace(hour=h, minute=m, second=0, microsecond=0)
        return parse_start(text, self.tz_name)

    async def run_until(self, target: "datetime | str") -> None:
        """Advance to ``target`` (aware datetime, ISO string or HH:MM), waking sleepers in time order."""
        if not isinstance(target, datetime):
            target = self.at(target)
        goal = (target - self._start).total_seconds()
        if goal < self._offset:
            raise ValueError(f"cannot move the clock backwards ({target.isoformat()} < {self.now().isoformat()})")
        await drain_loop()
        while self._sleepers and self._sleepers[0][0] <= goal:
            wake_at, _, fut = heapq.heappop(self._sleepers)
            if fut.done():
                continue
            self._offset = max(self._offset, wake_at)
            self.wakeups += 1
            fut.set_result(None)
            await drain_loop()
        self._offset = goal
        await drain_loop()

    async def advance(self, seconds: float) -> None:
        await self.run_until(self.now() + timedelta(seconds=seconds))

    def jump(self, seconds: float) -> None:
        """Move time forward WITHOUT waking sleepers on the way (laptop sleep / clock-jump chaos)."""
        self._offset += seconds
