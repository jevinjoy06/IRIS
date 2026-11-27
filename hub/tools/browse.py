"""web_browse / web_screenshot: read-only JS-rendering page access via Playwright.

Read-only by construction: we load a page, read text/links/title or take a
screenshot, and close it. No clicks, typing, forms or downloads. The SSRF guard is
the same one web_fetch uses (``web_fetch.check_url``), applied to the first URL AND
to every request the page makes (redirects, scripts, frames), so a page cannot
bounce the browser at the hub's own services, the LAN or cloud metadata. Every
result is flagged untrusted (source 'web') so the taint gate applies.

Playwright is optional: without it the tools return a clear 'run: ...' error.
"""
from __future__ import annotations

import asyncio
import ipaddress
import logging
import socket
import time
import uuid
from pathlib import Path
from urllib.parse import urlparse

from hub.agent.risk import SCRATCH_DIR
from hub.tools import web_fetch
from hub.tools.web_fetch import clean_echo, mark_untrusted

log = logging.getLogger("iris.browse")

INSTALL_HINT = "run: pip install playwright && playwright install chromium"
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) IRIS/1.0 (personal assistant; read-only)"
NAV_TIMEOUT_MS = 20_000
TOTAL_TIMEOUT_S = 35
MAX_CHARS = 12_000
MAX_LINKS = 100
SHOT_DIR = SCRATCH_DIR / "web-shots"
KEEP_SHOTS = 30
EXTRACT_MODES = ("text", "links", "title")
_SKIP_RESOURCES = frozenset({"image", "media", "font"})
_sem = asyncio.Semaphore(2)

_TEXT_JS = "() => (document.body ? document.body.innerText : '')"
_LINKS_JS = """() => Array.from(document.querySelectorAll('a[href]')).slice(0, 400).map(
    a => ({text: (a.innerText || a.getAttribute('aria-label') || '').trim().slice(0, 120), href: a.href}))"""


def _validate(url: object) -> tuple[str | None, str | None]:
    """(normalized url, error). Scheme/shape only; the SSRF check is async (``_guard``)."""
    if not isinstance(url, str) or not url.strip():
        return None, "url is required"
    text = url.strip()
    if len(text) > 2048 or any(ord(c) < 32 or ord(c) == 127 for c in text):
        return None, "url is too long or contains control characters"
    if "://" not in text:
        if ":" in text.split("/")[0]:
            return None, "only http(s) URLs can be browsed"
        text = "https://" + text
    parts = urlparse(text)
    if parts.scheme not in ("http", "https"):
        return None, "only http(s) URLs can be browsed"
    if not parts.hostname:
        return None, "URL has no host"
    if parts.username is not None or parts.password is not None:
        return None, "urls with embedded credentials are not allowed"
    return text, None


class _Guard:
    """Per-request guard. NO caching of 'allowed': every request, every redirect hop, is
    re-checked. (The pinning proxy below is what actually closes check-then-connect.)"""

    def __init__(self) -> None:
        self.blocked: str | None = None
        self.nav_blocked = False

    async def error_for(self, url: str) -> str | None:
        parts = urlparse(url)
        if parts.scheme in ("data", "blob", "about"):
            return None
        if parts.scheme not in ("http", "https"):
            return f"blocked scheme {parts.scheme or '?'}:"   # ws:, ftp:, file:, chrome: ...
        return await web_fetch.check_url(url)


# --------------------------------------------------------------------------- pinning proxy
#
# Chromium is pointed at this local proxy (loopback bypass disabled), so EVERY
# connection the page makes -- document, redirect hops, subresources, WebSockets,
# service-worker traffic -- passes through ``pin``: resolve the host ONCE, require
# every address to be public, then connect to that exact IP. The browser never does
# its own DNS, so a hostname that answers public first and private second (DNS
# rebinding) cannot change where the connection goes. TLS is end-to-end (CONNECT).

_HEAD_LIMIT = 64 * 1024


async def _default_resolve(host: str, port: int) -> list[str]:
    infos = await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM)
    return [i[4][0].split("%")[0] for i in infos]


def _is_ip(host: str) -> bool:
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        return False


def _split_hostport(target: str, default_port: int) -> tuple[str, int]:
    if target.startswith("["):                      # [v6]:port
        host, _, rest = target[1:].partition("]")
        return host, int(rest[1:]) if rest.startswith(":") else default_port
    if target.count(":") == 1:
        host, _, port = target.partition(":")
        return host, int(port)
    return target, default_port


