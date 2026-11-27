"""http_request: a generic HTTP API caller with the same SSRF guard as web_fetch / web_browse.

* The hostname is resolved ONCE per hop; every address must be public (unless IRIS_FETCH_ALLOW_PRIVATE=1),
  and the connection is then made to that validated IP (TLS name checks still use the real hostname), so a
  DNS answer that changes between the check and the connect cannot reach a private address.
* Redirects are followed only for GET/HEAD, at most 3 hops, each hop re-checked; request headers are sent only
  within the original ORIGIN (same scheme, host and effective port), never after any origin change, and an https
  to http redirect is refused outright while headers are set. A redirect on any other method is not followed.
* Header values (API keys, tokens) are never echoed, logged, or shown on the confirmation card (names only);
  the registry redacts them from the activity log (see ``loggable_args``).
* Every result after the first network step is flagged untrusted, source 'web'.
* Policy (hub/agent/risk.py): GET/HEAD run without asking only for an https host already in the task context;
  anything else (other hosts, any non-GET method, any body) asks.
"""
from __future__ import annotations

import asyncio
import ipaddress
import json
import logging
import re
import socket
import unicodedata
from urllib.parse import urljoin, urlsplit, urlunsplit

import httpx

from hub.tools.web_fetch import _allow_private, _is_blocked_ip, clean_echo, is_hub_loopback, mark_untrusted

log = logging.getLogger("iris.http_request")

METHODS = ("GET", "HEAD", "POST", "PUT", "PATCH", "DELETE")
READ_METHODS = ("GET", "HEAD")
MAX_URL = 2048
MAX_HEADERS = 20
MAX_HEADER_VALUE = 4096
MAX_BODY_BYTES = 64 * 1024     # the approval card shows the WHOLE body, so oversized bodies are refused, never truncated
MAX_RESPONSE_BYTES = 1_000_000
MAX_CHARS = 12_000
MAX_REDIRECTS = 3
TIMEOUT_S = 15.0
TOTAL_TIMEOUT_S = 40
_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) IRIS/1.0"
_HEADER_NAME = re.compile(r"^[A-Za-z0-9!#$%&'*+.^_`|~-]{1,64}$")
_FORBIDDEN_HEADERS = frozenset({"host", "content-length", "transfer-encoding", "connection", "upgrade", "te",
                                "trailer", "expect", "keep-alive", "proxy-authorization", "proxy-connection"})
_KEEP_RESPONSE_HEADERS = ("content-type", "content-length", "location", "retry-after", "etag", "last-modified",
                          "x-ratelimit-remaining", "x-ratelimit-limit", "x-ratelimit-reset", "link")
TEXTUAL = ("text/", "json", "xml", "javascript", "yaml", "x-www-form-urlencoded", "csv")

# injectable for tests
_transport: httpx.AsyncBaseTransport | None = None


class RequestError(Exception):
    """Expected failure; the message is shown to the model."""


def validate_request(method: object, url: object, headers: object, body: object
                     ) -> tuple[str, str, dict[str, str], bytes | None, str | None]:
    """(method, url, headers, body_bytes, content_type) or RequestError."""
    m = str(method or "GET").strip().upper()
    if m not in METHODS:
        raise RequestError("method must be one of: " + ", ".join(METHODS))
    if not isinstance(url, str) or not url.strip():
        raise RequestError("url is required")
    u = url.strip()
    if len(u) > MAX_URL or any(ord(c) < 32 or ord(c) == 127 or c.isspace() for c in u):
        raise RequestError("url is too long or contains spaces/control characters")
    if "://" not in u:
        u = "https://" + u
    try:
        parts = urlsplit(u)
        _ = parts.port
    except ValueError as e:
        raise RequestError(f"invalid url: {e}") from None
    if parts.scheme not in ("http", "https"):
        raise RequestError("only http:// and https:// URLs are allowed")
    if not parts.hostname:
        raise RequestError("url has no host")
    if parts.username is not None or parts.password is not None:
        raise RequestError("urls with embedded credentials are not allowed; use the headers argument")
    hdrs: dict[str, str] = {}
    if headers not in (None, "", {}):
        if not isinstance(headers, dict):
            raise RequestError("headers must be an object of name: value strings")
        if len(headers) > MAX_HEADERS:
            raise RequestError(f"too many headers (max {MAX_HEADERS})")
        for k, v in headers.items():
            if not isinstance(k, str) or not _HEADER_NAME.match(k):
                raise RequestError(f"invalid header name {clean_echo(k, 40)!r}")
            if k.lower() in _FORBIDDEN_HEADERS:
                raise RequestError(f"header '{k}' cannot be set")
            if not isinstance(v, (str, int, float)) or isinstance(v, bool):
                raise RequestError(f"header '{k}' must have a text value")
            sv = str(v)
            if len(sv) > MAX_HEADER_VALUE or any(ord(c) < 32 and c != "\t" or ord(c) >= 127 for c in sv):
                raise RequestError(f"header '{k}' has an invalid or too-long value")
            hdrs[k] = sv
    data: bytes | None = None
    ctype: str | None = None
    if body not in (None, "", {}, []):
        if m in READ_METHODS:
            raise RequestError(f"a {m} request cannot have a body; use POST/PUT/PATCH")
        if isinstance(body, (dict, list)):
            try:
                data = json.dumps(body).encode("utf-8")
            except (TypeError, ValueError):
                raise RequestError("body is not valid JSON data") from None
            ctype = "application/json"
        elif isinstance(body, str):
            data = body.encode("utf-8")
            if body.lstrip()[:1] in ("{", "["):
                ctype = "application/json"
        else:
            raise RequestError("body must be text or a JSON object")
        if len(data) > MAX_BODY_BYTES:
            raise RequestError(f"body is too large (max {MAX_BODY_BYTES // 1024} KB); it must fit in full on the approval card")
    return m, u, hdrs, data, ctype


