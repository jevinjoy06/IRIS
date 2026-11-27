"""Thin Microsoft Graph client: bearer auth, 401 refresh-retry, 429/5xx backoff, pagination and
response-size caps, SSRF-safe @odata.nextLink handling, redacted errors.

Never logs or raises with request/response bodies (mail content, tokens): only status + Graph error code.
"""
from __future__ import annotations

import asyncio
import logging
from typing import Any, Awaitable, Callable
from urllib.parse import urlsplit

import httpx

from hub.connectors.microsoft import config
from hub.connectors.microsoft.auth import HTTP_TIMEOUT, MicrosoftAuth, MsAuthError

log = logging.getLogger("iris.connectors.microsoft")

MAX_RESPONSE_BYTES = 2 * 1024 * 1024
MAX_RETRY_AFTER_S = 30.0
MAX_RETRIES = 2
MAX_PAGES = 5
MAX_ITEMS = 200
MAX_CONCURRENCY = 4


class GraphError(Exception):
    """kind: auth | forbidden | not_found | conflict | rate_limited | server | bad_request | too_large | network.
    ``message`` is safe to show to the user and the model."""

    def __init__(self, kind: str, message: str, status: int | None = None, code: str | None = None,
                 retry_after: float | None = None):
        super().__init__(message)
        self.kind, self.message, self.status, self.code = kind, message, status, code
        self.retry_after = retry_after


def _graph_message(status: int, body: Any) -> tuple[str, str]:
    err = (body or {}).get("error") if isinstance(body, dict) else None
    code = str(err.get("code") or "") if isinstance(err, dict) else ""
    raw = str(err.get("message") or "") if isinstance(err, dict) else ""
    from hub import logs
    detail = str(logs.redact(raw))[:200]
    return code, detail


