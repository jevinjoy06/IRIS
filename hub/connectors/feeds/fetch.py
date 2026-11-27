"""Network access for feeds: ONLY through the SSRF-pinned client in ``hub.tools.http_request``.

That client resolves each hop once, refuses private/loopback/link-local addresses (including after a redirect),
connects to the validated IP, follows at most 3 redirects, and caps the response at 1 MB. Feed URLs are secrets
(Canvas/Google/Outlook "secret address" feeds): they are https-only, never logged, never echoed back in full.
"""
from __future__ import annotations

import asyncio
import logging
from urllib.parse import urlsplit, urlunsplit

from hub.tools import http_request as hr
from hub.tools.web_fetch import clean_echo

log = logging.getLogger("iris.connectors.feeds")

MAX_BYTES = 1_000_000
TOTAL_TIMEOUT_S = 40


def normalize_url(url: object) -> tuple[str | None, str | None]:
    """(https url, error). ``webcal://`` is accepted and means https."""
    if not isinstance(url, str) or not url.strip():
        return None, "url is required"
    u = url.strip()
    if u.lower().startswith("webcal://"):
        u = "https://" + u[9:]
    elif u.lower().startswith("webcals://"):
        u = "https://" + u[10:]
    try:
        m, u2, _h, _d, _c = hr.validate_request("GET", u, None, None)
    except hr.RequestError as e:
        return None, str(e)
    parts = urlsplit(u2)
    if parts.scheme != "https":
        return None, "feed URLs must be https:// (the URL is a secret and must not travel unencrypted)"
    return urlunsplit(parts), None


def mask_url(url: str) -> str:
    """Safe display form: scheme + host only. The path and query of a feed URL are the secret."""
    try:
        p = urlsplit(url)
        return f"{p.scheme}://{p.hostname}/…" if p.hostname else "(invalid url)"
    except ValueError:
        return "(invalid url)"


async def fetch(url: str, *, etag: str | None = None, last_modified: str | None = None, method: str = "GET",
                headers: dict | None = None, body: bytes | None = None, ctype: str | None = None) -> dict:
    """{ok, status, body, etag, last_modified, not_modified, error}. Never raises; errors never contain the URL."""
    hdrs = dict(headers or {})
    if etag:
        hdrs["If-None-Match"] = etag
    if last_modified:
        hdrs["If-Modified-Since"] = last_modified
    hdrs.setdefault("Accept", "text/calendar, application/rss+xml, application/atom+xml, text/xml, */*;q=0.5")
    try:
        res = await asyncio.wait_for(hr._do(method, url, hdrs, body, ctype, MAX_BYTES), TOTAL_TIMEOUT_S)
    except asyncio.TimeoutError:
        return {"ok": False, "error": f"the feed server did not answer within {TOTAL_TIMEOUT_S}s"}
    except Exception as e:  # noqa: BLE001 - network layer: report type only
        return {"ok": False, "error": f"fetch failed: {type(e).__name__}"}
    status = res.get("status")
    h = res.get("headers") or {}
    if status == 304:
        return {"ok": True, "status": 304, "not_modified": True, "body": "", "etag": etag, "last_modified": last_modified}
    if not res.get("ok"):
        err = res.get("error") or "request failed"
        if status in (401, 403):
            err = "the feed server refused access (the secret URL may have been reset or revoked)"
        elif status == 404:
            err = "the feed was not found (the URL may have changed)"
        return {"ok": False, "status": status, "error": clean_echo(err, 200)}
    if res.get("truncated"):
        return {"ok": False, "status": status, "error": "feed is larger than 1 MB; refused"}
    return {"ok": True, "status": status, "not_modified": False, "body": res.get("body", ""),
            "etag": h.get("etag"), "last_modified": h.get("last-modified")}
