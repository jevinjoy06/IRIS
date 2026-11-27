"""Connector health: a small state machine plus the token-refresh helper.

States (see base.py): disconnected, connecting, healthy, degraded (429/5xx/timeouts), needs_reconnect
(invalid_grant/401/revoked), disabled (kill switch / per-connector), blocked (local-only mode). ``Tracker``
holds the live facts; the registry derives the effective state from them plus the switches.
"""
from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field
from typing import Awaitable, Callable

from hub import logs
from hub.connectors import base
from hub.connectors.base import ConnectorError, NeedsReconnect, RateLimited, Unavailable

log = logging.getLogger("iris.connectors.health")

DEGRADED_AFTER = 3          # consecutive transient failures before 'degraded'


@dataclass
class Tracker:
    connected: bool = False
    needs_reconnect: bool = False
    connecting: bool = False
    consecutive_failures: int = 0
    last_ok: float | None = None
    last_error: str | None = None
    last_error_at: float | None = None
    status: dict = field(default_factory=dict)     # last status() result (account, scopes, capabilities)

    def ok(self) -> None:
        self.consecutive_failures = 0
        self.needs_reconnect = False
        self.last_ok = time.time()

    def fail(self, err: BaseException | str) -> None:
        msg = err.message if isinstance(err, ConnectorError) else (err if isinstance(err, str) else type(err).__name__)
        from hub.mcp import sanitize
        self.last_error = sanitize.clean_text(str(logs.redact(msg)), 300)
        self.last_error_at = time.time()
        if isinstance(err, NeedsReconnect):
            self.needs_reconnect = True
        else:
            self.consecutive_failures += 1

    def state(self) -> str:
        if self.needs_reconnect:
            return base.NEEDS_RECONNECT
        if self.connecting and not self.connected:
            return base.CONNECTING
        if not self.connected:
            return base.DISCONNECTED
        if self.consecutive_failures >= DEGRADED_AFTER:
            return base.DEGRADED
        return base.HEALTHY

    def to_public(self) -> dict:
        return {"state": self.state(), "last_ok": self.last_ok, "last_error": self.last_error,
                "last_error_at": self.last_error_at, "consecutive_failures": self.consecutive_failures}


_locks: dict[str, asyncio.Lock] = {}


def refresh_lock(connector_id: str) -> asyncio.Lock:
    """One refresh at a time per connection (a rotated refresh token must not be used twice)."""
    lock = _locks.get(connector_id)
    if lock is None:
        lock = _locks[connector_id] = asyncio.Lock()
    return lock


async def refresh_with_backoff(tracker: Tracker, do_refresh: Callable[[], Awaitable], *, connector_id: str = "",
                               attempts: int = 4, base_delay: float = 0.5, max_delay: float = 30.0,
                               sleep: Callable[[float], Awaitable] = asyncio.sleep):
    """Run ``do_refresh`` (async; refresh the access token and persist any rotated refresh token) with
    exponential backoff on transient failures.

    * NeedsReconnect (invalid_grant / revoked) -> mark the connection ``needs_reconnect`` and stop at once:
      no retry storm.
    * RateLimited -> wait the provider's Retry-After (capped), then retry.
    * Unavailable / other errors -> exponential backoff, then give up with the last error.
    Returns whatever ``do_refresh`` returns."""
    async with refresh_lock(connector_id):
        delay = base_delay
        last: BaseException | None = None
        for attempt in range(1, attempts + 1):
            try:
                result = await do_refresh()
                tracker.ok()
                return result
            except NeedsReconnect as e:
                tracker.fail(e)
                raise
            except RateLimited as e:
                last = e
                wait = min(max_delay, max(e.retry_after, delay))
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001 - transient: back off and retry
                last = e
                wait = delay
            if attempt == attempts:
                break
            await sleep(wait)
            delay = min(max_delay, delay * 2)
        tracker.fail(last if last is not None else "refresh failed")
        if isinstance(last, ConnectorError):
            raise last
        raise Unavailable("could not refresh the sign-in right now; will retry later")