class GraphClient:
    def __init__(self, auth: MicrosoftAuth, *, transport: httpx.AsyncBaseTransport | None = None,
                 sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep) -> None:
        self.auth = auth
        self._transport = transport
        self._sleep = sleep
        self._sem = asyncio.Semaphore(MAX_CONCURRENCY)
        self.base = config.graph_base()

    # -- url safety
    def _url(self, path: str) -> str:
        if path.startswith(("http://", "https://")):
            want, got = urlsplit(self.base), urlsplit(path)
            if (got.scheme, got.netloc) != (want.scheme, want.netloc):
                raise GraphError("bad_request", "refused to follow a link outside Microsoft Graph")
            return path
        return f"{self.base}/{path.lstrip('/')}"

    async def request(self, method: str, path: str, *, params: dict | None = None, json: Any = None,
                      headers: dict | None = None, content: bytes | None = None,
                      raw: bool = False) -> Any:
        """Returns parsed JSON (dict), None for 204/empty, or bytes when ``raw``."""
        url = self._url(path)
        refreshed = False
        attempt = 0
        while True:
            try:
                token = await self.auth.access_token()
            except MsAuthError as e:
                raise GraphError("auth", e.message) from None
            hdrs = {"Authorization": f"Bearer {token}", "Accept": "application/json",
                    'Prefer': 'outlook.timezone="UTC", outlook.body-content-type="text"', **(headers or {})}
            from hub.connectors.egress import check_url
            check_url(url)
            try:
                async with self._sem:
                    async with httpx.AsyncClient(transport=self._transport, timeout=HTTP_TIMEOUT,
                                                 follow_redirects=False) as c:
                        async with c.stream(method, url, params=params, json=json, content=content,
                                            headers=hdrs) as r:
                            status, rheaders = r.status_code, r.headers
                            buf = bytearray()
                            async for chunk in r.aiter_bytes():
                                buf += chunk
                                if len(buf) > MAX_RESPONSE_BYTES:
                                    raise GraphError("too_large", "Microsoft returned more data than IRIS will "
                                                     "read; narrow the request (smaller range or $top).")
            except httpx.HTTPError as e:
                if attempt < MAX_RETRIES:
                    attempt += 1
                    await self._sleep(min(2 ** attempt, 8))
                    continue
                raise GraphError("network", f"Could not reach Microsoft Graph ({type(e).__name__}).") from None

            if status == 401 and not refreshed:
                refreshed = True
                self.auth.invalidate_access()
                continue
            if status == 401:
                self.auth.mark_needs_reconnect("Microsoft rejected the saved sign-in; reconnect Microsoft.")
                raise GraphError("auth", "Microsoft rejected the saved sign-in. Reconnect Microsoft.", 401)
            if status == 429 or status == 503 and rheaders.get("Retry-After"):
                wait = _retry_after(rheaders.get("Retry-After"))
                if attempt < MAX_RETRIES and wait <= MAX_RETRY_AFTER_S:
                    attempt += 1
                    await self._sleep(wait)
                    continue
                raise GraphError("rate_limited", f"Microsoft is rate limiting IRIS; try again in about "
                                 f"{int(wait)} seconds.", status, retry_after=wait)
            if status >= 500:
                if attempt < MAX_RETRIES:
                    attempt += 1
                    await self._sleep(min(2 ** attempt, 8))
                    continue
                raise GraphError("server", f"Microsoft Graph had a server error (HTTP {status}); try again later.",
                                 status)
            body_bytes = bytes(buf)
            if status >= 400:
                try:
                    import json as _json
                    parsed = _json.loads(body_bytes or b"{}")
                except ValueError:
                    parsed = {}
                raise _error_for(status, parsed)
            if raw:
                return body_bytes
            if status == 204 or not body_bytes:
                return None
            try:
                import json as _json
                return _json.loads(body_bytes)
            except ValueError:
                raise GraphError("server", "Microsoft Graph returned an unreadable response.", status) from None

    async def get(self, path: str, **kw: Any) -> Any:
        return await self.request("GET", path, **kw)

    async def post(self, path: str, body: Any = None, **kw: Any) -> Any:
        return await self.request("POST", path, json=body, **kw)

    async def patch(self, path: str, body: Any, **kw: Any) -> Any:
        return await self.request("PATCH", path, json=body, **kw)

    async def delete(self, path: str, **kw: Any) -> Any:
        return await self.request("DELETE", path, **kw)

    async def paged(self, path: str, *, params: dict | None = None, limit: int = 25,
                    max_pages: int = MAX_PAGES) -> tuple[list[dict], bool]:
        """Follow @odata.nextLink up to ``limit`` items / ``max_pages`` pages. Returns (items, truncated)."""
        limit = max(1, min(int(limit), MAX_ITEMS))
        params = dict(params or {})
        params.setdefault("$top", min(limit, 50))
        items: list[dict] = []
        url, p = path, params
        for _ in range(max_pages):
            page = await self.get(url, params=p) or {}
            items.extend(v for v in page.get("value", []) if isinstance(v, dict))
            nxt = page.get("@odata.nextLink")
            if len(items) >= limit:
                return items[:limit], bool(nxt) or len(items) > limit
            if not nxt:
                return items, False
            url, p = nxt, None
        return items, True


def _retry_after(value: str | None) -> float:
    try:
        return max(1.0, float(value))
    except (TypeError, ValueError):
        return 5.0


def _error_for(status: int, body: Any) -> GraphError:
    code, detail = _graph_message(status, body)
    suffix = f" ({code})" if code else ""
    if status == 403 or code in ("ErrorAccessDenied", "Authorization_RequestDenied", "AccessDenied"):
        return GraphError("forbidden", "Microsoft denied this action: the connected account/permission does not "
                          f"allow it{suffix}. {detail} If your organization restricts this app, ask IT for admin "
                          "consent, or reconnect with the needed capability enabled.".strip(), status, code)
    if status == 404 or code in ("ErrorItemNotFound", "itemNotFound"):
        return GraphError("not_found", f"Not found in Microsoft 365{suffix}. {detail}".strip(), status, code)
    if status in (409, 412):
        return GraphError("conflict", f"Microsoft reports a conflict{suffix}. {detail}".strip(), status, code)
    if status == 400 or status == 422:
        return GraphError("bad_request", f"Microsoft rejected the request{suffix}. {detail}".strip(), status, code)
    if status == 401:
        return GraphError("auth", "Microsoft rejected the sign-in. Reconnect Microsoft.", status, code)
    return GraphError("server", f"Microsoft Graph error HTTP {status}{suffix}. {detail}".strip(), status, code)
