"""Per-kind change detection (CPU only). Each check returns a ``CheckResult``; nothing here calls a model.

web/feed go through ``hub.tools.http_request._do`` (pinned DNS per hop, private/loopback/link-local refused also after
a redirect, 3 redirects max, 1 MB body cap, https-to-http redirect refused because a header is always set) plus an
https-only/port-443/no-IP-literal re-check of the stored target on every run. file/folder go through
``file_system._safe_path`` and the protected-path refusal.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import stat as stat_mod
from dataclasses import dataclass, field
from pathlib import Path

from hub.watch import normalize, select, store

log = logging.getLogger("iris.watch")

CHECK_TIMEOUT_S = 20
MAX_BODY_CHARS = 1_000_000
MAX_HASH_FILE = 64 * 1024 * 1024
MAX_DIFF_FILE = 256 * 1024
MAX_FOLDER_ENTRIES = 2000
MAX_FEED_KEYS = 500
_REPARSE = 0x400
_VALIDATOR_OK = re.compile(r"^[\x20-\x7e]{1,200}$")


@dataclass
class CheckResult:
    ok: bool
    error: str = ""
    not_modified: bool = False
    hash: str = ""
    text: str = ""                                   # web/file: normalised text (<=64 KB)
    keys: list = field(default_factory=list)         # feed: item keys, newest first
    titles: dict = field(default_factory=dict)       # feed: key -> short title
    entries: dict = field(default_factory=dict)      # folder: name -> [size, mtime_ns]
    nbytes: int = 0
    etag: str | None = None
    last_modified: str | None = None
    identity: str | None = None                      # file: "size:mtime_ns" (stat short-circuit)
    text_diffable: bool = True
    retry_after: float | None = None
    network: bool = False

    def snapshot_body(self, kind: str) -> str:
        if kind == "feed":
            return json.dumps({"keys": self.keys[:MAX_FEED_KEYS], "titles": self.titles}, ensure_ascii=False)
        if kind == "folder":
            return json.dumps(self.entries, ensure_ascii=False)
        return self.text


def _retry_after(headers: dict) -> float | None:
    try:
        return min(float(headers.get("retry-after", "")), 86400.0)
    except (TypeError, ValueError):
        return None


async def _fetch(url: str, etag: str | None, last_modified: str | None) -> dict:
    """One conditional GET. Raises nothing; returns the http_request result dict."""
    from hub.connectors import egress
    from hub.tools import http_request
    from hub.privacy import egress as ledger
    try:
        store.validate_url(url)          # the stored target is re-validated on every run (defence in depth)
        egress.check_url(url)
    except (store.WatchError, egress.EgressBlocked) as e:
        return {"ok": False, "error": str(e)[:200]}
    hdrs = {"Accept": "text/html,application/xhtml+xml,application/xml,text/xml,application/rss+xml,application/atom+xml,text/plain;q=0.8"}
    if etag and _VALIDATOR_OK.match(etag):
        hdrs["If-None-Match"] = etag
    if last_modified and _VALIDATOR_OK.match(last_modified):
        hdrs["If-Modified-Since"] = last_modified
    try:
        res = await asyncio.wait_for(http_request._do("GET", url, hdrs, None, None, MAX_BODY_CHARS), CHECK_TIMEOUT_S)
    except asyncio.TimeoutError:
        res = {"ok": False, "error": f"check timed out after {CHECK_TIMEOUT_S}s"}
    ledger.record(url, len(str(res.get("body") or "")), "watch", ok=bool(res.get("ok")))   # host + size only
    final = str(res.get("url") or "")
    if res.get("ok") and final and not final.lower().startswith("https://"):
        return {"ok": False, "error": "the page redirected to a non-https address"}
    return res


async def check_web(w: dict) -> CheckResult:
    res = await _fetch(w["target"], w.get("etag"), w.get("last_modified"))
    headers = res.get("headers") or {}
    status = res.get("status")
    if status == 304:
        return CheckResult(True, not_modified=True, network=True, etag=w.get("etag"), last_modified=w.get("last_modified"))
    if not res.get("ok"):
        return CheckResult(False, error=str(res.get("error") or f"HTTP {status}")[:200], retry_after=_retry_after(headers),
                           network=True)
    body = str(res.get("body") or "")
    nbytes = len(body.encode("utf-8", "ignore"))
    if w["kind"] == "feed":
        from hub.connectors.feeds import rss
        try:
            _title, items = rss.parse_feed(body)
        except rss.FeedError as e:
            return CheckResult(False, error=f"not a usable feed: {e}"[:200], nbytes=nbytes, network=True)
        keys, titles = [], {}
        for it in items[:MAX_FEED_KEYS]:
            k = (it.link or "").strip() or hashlib.sha256(f"{it.title}{it.published}".encode()).hexdigest()[:24]
            if k not in titles:
                keys.append(k)
                titles[k] = normalize.normalize(it.title)[:100]
        return CheckResult(True, hash=normalize.sha("\n".join(sorted(keys))), keys=keys, titles=titles, nbytes=nbytes,
                           etag=headers.get("etag"), last_modified=headers.get("last-modified"), network=True)
    from hub.tools.web_fetch import html_to_text
    try:
        if w.get("selector"):
            text = await asyncio.to_thread(select.select_html, body, w["selector"])
            if not text:
                return CheckResult(False, error="the selector matched nothing on the page", nbytes=nbytes, network=True)
        else:
            text = html_to_text(body)[1]
            if w.get("anchor"):
                text = select.extract_anchor(text, w["anchor"])
                if not text:
                    return CheckResult(False, error="the anchor phrase was not found on the page", nbytes=nbytes,
                                       network=True)
    except select.SelectorError as e:
        return CheckResult(False, error=str(e), network=True)
    norm = normalize.normalize(text)
    return CheckResult(True, hash=normalize.sha(norm), text=norm, nbytes=nbytes, etag=headers.get("etag"),
                       last_modified=headers.get("last-modified"), network=True)


def _safe(raw: str, kind: str) -> Path:
    path, _ = store.validate_path(kind, raw)
    return Path(path)


def _sha_file(p: Path) -> str:
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def check_file(w: dict) -> CheckResult:
    try:
        p = _safe(w["target"], "file")
        st = p.stat()
    except (store.WatchError, OSError) as e:
        return CheckResult(False, error=("the file is gone or unreadable" if isinstance(e, OSError) else str(e))[:200])
    ident = f"{st.st_size}:{st.st_mtime_ns}"
    if ident == w.get("etag"):                      # stat unchanged: no hashing, no read
        return CheckResult(True, not_modified=True, identity=ident, etag=ident)
    try:
        if st.st_size > MAX_HASH_FILE:
            return CheckResult(True, hash=ident, identity=ident, etag=ident, text_diffable=False)
        digest = _sha_file(p)
        text, diffable = "", False
        if st.st_size <= MAX_DIFF_FILE:
            try:
                text = normalize.normalize(p.read_bytes().decode("utf-8"))
                diffable = True
            except UnicodeDecodeError:
                pass
        return CheckResult(True, hash=digest, text=text, identity=ident, etag=ident, text_diffable=diffable,
                           nbytes=st.st_size)
    except OSError as e:
        return CheckResult(False, error=f"could not read the file: {type(e).__name__}")


def check_folder(w: dict) -> CheckResult:
    from hub.mcp.sanitize import clean_text
    from hub.tools import file_system
    try:
        d = _safe(w["target"], "folder")
        entries: dict[str, list] = {}
        with os.scandir(d) as it:
            for e in it:
                if len(entries) >= MAX_FOLDER_ENTRIES:
                    break
                try:
                    st = e.stat(follow_symlinks=False)
                    if e.is_symlink() or getattr(st, "st_file_attributes", 0) & _REPARSE:
                        continue                                    # links and junctions are never followed
                    if file_system.is_protected(d / e.name):
                        continue
                    entries[clean_text(e.name, 120)] = [int(st.st_size) if stat_mod.S_ISREG(st.st_mode) else 0, st.st_mtime_ns]
                except OSError:
                    continue
    except (store.WatchError, OSError) as e:
        return CheckResult(False, error=("the folder is gone or unreadable" if isinstance(e, OSError) else str(e))[:200])
    return CheckResult(True, hash=normalize.sha(json.dumps(entries, sort_keys=True)), entries=entries)


async def run_check(w: dict) -> CheckResult:
    kind = w["kind"]
    if kind in ("web", "feed"):
        return await check_web(w)
    loop = asyncio.get_running_loop()
    fn = check_file if kind == "file" else check_folder
    try:
        return await asyncio.wait_for(loop.run_in_executor(None, fn, w), CHECK_TIMEOUT_S)
    except asyncio.TimeoutError:
        return CheckResult(False, error=f"check timed out after {CHECK_TIMEOUT_S}s")