class _FilterProxy:
    def __init__(self, resolver=None, connector=None) -> None:
        self._resolve = resolver or _default_resolve
        self._connect = connector or asyncio.open_connection
        self.blocked: str | None = None
        self.port = 0
        self._server = None
        self._tasks: set = set()

    async def start(self) -> int:
        self._server = await asyncio.start_server(self._handle, "127.0.0.1", 0)
        self.port = self._server.sockets[0].getsockname()[1]
        return self.port

    async def stop(self) -> None:
        if self._server is not None:
            self._server.close()
        for t in list(self._tasks):
            t.cancel()

    async def pin(self, host: str, port: int) -> tuple[str | None, str | None]:
        """(ip to connect to, error). One resolution; every address must be public."""
        if not host:
            return None, "blocked: empty host"
        try:
            addrs = [host] if _is_ip(host) else await self._resolve(host, port)
        except OSError as e:
            return None, f"could not resolve {host}: {e}"
        if not addrs:
            return None, f"could not resolve {host}"
        if web_fetch._allow_private():
            return addrs[0], None
        for a in addrs:
            try:
                ip = ipaddress.ip_address(a)
            except ValueError:
                return None, f"unparseable address for {host}"
            if web_fetch._is_blocked_ip(ip):
                return None, f"blocked: {host} resolves to a private/local address ({ip})"
        return addrs[0], None

    async def _handle(self, reader, writer) -> None:
        task = asyncio.current_task()
        self._tasks.add(task)
        try:
            await self._serve(reader, writer)
        except (asyncio.CancelledError, ConnectionError, asyncio.IncompleteReadError, asyncio.LimitOverrunError,
                OSError, ValueError):
            pass
        finally:
            self._tasks.discard(task)
            try:
                writer.close()
            except OSError:
                pass

    async def _deny(self, writer, why: str) -> None:
        self.blocked = self.blocked or why
        writer.write(b"HTTP/1.1 403 Forbidden\r\nConnection: close\r\nContent-Length: 0\r\n\r\n")
        await writer.drain()

    async def _serve(self, reader, writer) -> None:
        head = await reader.readuntil(b"\r\n\r\n")
        if len(head) > _HEAD_LIMIT:
            return
        lines = head.decode("latin-1").split("\r\n")
        method, target, version = (lines[0].split(" ", 2) + ["", ""])[:3]
        if method.upper() == "CONNECT":
            host, port = _split_hostport(target, 443)
            ip, err = await self.pin(host, port)
            if err or ip is None:
                return await self._deny(writer, err or "blocked")
            up_r, up_w = await self._connect(ip, port)
            writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            await writer.drain()
        else:
            u = urlparse(target)
            if u.scheme != "http" or not u.hostname:
                return await self._deny(writer, f"blocked scheme {u.scheme or '?'}:")
            port = u.port or 80
            ip, err = await self.pin(u.hostname, port)
            if err or ip is None:
                return await self._deny(writer, err or "blocked")
            up_r, up_w = await self._connect(ip, port)
            path = (u.path or "/") + (f"?{u.query}" if u.query else "")
            skip = ("proxy-connection", "connection", "keep-alive")
            keep = [ln for ln in lines[1:] if ln and ln.split(":", 1)[0].strip().lower() not in skip]
            out = "\r\n".join([f"{method} {path} {version}", *keep, "Connection: close", "", ""])
            up_w.write(out.encode("latin-1"))
            await up_w.drain()

        async def pump(src, dst):
            try:
                while True:
                    chunk = await src.read(65536)
                    if not chunk:
                        break
                    dst.write(chunk)
                    await dst.drain()
            except (ConnectionError, OSError):
                pass
            finally:
                try:
                    dst.close()
                except OSError:
                    pass
        await asyncio.gather(pump(reader, up_w), pump(up_r, writer))


async def _render_page(url: str, *, want: str, wait_for: str | None, max_chars: int,
                       shot_path: Path | None = None) -> dict:
    proxy = _FilterProxy()
    await proxy.start()
    try:
        return await _drive(proxy, url, want=want, wait_for=wait_for, shot_path=shot_path)
    finally:
        await proxy.stop()