async def _resolve_public(host: str, port: int) -> tuple[str | None, str | None]:
    """(ip, error): the first validated address of ``host``. Every returned address must be public."""
    try:
        literal = ipaddress.ip_address(host.strip("[]"))
        infos = [(None, None, None, None, (str(literal), port))]
    except ValueError:
        try:
            infos = await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM)
        except socket.gaierror as e:
            return None, f"could not resolve {clean_echo(host, 100)}: {e}"
    ips = []
    for info in infos:
        try:
            ip = ipaddress.ip_address(info[4][0].split("%")[0])
        except ValueError:
            return None, f"unparseable address for {clean_echo(host, 100)}"
        if _is_blocked_ip(ip):
            return None, f"blocked: {clean_echo(host, 100)} resolves to a private/local address ({ip})"
        ips.append(ip)
    if not ips:
        return None, f"no address for {clean_echo(host, 100)}"
    return str(ips[0]), None


def _origin(url: str) -> tuple[str, str, int]:
    """(scheme, host, effective port): headers are only ever forwarded within one origin."""
    p = urlsplit(url)
    scheme = (p.scheme or "").lower()
    return scheme, (p.hostname or "").lower(), p.port or (443 if scheme == "https" else 80)


def _pinned(url: str, ip: str) -> str:
    parts = urlsplit(url)
    host = f"[{ip}]" if ":" in ip else ip
    netloc = host + (f":{parts.port}" if parts.port else "")
    return urlunsplit((parts.scheme, netloc, parts.path or "/", parts.query, ""))


def _safe_headers(resp: httpx.Response) -> dict[str, str]:
    return {k: clean_echo(resp.headers[k], 200) for k in _KEEP_RESPONSE_HEADERS if k in resp.headers}


async def request(method: object, url: object, headers: object = None, body: object = None,
                  max_chars: object = None) -> dict:
    """Make the request. Always returns a dict; after the first network step the result is untrusted/'web'."""
    try:
        m, u, hdrs, data, ctype = validate_request(method, url, headers, body)
    except RequestError as e:
        return {"ok": False, "error": str(e)}
    try:
        limit = max(500, min(int(max_chars or MAX_CHARS), 50_000))
    except (TypeError, ValueError):
        limit = MAX_CHARS
    try:
        res = await asyncio.wait_for(_do(m, u, hdrs, data, ctype, limit), TOTAL_TIMEOUT_S)
    except asyncio.TimeoutError:
        res = {"ok": False, "url": clean_echo(u, 300), "error": f"request timed out after {TOTAL_TIMEOUT_S}s"}
    from hub.privacy import egress
    egress.record(u, len(str(res.get("body") or res.get("text") or "")), "http_request", ok=bool(res.get("ok")))
    return mark_untrusted(res, source="web")


