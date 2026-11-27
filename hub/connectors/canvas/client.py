"""The ONLY network path of the Canvas connector: GET-only, one host, bounded.

* The base URL is validated (https, no userinfo, default port, a real DNS name, no IP literal / localhost /
  internal suffix) and the host is resolved to PUBLIC addresses only (the http_request SSRF guard); the request is
  pinned to the validated address. Redirects are never followed.
* The token travels only in the Authorization header to that host. Every pagination ``Link`` must stay on the same
  origin under ``/api/v1/``; a link anywhere else, or a loop, is refused. Pages, items, bytes and time are capped.
* ``X-Rate-Limit-Remaining`` is honoured (low headroom stops paging); 429 and a 403 rate-limit become RateLimited.
* Errors are fixed, user-safe strings: no URL, no token, no upstream body.
Tests inject ``_transport`` (httpx.MockTransport) so nothing here opens a socket under test.
"""
from __future__ import annotations

import asyncio
import ipaddress
import json
import logging
import re
from urllib.parse import urlencode, urlsplit

import httpx

from hub.connectors.base import ConnectorError, NeedsReconnect, RateLimited, Unavailable

log = logging.getLogger("iris.connectors.canvas")

MAX_BYTES = 2_000_000
TIMEOUT_S = 15.0
TOTAL_TIMEOUT_S = 45.0
MAX_PAGES = 5
MAX_ITEMS = 200
MIN_HEADROOM = 20.0          # stop paging when X-Rate-Limit-Remaining falls below this
API_PREFIX = "/api/v1/"
_BAD_SUFFIXES = (".local", ".localhost", ".internal", ".lan", ".home", ".corp", ".intranet")
_HOST_OK = re.compile(r"[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?(\.[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?)+")
_TOKEN_OK = re.compile(r"^[\x21-\x7e]{8,512}$")            # printable ASCII, no spaces/control chars
_LINK = re.compile(r'<([^>]*)>\s*;\s*rel="?([a-z]+)"?')

_transport: httpx.AsyncBaseTransport | None = None      # tests only


class CanvasConfigError(ConnectorError):
    """Base URL or token is missing or invalid (message is user-safe and never contains the token)."""
    def __init__(self, message: str):
        super().__init__(message, code="not_configured")


def validate_base_url(url: object) -> str:
    """Normalised ``https://host`` origin, or CanvasConfigError."""
    if not isinstance(url, str) or not url.strip():
        raise CanvasConfigError("Canvas address is not set")
    u = url.strip()
    if len(u) > 200 or any(ord(c) < 33 or ord(c) == 127 for c in u):
        raise CanvasConfigError("Canvas address is invalid")
    try:
        p = urlsplit(u)
        port = p.port
    except ValueError:
        raise CanvasConfigError("Canvas address is invalid") from None
    if p.scheme != "https":
        raise CanvasConfigError("Canvas address must start with https://")
    if p.username is not None or p.password is not None or "@" in p.netloc:
        raise CanvasConfigError("Canvas address must not contain a login")
    if port not in (None, 443):
        raise CanvasConfigError("Canvas address must use the standard https port")
    if p.path not in ("", "/") or p.query or p.fragment or "?" in u or "#" in u:
        raise CanvasConfigError("Canvas address must be just the site, e.g. https://school.instructure.com")
    host = (p.hostname or "").lower().rstrip(".")
    if not host or not host.isascii():
        raise CanvasConfigError("Canvas address must be a plain ASCII host name")
    try:
        ipaddress.ip_address(host.strip("[]"))
    except ValueError:
        pass
    else:
        raise CanvasConfigError("Canvas address must be a host name, not an IP address")
    if host == "localhost" or host.endswith(_BAD_SUFFIXES) or not _HOST_OK.fullmatch(host):
        raise CanvasConfigError("Canvas address must be a public host name")
    return f"https://{host}"


def validate_token(token: object) -> str:
    if not isinstance(token, str) or not _TOKEN_OK.match(token.strip()):
        raise CanvasConfigError("Canvas access token is missing or malformed")
    return token.strip()


def load_credentials() -> tuple[str, str]:
    """(origin, token) from the canvas connector's settings; the token comes from the SecretStore only."""
    from hub.connectors import configstore
    from hub.connectors.canvas.manifest import MANIFEST
    try:
        base = configstore.get_value(MANIFEST, "base_url")
        token = configstore.get_secret(MANIFEST, "token")
    except Exception as e:  # noqa: BLE001 - store trouble: never echo it
        log.warning("canvas credentials unavailable: %s", type(e).__name__)
        raise CanvasConfigError("Canvas is not configured") from None
    return validate_base_url(base), validate_token(token)