async def _drive(proxy: _FilterProxy, url: str, *, want: str, wait_for: str | None,
                 shot_path: Path | None = None) -> dict:
    """Drive Chromium. Returns {title, text|links, final_url[, blocked]}; raises
    ImportError if Playwright is missing, RuntimeError with a hint if Chromium is."""
    try:
        from playwright.async_api import async_playwright
        from playwright.async_api import Error as PWError
        from playwright.async_api import TimeoutError as PWTimeout
    except ImportError:
        raise ImportError(INSTALL_HINT) from None

    guard = _Guard()

    async def route(r):
        req = r.request
        err = await guard.error_for(req.url)
        if err:
            guard.blocked = guard.blocked or err
            try:
                if req.is_navigation_request() and req.frame == req.frame.page.main_frame:
                    guard.nav_blocked = True      # the page itself (or a redirect hop of it) was refused
            except Exception:  # noqa: BLE001 - classification only
                guard.nav_blocked = True
            await r.abort("blockedbyclient")
        elif req.resource_type in _SKIP_RESOURCES and shot_path is None:
            await r.abort()
        else:
            await r.continue_()

    async with async_playwright() as pw:
        try:
            browser = await pw.chromium.launch(
                headless=True,
                proxy={"server": f"http://127.0.0.1:{proxy.port}", "bypass": "<-loopback>"})
        except PWError as e:
            if "xecutable" in str(e) or "playwright install" in str(e):
                raise RuntimeError("Chromium is not installed for Playwright; " + INSTALL_HINT) from None
            raise
        try:
            ctx = await browser.new_context(
                user_agent=UA, accept_downloads=False, service_workers="block",
                viewport={"width": 1280, "height": 800}, java_script_enabled=True)
            await ctx.route("**/*", route)
            try:
                await ctx.route_web_socket("**/*", lambda ws: ws.close(code=1008, reason="blocked by IRIS"))
            except AttributeError:
                pass  # older Playwright: the proxy still refuses private WebSocket targets
            page = await ctx.new_page()
            page.set_default_timeout(NAV_TIMEOUT_MS)
            try:
                await page.goto(url, wait_until="domcontentloaded", timeout=NAV_TIMEOUT_MS)
                try:
                    await page.wait_for_load_state("networkidle", timeout=4000)
                except PWTimeout:
                    pass  # chatty pages never go idle; what rendered so far is fine
                if wait_for:
                    try:
                        await page.wait_for_selector(wait_for, timeout=8000)
                    except PWTimeout:
                        pass
                    except PWError as e:
                        raise ValueError(f"wait_for is not a valid selector: {clean_echo(e, 120)}") from None
            except PWError as e:
                if guard.blocked or proxy.blocked:
                    return {"blocked": guard.blocked or proxy.blocked}
                raise RuntimeError(f"page failed to load: {clean_echo(e, 200)}") from None
            if (guard.blocked or proxy.blocked) and (
                    guard.nav_blocked or page.url.startswith(("chrome-error:", "about:"))):
                # A redirect (or the page itself) was refused: there is no page to read.
                return {"blocked": guard.blocked or proxy.blocked}
            out: dict = {"final_url": page.url, "title": (await page.title()) or ""}
            if guard.blocked or proxy.blocked:
                out["blocked"] = guard.blocked or proxy.blocked
            if shot_path is not None:
                shot_path.parent.mkdir(parents=True, exist_ok=True)
                await page.screenshot(path=str(shot_path), full_page=False)
            elif want == "links":
                out["links"] = await page.evaluate(_LINKS_JS)
            elif want == "text":
                out["text"] = (await page.evaluate(_TEXT_JS)) or ""
            return out
        finally:
            await browser.close()


def _tidy_text(text: str) -> str:
    import re
    text = re.sub(r"[ \t\r\f\v]+", " ", text)
    text = re.sub(r"\n\s*\n+", "\n\n", text)
    return "\n".join(ln.strip() for ln in text.split("\n")).strip()


async def _guarded(url: str, **kw) -> dict:
    err = await web_fetch.check_url(url)
    if err:
        return {"ok": False, "url": clean_echo(url), "error": clean_echo(err)}
    try:
        async with _sem:
            return await asyncio.wait_for(_render_page(url, **kw), TOTAL_TIMEOUT_S)
    except ImportError:
        return {"ok": False, "error": f"Playwright is not installed; {INSTALL_HINT}"}
    except asyncio.TimeoutError:
        return {"ok": False, "url": clean_echo(url), "error": f"page took longer than {TOTAL_TIMEOUT_S}s"}
    except (RuntimeError, ValueError) as e:
        return {"ok": False, "url": clean_echo(url), "error": clean_echo(e, 300) or "browse failed"}
    except Exception as e:  # noqa: BLE001 - browser failures must come back as tool errors
        log.warning("web_browse failed: %r", e)
        return {"ok": False, "url": clean_echo(url), "error": clean_echo(f"browser error: {type(e).__name__}: {e}", 300)}


