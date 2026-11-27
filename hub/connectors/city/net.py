"""The ONLY network path of the city connector: default-deny host allowlist, read-only GET, polite.

* https only, exact hostname must be in ``sources.ALLOWED_HOSTS`` (no userinfo, default port), checked before
  anything is sent; redirects are NOT followed (a 3xx is an error, so a redirect can never leave the allowlist).
* identifying User-Agent carrying the owner's contact (required: no contact, no request),
* per-host rate limit (requests per minute and per day), ``Retry-After`` honoured, one request in flight per host,
* response capped at ``MAX_BYTES`` while streaming, hard timeout,
* every attempt writes an audit row through ``AUDIT`` (host and source only, never the query string).
Tests inject ``_transport`` (httpx.MockTransport) so nothing here opens a socket under test.
"""
from __future__ import annotations

import asyncio
import logging
import time
from collections import defaultdict, deque
from typing import Callable
from urllib.parse import urlsplit

import httpx

from hub.connectors.city.sources import ALLOWED_HOSTS

log = logging.getLogger("iris.connectors.city")

MAX_BYTES = 5_000_000
TIMEOUT_S = 15.0
PER_HOST_PER_MIN = 20
PER_HOST_PER_DAY = 2000

_transport: httpx.AsyncBaseTransport | None = None      # tests only
_now: Callable[[], float] = time.monotonic
_locks: dict[str, asyncio.Lock] = {}
_recent: dict[str, deque] = defaultdict(deque)
_daily: dict[tuple[str, str], int] = defaultdict(int)
_blocked_until: dict[str, float] = {}


class FetchError(Exception):
    """A fetch was refused or failed. ``str(e)`` is user-safe (no URL, no upstream body)."""


def _audit(source: str, host: str, ok: bool, error: str | None = None, size: int = 0) -> None:
    try:
        from hub.connectors import audit
        audit.record("city", f"fetch_{source}", cap="read", actor="fetch", ok=ok, error=error,
                     args={"host": host}, result_size=size)
    except Exception as e:  # noqa: BLE001 - audit trouble never breaks a read
        log.warning("city audit failed: %s", type(e).__name__)


AUDIT = _audit


def reset() -> None:
    _locks.clear()
    _recent.clear()
    _daily.clear()
    _blocked_until.clear()


def check_url(url: object) -> str:
    """Hostname if the URL may be fetched, else FetchError."""
    if not isinstance(url, str) or len(url) > 2000:
        raise FetchError("invalid address")
    try:
        p = urlsplit(url)
        port = p.port
    except ValueError:
        raise FetchError("invalid address") from None
    if p.scheme != "https" or p.username or p.password or port not in (None, 443):
        raise FetchError("only plain https addresses are allowed")
    host = (p.hostname or "").lower()
    if host not in ALLOWED_HOSTS:
        raise FetchError("that host is not on the city-data allowlist")
    return host


def _budget(host: str) -> None:
    now = _now()
    until = _blocked_until.get(host, 0.0)
    if until > now:
        raise FetchError(f"{host} asked us to slow down; retrying later")
    q = _recent[host]
    while q and now - q[0] > 60:
        q.popleft()
    day = time.strftime("%Y-%m-%d")
    if len(q) >= PER_HOST_PER_MIN or _daily[(host, day)] >= PER_HOST_PER_DAY:
        raise FetchError(f"request budget for {host} reached; using cached data")
    q.append(now)
    _daily[(host, day)] += 1


async def get(url: str, *, source: str, contact: str, params: dict | None = None,
              accept: str = "*/*") -> bytes:
    """GET ``url`` (allowlisted) and return the body bytes. Raises FetchError only."""
    host = check_url(url)
    if not isinstance(contact, str) or not contact.strip() or any(c in contact for c in "\r\n"):
        raise FetchError("set a contact (email or URL) in the city connector settings first; public agencies "
                         "require an identifying User-Agent")
    headers = {"User-Agent": f"IRIS-citydata/1.0 (personal assistant; {contact.strip()[:120]})", "Accept": accept}
    lock = _locks.setdefault(host, asyncio.Lock())
    async with lock:                                        # one request in flight per host
        try:
            _budget(host)
        except FetchError as e:
            AUDIT(source, host, False, str(e))
            raise
        from hub.connectors.egress import check_url as egress_check
        egress_check(url)
        try:
            async with httpx.AsyncClient(timeout=TIMEOUT_S, follow_redirects=False, transport=_transport) as client:
                async with client.stream("GET", url, params=params, headers=headers) as r:
                    if r.status_code in (429, 503):
                        try:
                            wait = float(r.headers.get("retry-after", "60"))
                        except ValueError:
                            wait = 60.0
                        _blocked_until[host] = _now() + max(1.0, min(wait, 3600.0))
                        raise FetchError(f"{host} is busy (HTTP {r.status_code}); backing off")
                    if 300 <= r.status_code < 400:
                        raise FetchError("the server tried to redirect; refused")
                    if r.status_code != 200:
                        raise FetchError(f"{host} answered HTTP {r.status_code}")
                    buf = bytearray()
                    async for chunk in r.aiter_bytes():
                        buf.extend(chunk)
                        if len(buf) > MAX_BYTES:
                            raise FetchError("response too large; refused")
        except FetchError as e:
            AUDIT(source, host, False, str(e))
            raise
        except (httpx.HTTPError, asyncio.TimeoutError) as e:
            AUDIT(source, host, False, type(e).__name__)
            raise FetchError(f"could not reach {host} ({type(e).__name__})") from None
    AUDIT(source, host, True, None, len(buf))
    return bytes(buf)