async def _do(method: str, url: str, hdrs: dict[str, str], data: bytes | None, ctype: str | None,
              limit: int) -> dict:
    origin = _origin(url)
    sent_headers = {"User-Agent": _UA, **hdrs}
    if ctype and not any(k.lower() == "content-type" for k in sent_headers):
        sent_headers["Content-Type"] = ctype
    try:
        async with httpx.AsyncClient(timeout=TIMEOUT_S, follow_redirects=False, transport=_transport) as client:
            for _hop in range(MAX_REDIRECTS + 1):
                parts = urlsplit(url)
                host = (parts.hostname or "").lower()
                port = parts.port or (443 if parts.scheme == "https" else 80)
                send_to, extra = url, {}
                if is_hub_loopback(host, port):
                    return {"ok": False, "url": clean_echo(url, 300), "error": "blocked: that is IRIS's own hub; tools may not call it"}
                if not _allow_private():
                    ip, err = await _resolve_public(host, port)
                    if err:
                        return {"ok": False, "url": clean_echo(url, 300), "error": clean_echo(err, 300)}
                    send_to = _pinned(url, ip)
                    extra = {"sni_hostname": host}
                if hdrs and origin[0] == "https" and parts.scheme == "http":
                    return {"ok": False, "url": clean_echo(url, 300),
                            "error": "refusing to follow a redirect from https to plain http while request headers "
                                     "(possibly credentials) are set; nothing was sent over http"}
                if _origin(url) == origin:        # same scheme + host + effective port: caller headers allowed
                    hop_headers = dict(sent_headers)
                    hop_headers["Host"] = parts.netloc.split("@")[-1]
                else:                             # ANY origin change: drop every caller header (Authorization, Cookie, keys)
                    hop_headers = {"User-Agent": _UA, "Host": parts.netloc}
                async with client.stream(method, send_to, headers=hop_headers, content=data,
                                         extensions=extra) as r:
                    if r.is_redirect and r.headers.get("location"):
                        if method not in READ_METHODS:
                            return {"ok": False, "url": clean_echo(url, 300), "status": r.status_code,
                                    "redirect_to": clean_echo(r.headers["location"], 300),
                                    "error": f"the server answered {r.status_code} with a redirect; redirects are "
                                             f"not followed for {method} requests (nothing was resent)"}
                        url = urljoin(url, r.headers["location"])
                        nxt = urlsplit(url)
                        if nxt.scheme not in ("http", "https") or not nxt.hostname:
                            return {"ok": False, "url": clean_echo(url, 300),
                                    "error": "redirect to a non-http(s) or host-less URL refused"}
                        data = None
                        continue
                    body = bytearray()
                    async for chunk in r.aiter_bytes():
                        body.extend(chunk)
                        if len(body) > MAX_RESPONSE_BYTES:
                            break
                    status, ctype_in = r.status_code, r.headers.get("content-type", "")
                    out_headers, encoding = _safe_headers(r), r.encoding or "utf-8"
                break
            else:
                return {"ok": False, "url": clean_echo(url, 300), "error": "too many redirects"}
    except (httpx.HTTPError, httpx.InvalidURL, ValueError, UnicodeError) as e:
        return {"ok": False, "url": clean_echo(url, 300), "error": clean_echo(f"request failed: {type(e).__name__}", 200)}
    if method == "HEAD":
        text = ""
    elif not ctype_in or any(t in ctype_in.lower() for t in TEXTUAL):
        text = bytes(body).decode(encoding, errors="replace")
    else:
        return {"ok": 200 <= status < 400, "url": clean_echo(url, 500), "status": status, "headers": out_headers,
                "error": f"binary response ({clean_echo(ctype_in, 60)}) not returned", "bytes": len(body)}
    ok = 200 <= status < 400
    return {"ok": ok, "method": method, "url": clean_echo(url, 500), "status": status, "headers": out_headers,
            "body": text[:limit], "truncated": len(text) > limit or len(body) > MAX_RESPONSE_BYTES,
            **({} if ok else {"error": f"HTTP {status}"})}


def loggable_args(args: dict) -> dict:
    """Copy of the call's arguments that is safe to log/persist: header VALUES and the body are hidden."""
    out = dict(args)
    if isinstance(out.get("url"), str) and "?" in out["url"]:
        base, _, query = out["url"].partition("?")
        out["url"] = base + "?" + "&".join(p.split("=", 1)[0] + "=[hidden]" for p in query.split("&") if p)
    if isinstance(out.get("headers"), dict):
        out["headers"] = {str(k): "[hidden]" for k in out["headers"]}
    elif out.get("headers") not in (None, "", {}):
        out["headers"] = "[hidden]"
    if out.get("body") not in (None, "", {}, []):
        out["body"] = f"[{len(json.dumps(out['body'], default=str))} chars]"
    return out


_ESC = {"\\": "\\\\", "\n": "\\n", "\r": "\\r", "\t": "\\t"}
_INVISIBLE_CATS = frozenset({"Cc", "Cf", "Zl", "Zp", "Zs", "Cs", "Co", "Cn"})