async def browse(url: str, wait_for: str | None = None, extract: str = "text",
                 max_chars: int = MAX_CHARS) -> dict:
    """Render ``url`` (JavaScript runs) and return its text, links or title.
    EVERY result is flagged untrusted: even errors echo remote-controlled text."""
    norm, err = _validate(url)
    if err:
        return {"ok": False, "error": err}
    extract = str(extract or "text").strip().lower()
    if extract not in EXTRACT_MODES:
        return {"ok": False, "error": "extract must be one of: " + ", ".join(EXTRACT_MODES)}
    if wait_for is not None and (not isinstance(wait_for, str) or len(wait_for) > 200):
        return {"ok": False, "error": "wait_for must be a CSS selector under 200 characters"}
    try:
        max_chars = max(500, min(int(max_chars or MAX_CHARS), 50_000))
    except (TypeError, ValueError):
        max_chars = MAX_CHARS
    res = await _guarded(norm, want=extract, wait_for=(wait_for or None), max_chars=max_chars)
    if res.get("blocked") and "error" not in res and (
            len(res) == 1 or not (res.get("title") or res.get("text") or res.get("links"))):
        res = {"ok": False, "url": clean_echo(norm), "error": clean_echo(res["blocked"])}
    if res.get("error") is not None:
        return mark_untrusted({"ok": False, **{k: v for k, v in res.items() if k != "ok"}}, source="web")
    out: dict = {"ok": True, "url": clean_echo(res.get("final_url") or norm, 500),
                 "title": clean_echo(res.get("title", ""), 300)}
    if res.get("blocked"):
        out["note"] = "some sub-requests were blocked by the safety guard: " + clean_echo(res["blocked"])
    if extract == "text":
        text = _tidy_text(str(res.get("text", "")))
        out["text"] = text[:max_chars]
        out["truncated"] = len(text) > max_chars
    elif extract == "links":
        links, seen = [], set()
        for item in (res.get("links") or []):
            href = str(item.get("href", "")) if isinstance(item, dict) else ""
            if urlparse(href).scheme in ("http", "https") and href not in seen:
                seen.add(href)
                links.append({"text": clean_echo(item.get("text", ""), 120), "url": clean_echo(href, 400)})
            if len(links) >= MAX_LINKS:
                break
        out["links"] = links
    return mark_untrusted(out, source="web")


def _prune_shots() -> None:
    try:
        shots = sorted(SHOT_DIR.glob("*.png"), key=lambda p: p.stat().st_mtime, reverse=True)
        for old in shots[KEEP_SHOTS:]:
            old.unlink(missing_ok=True)
    except OSError as e:
        log.debug("screenshot prune failed: %s", e)


async def screenshot(url: str) -> dict:
    """Render ``url`` and save a PNG in the hub scratch dir; ``look`` can describe it
    via its ``image_path`` argument."""
    from hub import livecams
    refusal = livecams.refusal_if_active()  # no screenshot of any kind while a live tile is on screen
    if refusal:
        return refusal
    norm, err = _validate(url)
    if err:
        return {"ok": False, "error": err}
    path = SHOT_DIR / f"{int(time.time())}-{uuid.uuid4().hex[:8]}.png"
    res = await _guarded(norm, want="title", wait_for=None, max_chars=500, shot_path=path)
    if res.get("blocked") and "error" not in res and (
            len(res) == 1 or not (res.get("title") or res.get("text") or res.get("links"))):
        res = {"ok": False, "url": clean_echo(norm), "error": clean_echo(res["blocked"])}
    if res.get("error") is not None:
        return mark_untrusted({"ok": False, **{k: v for k, v in res.items() if k != "ok"}}, source="web")
    if not path.is_file():
        return mark_untrusted({"ok": False, "error": "screenshot was not produced"}, source="web")
    _prune_shots()
    return mark_untrusted({"ok": True, "path": str(path), "url": clean_echo(res.get("final_url") or norm, 500),
                           "title": clean_echo(res.get("title", ""), 300),
                           "hint": "pass this path as image_path to the look tool to have it described"},
                          source="web")


def is_shot_path(path: object) -> bool:
    """True only for a PNG inside the screenshot dir (what ``look`` may open)."""
    if not isinstance(path, str) or not path:
        return False
    try:
        p = Path(path).resolve()
        p.relative_to(SHOT_DIR.resolve())
        return p.suffix.lower() == ".png" and p.is_file()
    except (ValueError, OSError):
        return False