def _next_link(header: str | None) -> str | None:
    for target, rel in _LINK.findall(header or ""):
        if rel == "next":
            return target
    return None


def _num(v: object) -> float | None:
    try:
        return float(v)       # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None


def _clean_path(path: str) -> bool:
    """SA-W6-D L3: no dot segments (raw or percent-encoded), empty segments or backslashes: httpx normalises '..' before sending."""
    low = path.lower()
    if "\\" in path or "//" in path or "%2e" in low or "%2f" in low or "%5c" in low:
        return False
    return not any(seg in ("..", ".") for seg in path.split("/"))


class CanvasClient:
    def __init__(self, base_url: str, token: str):
        self.origin = validate_base_url(base_url)
        self._token = validate_token(token)
        self.host = urlsplit(self.origin).hostname or ""
        self.requests = 0
        self.low_headroom = False

    # -- helpers ---------------------------------------------------------------
    def _same_origin(self, url: str) -> bool:
        try:
            p = urlsplit(url)
            port = p.port
        except ValueError:
            return False
        return (p.scheme == "https" and (p.hostname or "").lower() == self.host and port in (None, 443)
                and p.username is None and p.password is None and p.path.startswith(API_PREFIX)
                and _clean_path(p.path))


    def url(self, path: str, params: list[tuple[str, str]] | None = None) -> str:
        if not path.startswith(API_PREFIX) or ".." in path or "?" in path or "#" in path:
            raise ConnectorError("internal error: bad Canvas path")
        q = urlencode(params or [])
        return f"{self.origin}{path}" + (f"?{q}" if q else "")

    async def _pin(self, url: str) -> tuple[str, dict]:
        """(url to send to, httpx extensions). Resolves the host to a PUBLIC address and pins the connection."""
        if _transport is not None:
            return url, {}
        from hub.tools import http_request as hr
        from hub.tools.web_fetch import _allow_private
        if _allow_private():
            return url, {}
        ip, err = await hr._resolve_public(self.host, 443)
        if err or not ip:
            raise ConnectorError("the Canvas address resolves to a private or unreachable host; refused")
        return hr._pinned(url, ip), {"sni_hostname": self.host}

    async def _fetch(self, client: httpx.AsyncClient, url: str) -> tuple[object, httpx.Headers]:
        if not self._same_origin(url):
            raise ConnectorError("refused a request outside the configured Canvas host")
        from hub.connectors import egress
        try:
            egress.check_url(url)           # transport-level staging / egress lock (defence in depth, SA-W3 L3)
        except egress.EgressBlocked as e:
            raise ConnectorError(str(e)) from None
        send_to, ext = await self._pin(url)
        headers = {"Authorization": f"Bearer {self._token}", "Accept": "application/json",
                   "User-Agent": "IRIS-canvas-readonly", "Host": self.host}
        self.requests += 1
        try:
            async with client.stream("GET", send_to, headers=headers, extensions=ext) as r:
                status, rh = r.status_code, r.headers
                body = bytearray()
                async for chunk in r.aiter_bytes():
                    body.extend(chunk)
                    if len(body) > MAX_BYTES:
                        raise ConnectorError("Canvas sent a response larger than the allowed size; refused")
        except ConnectorError:
            raise
        except (httpx.HTTPError, httpx.InvalidURL, ValueError, UnicodeError) as e:
            raise Unavailable(f"could not reach Canvas ({type(e).__name__})") from None
        self._check_status(status, rh, bytes(body[:400]))
        try:
            text = bytes(body).decode("utf-8", errors="replace")
            if text.startswith("while(1);"):
                text = text[9:]
            return json.loads(text), rh
        except ValueError:
            raise ConnectorError("Canvas sent an unreadable response") from None

    @staticmethod
    def _retry_after(rh: httpx.Headers) -> float:
        v = _num(rh.get("retry-after"))
        return 30.0 if v is None else max(1.0, min(v, 600.0))

    def _check_status(self, status: int, rh: httpx.Headers, head: bytes) -> None:
        if 200 <= status < 300:
            return
        if status == 401:
            raise NeedsReconnect("Canvas rejected the access token (expired or revoked)")
        if status == 429:
            raise RateLimited("Canvas is rate limiting requests", self._retry_after(rh))
        if status == 403:
            if b"rate limit" in head.lower() or _num(rh.get("x-rate-limit-remaining")) == 0.0:
                raise RateLimited("Canvas is rate limiting requests", self._retry_after(rh))
            raise ConnectorError("Canvas denied access to this item (permission)", code="forbidden")
        if status == 404:
            raise ConnectorError("Canvas could not find that course or item", code="not_found")
        if 300 <= status < 400:
            raise ConnectorError("Canvas redirected the request; redirects are never followed")
        if status >= 500:
            raise Unavailable(f"Canvas had a server problem (HTTP {status})")
        raise ConnectorError(f"Canvas refused the request (HTTP {status})")

    def _note_headroom(self, rh: httpx.Headers) -> None:
        rem = _num(rh.get("x-rate-limit-remaining"))
        if rem is not None and rem < MIN_HEADROOM:
            self.low_headroom = True

    # -- public ----------------------------------------------------------------
    async def get(self, path: str, params: list[tuple[str, str]] | None = None) -> dict:
        """One JSON object."""
        async def go():
            async with httpx.AsyncClient(timeout=TIMEOUT_S, follow_redirects=False, trust_env=False,
                                         transport=_transport) as c:
                data, rh = await self._fetch(c, self.url(path, params))
                self._note_headroom(rh)
                return data
        data = await self._bounded(go())
        if not isinstance(data, dict):
            raise ConnectorError("Canvas sent an unexpected response shape")
        return data

    async def get_list(self, path: str, params: list[tuple[str, str]] | None = None, *,
                       max_pages: int = MAX_PAGES, max_items: int = MAX_ITEMS) -> tuple[list[dict], bool]:
        """(items, truncated). Follows Link rel=next within the caps; refuses a link off the host or a loop."""
        async def go():
            items: list[dict] = []
            seen: set[str] = set()
            url: str | None = self.url(path, list(params or []) + [("per_page", "50")])
            pages = 0
            truncated = False
            async with httpx.AsyncClient(timeout=TIMEOUT_S, follow_redirects=False, trust_env=False,
                                         transport=_transport) as c:
                while url:
                    if url in seen:
                        raise ConnectorError("Canvas pagination looped; stopped")
                    seen.add(url)
                    data, rh = await self._fetch(c, url)
                    if not isinstance(data, list):
                        raise ConnectorError("Canvas sent an unexpected response shape")
                    items.extend(x for x in data if isinstance(x, dict))
                    pages += 1
                    self._note_headroom(rh)
                    nxt = _next_link(rh.get("link"))
                    if nxt and not self._same_origin(nxt):
                        raise ConnectorError("Canvas pagination pointed to a different host; refused")
                    if len(items) >= max_items:
                        truncated = bool(nxt) or len(items) > max_items
                        items = items[:max_items]
                        break
                    if not nxt:
                        break
                    if pages >= max_pages or self.low_headroom:
                        truncated = True
                        break
                    url = nxt
            return items, truncated
        return await self._bounded(go())

    @staticmethod
    async def _bounded(coro):
        try:
            return await asyncio.wait_for(coro, TOTAL_TIMEOUT_S)
        except asyncio.TimeoutError:
            raise Unavailable("Canvas did not answer in time") from None


