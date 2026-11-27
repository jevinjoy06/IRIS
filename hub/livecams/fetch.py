"""Guarded fetching for live ingest (design sections 2.3 and 2.5). The ONLY place the hub contacts a camera host.

Every request goes through ``open_guarded``: https only, host must be on the feed's allow-list, the name is resolved
ONCE and must be global (``web_fetch.resolve_public``), the connection is pinned to that address (SNI = name),
redirects are followed by hand (max 3) with each hop re-checked, https -> http is refused, no cookies, no auth headers,
no Referer. Hard size and time caps. Plain http, IP literals and private resolution are only possible when
``IRIS_FETCH_ALLOW_PRIVATE`` is set, which only tests do (static policy checks are then relaxed too).

Politeness: per-host token bucket (6/min) + one concurrent request per host; ``Retry-After`` backoff and a circuit
breaker per feed (``FeedHealth``).
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from dataclasses import dataclass, field
from typing import AsyncIterator, Callable
from urllib.parse import urljoin, urlsplit

import httpx

from hub.livecams import hls, ingest_policy
from hub.tools import web_fetch

log = logging.getLogger("iris.livecams.fetch")

MAX_JPEG_BYTES = 4 * 1024 * 1024
MAX_MJPEG_FRAME_BYTES = 2 * 1024 * 1024
MAX_SEGMENT_BYTES = 8 * 1024 * 1024
MAX_REDIRECTS = 3
REQUEST_TIMEOUT_S = 15.0
SAMPLE_TIMEOUT_S = 30.0
HOST_BUCKET_PER_MIN = 6
BACKOFF_CAP_S = 30 * 60
BREAKER_FAILURES = 3
BREAKER_OPEN_S = 15 * 60
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) IRIS/1.0"

NOW: Callable[[], float] = time.monotonic          # tests inject a fake clock


class FetchError(Exception):
    """A fetch was refused or failed. ``code`` is a short machine reason; ``retry_after`` seconds when the host asked."""

    def __init__(self, code: str, message: str, retry_after: float | None = None):
        super().__init__(message)
        self.code = code
        self.retry_after = retry_after


def _relaxed() -> bool:
    return web_fetch._allow_private()


def _clean(v: object, n: int = 200) -> str:
    return web_fetch.clean_echo(v, n)


# --------------------------------------------------------------------------- politeness
class HostLimiter:
    """Token bucket per host (6 requests/min) and one in-flight request per host."""

    def __init__(self, per_min: int = HOST_BUCKET_PER_MIN):
        self.per_min = per_min
        self._stamps: dict[str, list[float]] = {}
        self._sems: dict[str, asyncio.Semaphore] = {}

    def check(self, host: str) -> None:
        now = NOW()
        stamps = [t for t in self._stamps.get(host, []) if now - t < 60.0]
        if len(stamps) >= self.per_min:
            wait = 60.0 - (now - stamps[0])
            raise FetchError("rate_limited", f"too many requests to {_clean(host, 80)}; try again in {wait:.0f}s", wait)
        stamps.append(now)
        self._stamps[host] = stamps

    def sem(self, host: str) -> asyncio.Semaphore:
        return self._sems.setdefault(host, asyncio.Semaphore(1))


LIMITER = HostLimiter()


@dataclass
class FeedHealth:
    """Backoff and circuit breaker for one feed."""
    failures: int = 0
    open_until: float = 0.0
    cooling_until: float = 0.0
    last_error: str = ""
    _backoff: float = field(default=0.0, repr=False)

    def before(self) -> None:
        now = NOW()
        if now < self.cooling_until:
            raise FetchError("cooling", "the provider asked IRIS to slow down; this feed is cooling off",
                             self.cooling_until - now)
        if now < self.open_until:
            raise FetchError("circuit_open", "this feed failed repeatedly; paused for a while", self.open_until - now)

    def ok(self) -> None:
        self.failures, self._backoff, self.last_error = 0, 0.0, ""

    def fail(self, err: FetchError) -> None:
        self.last_error = err.code
        if err.code in ("rate_limited", "refused", "policy", "disabled"):
            return                                   # our own limits and refusals are not provider failures
        now = NOW()
        if err.retry_after is not None or err.code == "http_429":
            self._backoff = min(BACKOFF_CAP_S, max(err.retry_after or 0, (self._backoff or 30) * 2))
            self.cooling_until = now + self._backoff
            return
        self.failures += 1
        if self.failures >= BREAKER_FAILURES:
            self.open_until = now + BREAKER_OPEN_S
            self.failures = 0


# --------------------------------------------------------------------------- guarded requests
def _static_refusal(url: str, hosts: frozenset[str]) -> str | None:
    p = urlsplit(url)
    if p.scheme not in ("http", "https") or not p.hostname:
        return "non-http(s) URL"
    if p.username or p.password:
        return "URL carries credentials"
    host = p.hostname.lower()
    if host not in hosts:
        return f"host {_clean(host, 80)} is not on this feed's allow-list"
    if not _relaxed():
        if p.scheme != "https":
            return "plain http is refused"
        why = ingest_policy.private_reason(url)
        if why:
            return why
    return None


@contextlib.asynccontextmanager
async def open_guarded(url: str, allowed_hosts: frozenset[str], *, headers: dict[str, str] | None = None,
                       limiter: HostLimiter | None = None) -> AsyncIterator[httpx.Response]:
    """Yield the final streaming response for ``url`` after guarded redirects. The caller must bound its reads."""
    lim = limiter or LIMITER
    hosts = frozenset(h.lower() for h in allowed_hosts)
    cur = url
    scheme0 = urlsplit(url).scheme
    async with httpx.AsyncClient(timeout=REQUEST_TIMEOUT_S, follow_redirects=False, trust_env=False) as client:
        for _hop in range(MAX_REDIRECTS + 1):
            why = _static_refusal(cur, hosts)
            if why:
                raise FetchError("refused", f"refused: {why}")
            if scheme0 == "https" and urlsplit(cur).scheme != "https":
                raise FetchError("refused", "refused: redirect from https to http")
            try:
                from hub.connectors import egress as egress_lock
                egress_lock.check_url(cur)               # staging / IRIS_EGRESS_ALLOW lock applies to every hop
            except egress_lock.EgressBlocked as e:
                raise FetchError("refused", _clean(e, 200)) from e
            err, ip = await web_fetch.resolve_public(cur)
            if err:
                raise FetchError("refused", _clean(err, 200))
            send_to, extra_headers, ext = web_fetch.pinned_request(cur, ip)
            host = (urlsplit(cur).hostname or "").lower()
            lim.check(host)
            hdrs = {"User-Agent": UA, "Accept": "*/*", "Accept-Encoding": "identity", **extra_headers}
            if _hop == 0 and headers:
                hdrs.update({k: v for k, v in headers.items() if k.lower() in ("if-none-match", "if-modified-since")})
            sem = lim.sem(host)
            async with sem:
                try:
                    async with client.stream("GET", send_to, headers=hdrs, extensions=ext) as resp:
                        if resp.is_redirect and resp.headers.get("location"):
                            cur = urljoin(cur, resp.headers["location"])
                            continue
                        _raise_for_status(resp)
                        enc = resp.headers.get("content-encoding", "").strip().lower()
                        if enc not in ("", "identity"):      # we ask for identity; a compressed body would be inflated unbounded
                            raise FetchError("bad_content", "refused: compressed response")
                        yield resp
                        return
                except httpx.TimeoutException as e:
                    raise FetchError("timeout", f"timed out talking to {_clean(host, 80)}") from e
                except httpx.HTTPError as e:
                    raise FetchError("network", f"request failed ({type(e).__name__})") from e
        raise FetchError("refused", "refused: too many redirects")


def _retry_after(resp: httpx.Response) -> float | None:
    v = resp.headers.get("retry-after", "")
    v = v.strip()
    return float(v) if v.isascii() and v.isdigit() and len(v) < 10 else None     # unicode digits would crash float()


def _raise_for_status(resp: httpx.Response) -> None:
    if resp.status_code in (200, 304):
        return
    if resp.status_code in (429, 503):
        raise FetchError("http_429" if resp.status_code == 429 else "http_503", f"HTTP {resp.status_code}",
                         _retry_after(resp) or (60.0 if resp.status_code == 429 else None))
    raise FetchError(f"http_{resp.status_code}", f"HTTP {resp.status_code}")


async def _read_capped(resp: httpx.Response, cap: int) -> bytes:
    declared = resp.headers.get("content-length", "")
    if declared.isdigit() and int(declared) > cap:
        raise FetchError("too_large", f"response larger than {cap} bytes")
    buf = bytearray()
    async for chunk in resp.aiter_bytes():
        buf.extend(chunk)
        if len(buf) > cap:
            raise FetchError("too_large", f"response larger than {cap} bytes")
    return bytes(buf)


@dataclass
class Fetched:
    status: int
    body: bytes
    content_type: str
    etag: str | None
    last_modified: str | None

    @property
    def not_modified(self) -> bool:
        return self.status == 304


async def guarded_get(url: str, allowed_hosts: frozenset[str], max_bytes: int, *, headers: dict[str, str] | None = None,
                      limiter: HostLimiter | None = None) -> Fetched:
    """GET with every guard and a hard byte cap; a 304 returns an empty body with ``not_modified``."""
    async with open_guarded(url, allowed_hosts, headers=headers, limiter=limiter) as resp:
        body = b"" if resp.status_code == 304 else await _read_capped(resp, max_bytes)
        h = resp.headers
        return Fetched(resp.status_code, body, h.get("content-type", "").split(";")[0].strip().lower(),
                       h.get("etag"), h.get("last-modified"))


def _is_jpeg(b: bytes) -> bool:
    return b[:3] == b"\xff\xd8\xff"


async def fetch_jpeg(url: str, allowed_hosts: frozenset[str], *, etag: str | None = None,
                      last_modified: str | None = None, limiter: HostLimiter | None = None) -> Fetched:
    """One JPEG snapshot with a conditional GET. Anything that is not a JPEG is refused."""
    cond = {}
    if etag:
        cond["If-None-Match"] = etag
    if last_modified:
        cond["If-Modified-Since"] = last_modified
    res = await guarded_get(url, allowed_hosts, MAX_JPEG_BYTES, headers=cond, limiter=limiter)
    if res.not_modified:
        return res
    if not _is_jpeg(res.body):
        raise FetchError("bad_content", "the feed did not return a JPEG image")
    return res


async def fetch_mjpeg_frame(url: str, allowed_hosts: frozenset[str], *, limiter: HostLimiter | None = None) -> bytes:
    """Read a multipart/x-mixed-replace stream until the first complete JPEG (cap 2 MB), then CLOSE the connection."""
    async with open_guarded(url, allowed_hosts, limiter=limiter) as resp:
        buf = bytearray()
        async for chunk in resp.aiter_bytes():
            scanned = max(0, len(buf) - 8)       # EOI markers before this point already had a full tail and failed
            buf.extend(chunk)
            frame = _first_jpeg(buf, final=False, scan_from=scanned)
            if frame:
                return frame                 # leaving the block closes the connection: we never hold it open
            if len(buf) > MAX_MJPEG_FRAME_BYTES:
                raise FetchError("too_large", "no complete frame within the size cap")
        frame = _first_jpeg(buf, final=True)
        if frame:
            return frame
        raise FetchError("bad_content", "stream ended before a complete frame")


def _first_jpeg(buf: bytearray, *, final: bool, scan_from: int = 0) -> bytes | None:
    """The first complete JPEG in a multipart buffer: SOI ... an EOI that is followed by the part boundary."""
    soi, eoi = b"\xff\xd8\xff", b"\xff\xd9"
    start = buf.find(soi)
    if start < 0:
        return None
    end = buf.find(eoi, max(start + 2, scan_from))     # incremental: a hostile stream of EOIs must not cost O(n^2)
    last = None
    while end >= 0:
        last = end
        tail = bytes(buf[end + 2:end + 8])
        if tail.lstrip(b"\r\n").startswith(b"--"):
            return bytes(buf[start:end + 2])
        end = buf.find(eoi, end + 2)
    if final and last is not None:
        return bytes(buf[start:last + 2])
    return None


async def fetch_hls_segment(url: str, allowed_hosts: frozenset[str], *, limiter: HostLimiter | None = None
                            ) -> tuple[bytes, str, bytes | None]:
    """(segment bytes, container 'mpegts'|'mp4', init-segment bytes or None) for the newest complete segment."""
    hosts = frozenset(h.lower() for h in allowed_hosts)
    relaxed = _relaxed()
    pl = await guarded_get(url, hosts, hls.MAX_PLAYLIST_BYTES, limiter=limiter)
    try:
        parsed = hls.parse_playlist(pl.body.decode("utf-8", "replace"), url, hosts, relaxed=relaxed)
        if isinstance(parsed, hls.MasterPlaylist):
            variant = hls.pick_variant(parsed)
            pl2 = await guarded_get(variant.url, hosts, hls.MAX_PLAYLIST_BYTES, limiter=limiter)
            parsed = hls.parse_playlist(pl2.body.decode("utf-8", "replace"), variant.url, hosts, relaxed=relaxed)
            if isinstance(parsed, hls.MasterPlaylist):
                raise hls.PlaylistError("nested master playlist")
    except hls.PlaylistError as e:
        raise FetchError("refused", f"refused playlist: {_clean(e, 160)}") from e
    seg_url = parsed.segments[-1]
    seg = await guarded_get(seg_url, hosts, MAX_SEGMENT_BYTES, limiter=limiter)
    init = None
    container = "mpegts" if seg.body[:1] == b"\x47" else "mp4"
    if parsed.init_map:
        init = (await guarded_get(parsed.init_map, hosts, MAX_SEGMENT_BYTES, limiter=limiter)).body
        container = "mp4"
    if not seg.body:
        raise FetchError("bad_content", "empty segment")
    return seg.body, container, init


@dataclass
class Sample:
    kind: str                      # "jpeg" | "segment"
    data: bytes                    # JPEG bytes, or a media segment for the decoder
    container: str | None = None   # segment container
    init: bytes | None = None
    etag: str | None = None
    last_modified: str | None = None
    not_modified: bool = False


async def fetch_sample(spec: "ingest_policy.IngestSpec", *, etag: str | None = None, last_modified: str | None = None,
                       health: FeedHealth | None = None, limiter: HostLimiter | None = None) -> Sample:
    """One sample of a policy-approved feed, within SAMPLE_TIMEOUT_S, honouring the feed's backoff/circuit state.
    Records egress (host + bytes only) and updates ``health``. Raises FetchError."""
    if not ingest_policy.enabled():
        raise FetchError("disabled", ingest_policy.disabled_reason() or "live ingest is off")
    if health is not None:
        health.before()
    from hub.privacy import egress
    nbytes, ok = 0, False
    try:
        async def _go() -> Sample:
            if spec.method == "jpeg":
                r = await fetch_jpeg(spec.url, spec.hosts, etag=etag, last_modified=last_modified, limiter=limiter)
                return Sample("jpeg", r.body, etag=r.etag or etag, last_modified=r.last_modified or last_modified,
                              not_modified=r.not_modified)
            if spec.method == "mjpeg":
                return Sample("jpeg", await fetch_mjpeg_frame(spec.url, spec.hosts, limiter=limiter))
            seg, container, init = await fetch_hls_segment(spec.url, spec.hosts, limiter=limiter)
            return Sample("segment", seg, container=container, init=init)
        try:
            sample = await asyncio.wait_for(_go(), SAMPLE_TIMEOUT_S)
        except asyncio.TimeoutError as e:
            raise FetchError("timeout", f"sample exceeded {SAMPLE_TIMEOUT_S:.0f}s") from e
        nbytes, ok = len(sample.data), True
        if health is not None:
            health.ok()
        return sample
    except FetchError as e:
        if health is not None:
            health.fail(e)
        raise
    finally:
        egress.record(spec.url, nbytes, "live_ingest", ok=ok)
