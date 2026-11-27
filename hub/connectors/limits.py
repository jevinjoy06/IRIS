"""Per-connector rate limiting and quotas, with friendly errors.

A token bucket (calls_per_minute, burst), a penalty window set from a provider 429 / Retry-After, and daily
call / write caps (counted from the audit log so they survive restarts). The clock is injectable for tests.
"""
from __future__ import annotations

import threading
import time
from datetime import datetime, timezone
from typing import Callable

from hub.connectors.base import RateLimited
from hub.connectors.manifest import Limits


class _Bucket:
    def __init__(self, limits: Limits, clock: Callable[[], float]):
        self.limits = limits
        self.clock = clock
        self.tokens = float(max(limits.burst, 1))
        self.updated = clock()
        self.blocked_until = 0.0


class LimitGuard:
    def __init__(self, clock: Callable[[], float] = time.monotonic):
        self._clock = clock
        self._buckets: dict[str, _Bucket] = {}
        self._daily: dict[tuple[str, str, str], int] = {}     # (connector, day, 'calls'|'writes') -> used
        self._lock = threading.Lock()

    def reset(self) -> None:
        with self._lock:
            self._buckets.clear()
            self._daily.clear()

    def _bucket(self, cid: str, limits: Limits) -> _Bucket:
        b = self._buckets.get(cid)
        if b is None or b.limits != limits:
            b = self._buckets[cid] = _Bucket(limits, self._clock)
        return b

    def penalize(self, cid: str, limits: Limits, retry_after: float) -> None:
        """The provider said slow down (429 / Retry-After): refuse calls until the window passes."""
        with self._lock:
            b = self._bucket(cid, limits)
            b.blocked_until = max(b.blocked_until, self._clock() + max(0.0, min(retry_after, 3600.0)))

    def check(self, cid: str, name: str, limits: Limits, *, write: bool,
              today_calls: int = 0, today_writes: int = 0,
              load_calls: Callable[[], int] | None = None, load_writes: Callable[[], int] | None = None,
              task_key: str | None = None) -> None:
        """Consume one call or raise RateLimited with a message the user can act on.

        Daily caps are ATOMIC: under the lock the in-memory counter (seeded once per day from ``load_*``, i.e. the
        audit log) is checked and incremented in one step, so N concurrent calls can never overshoot a cap
        (increment-then-check, rolled back when any limit refuses)."""
        with self._lock:
            now = self._clock()
            b = self._bucket(cid, limits)
            if b.blocked_until > now:
                wait = b.blocked_until - now
                raise RateLimited(f"{name} asked IRIS to slow down; try again in about {int(wait) + 1}s.", wait)
            day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
            kc, kw = (cid, day, "calls"), (cid, day, "writes")
            if limits.daily_calls and kc not in self._daily:
                self._daily[kc] = load_calls() if load_calls else today_calls
            if write and limits.daily_writes and kw not in self._daily:
                self._daily[kw] = load_writes() if load_writes else today_writes
            if limits.daily_calls and self._daily[kc] >= limits.daily_calls:
                raise RateLimited(f"Daily limit of {limits.daily_calls} {name} calls reached; it resets tomorrow.",
                                  3600.0)
            if write and limits.daily_writes and self._daily[kw] >= limits.daily_writes:
                raise RateLimited(f"Daily limit of {limits.daily_writes} {name} changes reached "
                                  "(a safety cap); it resets tomorrow.", 3600.0)
            kt = (cid, "task", task_key) if (write and limits.task_writes and task_key) else None
            if kt is not None and self._daily.get(kt, 0) >= limits.task_writes:
                raise RateLimited(f"This task already made {limits.task_writes} {name} changes (a safety cap); "
                                  "ask again in a new request to continue.", 60.0)
            if limits.calls_per_minute:
                rate = limits.calls_per_minute / 60.0
                b.tokens = min(float(max(limits.burst, 1)), b.tokens + (now - b.updated) * rate)
                b.updated = now
                if b.tokens < 1.0:
                    wait = (1.0 - b.tokens) / rate
                    raise RateLimited(f"Too many {name} requests; try again in about {int(wait) + 1}s.", wait)
                b.tokens -= 1.0
            if limits.daily_calls:
                self._daily[kc] += 1
            if write and limits.daily_writes:
                self._daily[kw] += 1
            if kt is not None:
                if kt not in self._daily and sum(1 for k in self._daily if k[1] == "task") > 2000:
                    for k in [k for k in self._daily if k[1] == "task"][:1000]:
                        del self._daily[k]            # bound memory; oldest tasks are long finished
                self._daily[kt] = self._daily.get(kt, 0) + 1


guard = LimitGuard()