# -- file download (W6-15) -----------------------------------------------------------------------------------------
MAX_DOWNLOAD = 25 * 1024 * 1024
# Instructure's own file hosts. Canvas answers /files/<id>/download with ONE redirect to a pre-signed URL on one of these.
# The token is never sent there; anything else is refused.
FILE_HOST_SUFFIXES = (".instructure.com", ".inscloudgate.net")
_DL_PATH = re.compile(r"^/(?:api/v1/)?files/(\d{1,15})/download$")


def _dl_target_ok(host: str) -> bool:
    return host.endswith(FILE_HOST_SUFFIXES) and _HOST_OK.fullmatch(host) is not None


async def _download(self: "CanvasClient", file_id: int, url_path: str, query: str, dest, *,
                    allowed_types: frozenset[str], max_bytes: int = MAX_DOWNLOAD) -> tuple[int, str]:
    """Stream one file into ``dest`` (an open binary file object). Returns (bytes, content-type). The first request goes to
    the configured host with the token; a redirect is followed once, only to an Instructure file host over https, without
    the token. Cap, content type and byte count are enforced while streaming."""
    m = _DL_PATH.fullmatch(url_path)
    if not m or int(m.group(1)) != file_id:
        raise ConnectorError("refused a download address that does not match the listed file")
    if any(ord(ch) < 33 for ch in query) or len(query) > 600:
        raise ConnectorError("refused a malformed download address")
    first = f"{self.origin}{url_path}" + (f"?{query}" if query else "")
    from hub.connectors import egress

    async def go():
        async with httpx.AsyncClient(timeout=TIMEOUT_S, follow_redirects=False, trust_env=False,
                                     transport=_transport) as c:
            url, token_ok = first, True
            for hop in range(2):
                try:
                    egress.check_url(url)
                except egress.EgressBlocked as e:
                    raise ConnectorError(str(e)) from None
                try:
                    p = urlsplit(url)
                    host, port = (p.hostname or "").lower(), p.port      # a malformed port raises ValueError (SA-W6-D L2)
                except ValueError:
                    raise ConnectorError("Canvas sent an unusable redirect; refused") from None
                if token_ok and not self._same_host_https(url):
                    raise ConnectorError("refused a download outside the configured Canvas host")
                if not token_ok and not (p.scheme == "https" and port in (None, 443) and p.username is None
                                         and _dl_target_ok(host)):
                    raise ConnectorError("Canvas redirected the download to an untrusted host; refused")
                send_to, ext = url, {}
                if _transport is None:
                    from hub.tools import http_request as hr
                    from hub.tools.web_fetch import _allow_private
                    if not _allow_private():
                        ip, err = await hr._resolve_public(host, 443)
                        if err or not ip:
                            raise ConnectorError("the download host resolves to a private or unreachable address; refused")
                        send_to, ext = hr._pinned(url, ip), {"sni_hostname": host}
                headers = {"Accept": "*/*", "User-Agent": "IRIS-canvas-readonly", "Host": host,
                           "Accept-Encoding": "identity"}
                if token_ok:
                    headers["Authorization"] = f"Bearer {self._token}"
                self.requests += 1
                try:
                    async with c.stream("GET", send_to, headers=headers, extensions=ext) as r:
                        if 300 <= r.status_code < 400 and hop == 0 and token_ok:
                            loc = r.headers.get("location") or ""
                            if len(loc) > 2000 or any(ord(ch) < 33 for ch in loc):
                                raise ConnectorError("Canvas sent an unusable redirect; refused")
                            url, token_ok = loc, False
                            continue
                        if r.status_code >= 300:
                            self._check_status(r.status_code, r.headers, b"")
                            raise ConnectorError("Canvas redirected the download again; refused")
                        ctype = (r.headers.get("content-type") or "").split(";")[0].strip().lower()
                        if ctype not in allowed_types:
                            raise ConnectorError("the file has a type IRIS will not download")
                        declared = _num(r.headers.get("content-length"))
                        if declared is not None and declared > max_bytes:
                            raise ConnectorError("the file is larger than the 25 MB limit; not downloaded")
                        total = 0
                        async for chunk in r.aiter_bytes():
                            total += len(chunk)
                            if total > max_bytes:
                                raise ConnectorError("the file is larger than the 25 MB limit; not downloaded")
                            dest.write(chunk)
                        return total, ctype
                except ConnectorError:
                    raise
                except (httpx.HTTPError, httpx.InvalidURL, ValueError, UnicodeError) as e:
                    raise Unavailable(f"could not reach Canvas ({type(e).__name__})") from None
            raise ConnectorError("Canvas redirected the download too many times; refused")

    try:
        return await asyncio.wait_for(go(), TOTAL_TIMEOUT_S * 2)
    except asyncio.TimeoutError:
        raise Unavailable("Canvas did not answer in time") from None


def _same_host_https(self: "CanvasClient", url: str) -> bool:
    try:
        p = urlsplit(url)
        port = p.port
    except ValueError:
        return False
    return (p.scheme == "https" and (p.hostname or "").lower() == self.host and port in (None, 443)
            and p.username is None and p.password is None)


CanvasClient.download = _download            # type: ignore[attr-defined]
CanvasClient._same_host_https = _same_host_https   # type: ignore[attr-defined]


def query_pairs(**kw) -> list[tuple[str, str]]:
    """key -> value or list of values (keys like ``include[]`` pass through)."""
    out: list[tuple[str, str]] = []
    for k, v in kw.items():
        for x in (v if isinstance(v, (list, tuple)) else [v]):
            out.append((k, str(x)))
    return out
