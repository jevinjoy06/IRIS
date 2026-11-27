"""The ONLY network path of the weather connector: three fixed Open-Meteo hosts (geocoding, forecast, air quality), https GET, no key, no redirects.

* The hostname is chosen from ``HOSTS`` (never from user input) and the path is a constant of the caller; the user's
  text only ever travels as a URL-encoded query value.
* DNS goes through the shared SSRF guard (``hub.tools.http_request._resolve_public``: every address must be public)
  and the connection is pinned to the validated IP (SNI/Host stay the real name), so DNS rebinding cannot reach a
  private address.
* A 3xx is an error (redirects are never followed, so a response can never move us to another host).
* The body is capped while streaming, parsed as strict JSON (NaN/Infinity refused), hard timeout, at most
  ``ATTEMPTS`` tries on a transient failure (5xx, timeout) with a capped exponential backoff; 429 is not retried, the
  host is parked for ``Retry-After`` (capped).
* Audit rows and the privacy ledger carry the host only, never the query (it holds the place / coordinates).
Tests inject ``_transport`` (httpx.MockTransport), ``_resolve`` and ``_sleep`` so nothing opens a socket.
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from collections import defaultdict, deque
from typing import Awaitable, Callable
from urllib.parse import urlencode

import httpx

from hub.tools import http_request as hr

log = logging.getLogger("iris.connectors.weather")
# httpx logs every request URL at INFO; ours carries the place name / coordinates, so keep it above INFO.
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)

GEOCODE_HOST = "geocoding-api.open-meteo.com"
FORECAST_HOST = "api.open-meteo.com"
AQ_HOST = "air-quality-api.open-meteo.com"
HOSTS = frozenset({GEOCODE_HOST, FORECAST_HOST, AQ_HOST})

MAX_BYTES = 200_000
TIMEOUT_S = 10.0
ATTEMPTS = 3
BACKOFF_S = (0.5, 1.5)            # waits between attempts (capped by construction)
MAX_RETRY_AFTER_S = 120.0
PER_HOST_PER_MIN = 20

_transport: httpx.AsyncBaseTransport | None = None      # tests only
_resolve: Callable[[str, int], Awaitable[tuple[str | None, str | None]]] = hr._resolve_public
_sleep: Callable[[float], Awaitable[None]] = asyncio.sleep
_now: Callable[[], float] = time.monotonic
_recent: dict[str, deque] = defaultdict(deque)
_blocked_until: dict[str, float] = {}


class FetchError(Exception):
    """A fetch was refused or failed. ``str(e)`` is user-safe (no URL, no upstream body, no coordinates)."""


def _audit(host: str, ok: bool, error: str | None = None, size: int = 0) -> None:
    try:
        from hub.connectors import audit
        audit.record("weather", "fetch", cap="read", actor="fetch", ok=ok, error=error, args={"host": host},
                     result_size=size)
        from hub.privacy import egress as ledger
        ledger.record(host, size, "weather", ok=ok)
    except Exception as e:  # noqa: BLE001 - audit trouble never breaks a read
        log.warning("weather audit failed: %s", type(e).__name__)


AUDIT = _audit


def reset() -> None:
    _recent.clear()
    _blocked_until.clear()


def _budget(host: str) -> None:
    now = _now()
    if _blocked_until.get(host, 0.0) > now:
        raise FetchError("Open-Meteo asked us to slow down; try again later")
    q = _recent[host]
    while q and now - q[0] > 60:
        q.popleft()
    if len(q) >= PER_HOST_PER_MIN:
        raise FetchError("weather request budget reached; try again in a minute")
    q.append(now)


def _strict_json(raw: bytes) -> dict:
    def _bad(c):  # NaN / Infinity / -Infinity
        raise ValueError("non-finite number")
    try:
        data = json.loads(raw.decode("utf-8"), parse_constant=_bad)
    except (ValueError, UnicodeDecodeError, RecursionError):
        raise FetchError("the weather service sent an unreadable answer") from None
    if not isinstance(data, dict):
        raise FetchError("the weather service sent an unexpected answer")
    return data


async def _once(host: str, path: str, query: str) -> bytes:
    ip, err = await _resolve(host, 443)
    if err or not ip:
        raise FetchError("the weather host did not resolve to a public address; refused")
    pinned = f"[{ip}]" if ":" in ip else ip
    url = f"https://{pinned}{path}?{query}"
    headers = {"Host": host, "Accept": "application/json", "User-Agent": "IRIS-weather/1.0"}
    try:
        async with httpx.AsyncClient(timeout=TIMEOUT_S, follow_redirects=False, trust_env=False,
                                     transport=_transport) as client:
            async with client.stream("GET", url, headers=headers, extensions={"sni_hostname": host}) as r:
                if r.status_code == 429:
                    try:
                        wait = float(r.headers.get("retry-after", "60"))
                    except ValueError:
                        wait = 60.0
                    if not 0 <= wait < float("inf"):
                        wait = 60.0
                    _blocked_until[host] = _now() + max(1.0, min(wait, MAX_RETRY_AFTER_S))
                    raise FetchError("Open-Meteo is rate limiting us (HTTP 429); backing off")
                if 300 <= r.status_code < 400:
                    raise FetchError("the server tried to redirect; refused")
                if r.status_code >= 500:
                    raise _Transient(f"HTTP {r.status_code}")
                if r.status_code != 200:
                    raise FetchError(f"the weather service answered HTTP {r.status_code}")
                buf = bytearray()
                async for chunk in r.aiter_bytes():
                    buf.extend(chunk)
                    if len(buf) > MAX_BYTES:
                        raise FetchError("response too large; refused")
                return bytes(buf)
    except (httpx.TimeoutException, httpx.TransportError) as e:
        raise _Transient(type(e).__name__) from None


class _Transient(Exception):
    pass


async def get_json(host: str, path: str, params: dict) -> dict:
    """GET https://<host><path>?<params> and return the parsed JSON object. Raises FetchError only."""
    if host not in HOSTS or not path.startswith("/v1/"):
        raise FetchError("that host is not allowed")
    from hub.connectors import egress
    try:
        egress.check_url(f"https://{host}{path}")
    except egress.EgressBlocked as e:
        raise FetchError(str(e)) from None
    query = urlencode(params)
    last = "unavailable"
    for attempt in range(ATTEMPTS):
        try:
            _budget(host)
            raw = await asyncio.wait_for(_once(host, path, query), TIMEOUT_S + 5)
            data = _strict_json(raw)
            AUDIT(host, True, None, len(raw))
            return data
        except FetchError as e:
            AUDIT(host, False, str(e))
            raise
        except (_Transient, asyncio.TimeoutError) as e:
            last = str(e) or type(e).__name__
            if attempt + 1 < ATTEMPTS:
                await _sleep(BACKOFF_S[min(attempt, len(BACKOFF_S) - 1)])
    AUDIT(host, False, last)
    raise FetchError("the weather service is unavailable right now")
