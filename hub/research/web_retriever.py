"""Live retriever for deep research: the existing ``web_search`` (Tavily) and ``web_fetch`` tools, nothing new.

It is only ever called by ``ResearchEngine`` AFTER the subject policy gate allowed the request and the engine's own
local-only check passed. It adds defence in depth on top of that:

* local-only mode returns nothing (and the tool-level egress check is consulted too);
* social / people-search hosts are never fetched (``sources.classify_url(...).blocked``), the engine drops them again;
* page text goes through ``web_fetch`` (SSRF guard, pinned IP, byte cap) and ``text_safety.strip``;
* every string that leaves here is third-party text: ``research_tools`` wraps the final result with
  ``mark_untrusted(source="web")`` so the taint gate applies to anything the model sees.
No cookies, no auth, no logged-in fetching. Tests inject fake ``search_fn`` / ``fetch_fn`` (fixtures only).
"""
from __future__ import annotations

import asyncio
import logging
from typing import Awaitable, Callable, Sequence

from hub import text_safety
from hub.research import sources as src
from hub.research.retrieval import NOT_READ_STATUSES, RawResult

log = logging.getLogger("iris.research.web")

# Tavily takes one free-text query; non-web classes bias it. Classes with no honest mapping are skipped.
_CLASS_SUFFIX = {"web": "", "news": " news", "academic": " research paper"}
SNIPPET_CHARS = 400
TEXT_CHARS = 4000

SearchFn = Callable[[str, int], dict]
FetchFn = Callable[..., Awaitable[dict]]   # (url, max_chars, *, hop_allowed=None)


def _default_search(query: str, n: int) -> dict:
    from hub.tools import web_search
    return web_search.search(query, n)


async def _default_fetch(url: str, max_chars: int, *, hop_allowed=None) -> dict:
    from hub.tools import web_fetch
    return await web_fetch.fetch(url, max_chars, hop_allowed=hop_allowed)


def _public_host(url: str) -> bool:
    """False for social / people-search hosts and anything unparseable. Applied to every redirect hop."""
    try:
        info = src.classify_url(url)
    except Exception:  # noqa: BLE001 - cannot classify: do not fetch
        return False
    return not info.blocked


def _default_local_only() -> bool:
    from hub.connectors import egress
    return egress.local_only() or egress.blocked_tool_message("web_search") is not None


def _clean(value: object, limit: int) -> str:
    return " ".join(text_safety.strip(str(value or "")).split())[:limit]


class WebRetriever:
    def __init__(self, *, search_fn: SearchFn | None = None, fetch_fn: FetchFn | None = None,
                 local_only: Callable[[], bool] | None = None, max_fetch: int = 3) -> None:
        self._search = search_fn or _default_search
        self._fetch = fetch_fn or _default_fetch
        self._local_only = local_only or _default_local_only
        self.max_fetch = max_fetch

    def _blocked_now(self) -> bool:
        try:
            return bool(self._local_only())
        except Exception as e:  # noqa: BLE001 - cannot tell: fail closed
            log.warning("local-only check failed: %s", type(e).__name__)
            return True

    async def search(self, query: str, *, source_class: str, limit: int) -> Sequence[RawResult]:
        if self._blocked_now():
            return []
        suffix = _CLASS_SUFFIX.get(source_class)
        if suffix is None:
            return []
        res = await asyncio.to_thread(self._search, (query + suffix)[:300], max(1, min(int(limit), 10)))
        if not isinstance(res, dict) or not res.get("ok"):
            raise RuntimeError("search failed")          # the engine notes "some sources could not be reached"
        out: list[RawResult] = []
        for i, r in enumerate(res.get("results") or []):
            if not isinstance(r, dict) or not r.get("url"):
                continue
            url = str(r["url"])
            snippet = _clean(r.get("snippet"), SNIPPET_CHARS)
            text, status = "", 200
            if i < self.max_fetch and _public_host(url) and not self._blocked_now():
                text, status = await self._read(url)
            out.append(RawResult(url=url, title=_clean(r.get("title"), 200), snippet=snippet, text=text, status=status))
        return out

    async def _read(self, url: str) -> tuple[str, int]:
        try:
            page = await self._fetch(url, TEXT_CHARS, hop_allowed=_public_host)
        except Exception as e:  # noqa: BLE001 - a failed page read must not sink the search
            log.info("page read failed: %s", type(e).__name__)
            return "", 200
        if not isinstance(page, dict):
            return "", 200
        final = page.get("url")
        if isinstance(final, str) and final and not _public_host(final):
            return "", 451                       # ended on a blocked host (a fetcher that ignored hop_allowed): not read
        status = page.get("status")
        status = int(status) if isinstance(status, int) and not isinstance(status, bool) else 200
        if status in NOT_READ_STATUSES:
            return "", status
        return _clean(page.get("text"), TEXT_CHARS) if page.get("ok") else "", 200