def visible(text: str) -> str:
    """Make every control, bidi, zero-width, separator or other invisible character a visible token
    (\\n, \\x1b, \\u{202e} ...). Nothing is truncated: the card shows exactly what will be sent."""
    out = []
    for ch in text:
        o = ord(ch)
        if ch in _ESC:
            out.append(_ESC[ch])
        elif o < 32 or o == 127:
            out.append(f"\\x{o:02x}")
        elif ch != " " and unicodedata.category(ch) in _INVISIBLE_CATS:
            out.append(f"\\u{{{o:04x}}}")
        else:
            out.append(ch)
    return "".join(out)


def ascii_host_url(url: str) -> tuple[str, str]:
    """(url with an ASCII/punycode host, note). A look-alike host such as Cyrillic 'a' in api.github.com
    would be indistinguishable on the card, so non-ASCII hosts are shown as their punycode (xn--...) form."""
    try:
        p = urlsplit(url if "://" in url else "https://" + url)
        host = p.hostname or ""
    except ValueError:
        return url, ""
    if not host or host.isascii():
        return url, ""
    try:
        ace = host.encode("idna").decode("ascii")
    except UnicodeError:
        ace = "".join(c if c.isascii() else f"\\u{{{ord(c):04x}}}" for c in host)
    netloc = p.netloc.rsplit("@", 1)
    tail = netloc[-1]
    port = tail[tail.rfind(":"):] if re.search(r":\d+$", tail) else ""
    new_netloc = (netloc[0] + "@" if len(netloc) == 2 else "") + ace + port
    return (urlunsplit((p.scheme, new_netloc, p.path, p.query, p.fragment)),
            f"WARNING: the host name contains non-ASCII characters and is shown as {ace} (it may imitate another site)")


def summarize(args: dict) -> str:
    """Confirmation-card text: the COMPLETE request. Method, the full URL (query values included), header
    NAMES only (values are secrets), and the entire body; invisible/control/bidi characters are shown as
    tokens and nothing is truncated (oversized bodies are refused in validation instead)."""
    names = ", ".join(visible(str(k)) for k in args["headers"]) if isinstance(args.get("headers"), dict) and args["headers"] else ""
    body = args.get("body")
    shown_url, idn_note = ascii_host_url(str(args.get("url") or ""))
    lines = [f"{visible(str(args.get('method') or 'GET').upper())} {visible(shown_url)}"]
    if idn_note:
        lines.append(idn_note)
    if names:
        lines.append(f"Headers sent (values hidden): {names}")
    if body not in (None, "", {}, []):
        lines.append("Body (complete):")
        lines.append(visible(body if isinstance(body, str) else json.dumps(body, default=str, ensure_ascii=False)))
    return "\n".join(lines)


def log_summary(args: dict) -> str:
    """The persistable/loggable twin of ``summarize``: query values, header values and the body are hidden
    (``loggable_args``) and anything secret-looking is redacted. Never contains the full request."""
    from hub import logs
    safe = loggable_args(args if isinstance(args, dict) else {})
    head = f"{visible(str(safe.get('method') or 'GET').upper())} {visible(str(safe.get('url') or ''))}"
    hdrs = safe.get("headers")
    if isinstance(hdrs, dict) and hdrs:
        head += " (sends headers: " + ", ".join(visible(str(k)) for k in hdrs) + ")"
    if safe.get("body") not in (None, "", {}, []):
        head += f" with body {safe['body']}"
    return str(logs.redact(head))


TOOL_DEFINITIONS = [{"type": "function", "function": {
    "name": "http_request",
    "description": "Call an HTTP API: GET/POST/PUT/PATCH/DELETE a URL with optional headers and JSON/text body; returns "
                   "status and response text. GET to a site the user named runs freely; anything else asks the user "
                   "first. For just reading a web page use web_fetch instead. Header values (API keys) are never shown.",
    "parameters": {"type": "object", "properties": {
        "method": {"type": "string", "enum": list(METHODS), "description": "Default GET"},
        "url": {"type": "string", "description": "Full http(s) URL"},
        "headers": {"type": "object", "description": "Optional request headers, e.g. {\"Authorization\": \"Bearer ...\"}"},
        "body": {"type": "string", "description": "Optional request body (JSON text or plain text); not for GET/HEAD"},
        "max_chars": {"type": "integer", "description": "Max response characters to return (default 12000)"}},
        "required": ["url"]}}}]


async def run(name: str, args: dict, origin_device_id: str | None = None) -> dict:
    a = args if isinstance(args, dict) else {}
    return await request(a.get("method"), a.get("url"), a.get("headers"), a.get("body"), a.get("max_chars"))
