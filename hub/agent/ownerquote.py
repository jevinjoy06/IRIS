"""Owner-quote exemption from the taint gate (QA-LIVE-02).

Problem: after any web/connector tool ran, the session is tainted and STRICT taint asks about everything that is not
read-only, so "remember that X" or "fetch https://..." typed by the owner right after a weather question raised a card.

The exemption is deliberately tiny and provable. A tainted call is waived ONLY when every character the call can carry
to its destination is copied, unchanged, from the owner's own latest typed message in this very turn:

* ``memory_write``: ``content`` is the owner's WHOLE sentence/clause (the message, or one sentence of it, optionally minus
  a leading "remember (that)" / "note" / "save this:" command), never a cut out of the middle, so its meaning cannot flip
  (SG-A2). The message must be short (<= 300 chars), instruction-shaped (everything outside the quote <= 80 chars), contain
  no question / conditional ("?", "is it true", "if", "what if", "should I", "do you think"...), no paste markers (several
  URLs, 3+ lines, code fences, quoted/forwarded/email-header blocks) and every tag must be verbatim in the message. Text is
  compared AND stored after one fixed normalisation (Unicode spaces incl. NBSP/U+2028/2029 become one ASCII space, runs
  collapse, outer quotes and trailing ``.!?`` dropped); case, spelling and order must match exactly. Only ``tier`` (enum) and
  ``importance`` (0..1) may accompany it.
* ``web_fetch`` / ``http_request``: the owner's message (< 300 chars) holds exactly ONE URL token (delimited by whitespace,
  quotes or brackets, one trailing ``.,;:!?`` ignored) and ``url`` IS that token (scheme, host, port, path and query exactly;
  no fragment, userinfo, trailing-dot host, non-ASCII or punycode host); a prefix of it never passes (SG-A1). Only
  ``max_chars`` (web_fetch) / a GET or HEAD ``method`` (http_request) may accompany it.
* Disabled when ``IRIS_TOKEN`` is unset (dev mode, SG-A5): without authentication any local process can type as the owner.

Where the owner's message comes from is NOT decided here: ``hub.agent.runner._owner_text`` returns it only for an
attended, user-initiated, typed (not spoken), non-autonomous task, and it is set by ``hub.brain`` from the websocket
message text itself, never from tool output, retrieved memory or history. Everything here fails closed: any doubt,
any exception, an unknown argument, an over-long message (a paste is not a quick follow-up) means "not exempt" and the
normal card is raised exactly as before.
"""
from __future__ import annotations

import logging
import os
import re
import unicodedata
from contextvars import ContextVar
from urllib.parse import urlsplit

log = logging.getLogger("iris.ownerquote")

MAX_OWNER_MESSAGE = 300       # a long message is most likely a paste: never exempt (URL exemption needs < 300)
MAX_QUOTE = 300
MIN_QUOTE = 4
MAX_REST = 80                 # characters of the message OUTSIDE the quote (an instruction, not a paste)
MAX_EXEMPT_PER_TASK = 3       # exempt calls per task; the rest ask
_STRIP = " \t\r\n\"'`“”‘’"
_TRAILING = ".!?"

# Verified memory_write content for the call being dispatched right now. ``hub.tools.registry._memory_write`` reads it
# to keep a verified owner quote out of quarantine (taint would otherwise hold it for review). Set by the runner only
# around the dispatch of a call the exemption approved; never settable by a tool or the model.
_verified_write: ContextVar[str | None] = ContextVar("iris_owner_quote_write", default=None)

_BAD_CATEGORIES = ("Cc", "Cf", "Co", "Cs")


def _clean(text: str) -> str | None:
    """Fixed normalisation used for BOTH the comparison and the stored text: control/format/private-use/surrogate characters
    (other than tab/CR/LF, which become spaces) refuse (None); every Unicode space (Zs, Zl, Zp: NBSP, U+2028/2029, U+3000...)
    becomes one ASCII space; runs collapse."""
    out = []
    for c in text:
        cat = unicodedata.category(c)
        if c in "\t\r\n" or cat in ("Zs", "Zl", "Zp"):
            out.append(" ")
        elif cat in _BAD_CATEGORIES:
            return None
        else:
            out.append(c)
    return " ".join("".join(out).split())


def normalise_quote(text: object) -> str | None:
    """The quote as compared AND stored: ``_clean``, outer quotes/space and trailing .!? removed. None when unusable."""
    if not isinstance(text, str):
        return None
    c = _clean(text)
    if c is None:
        return None
    q = c.strip(_STRIP).rstrip(_TRAILING).strip(_STRIP)
    return q if MIN_QUOTE <= len(q) <= MAX_QUOTE else None


_CMD_ONLY = re.compile(r"^(?:please\s+)?(?:remember|note|save|store|memori[sz]e|keep in mind|write down|add to memory)\b\s*[:,\-]*\s*", re.I)
_CMD_FULL = re.compile(_CMD_ONLY.pattern + r"(?:(?:this|that)\b\s*[:,\-]*\s*)?", re.I)
_DOUBT = re.compile(r"[?¿？]|\b(?:is it true|what if|if|unless|whether|suppose|supposing|do you think|are you sure|"
                    r"should i|can i|could i|would it|how about)\b", re.I)
_PASTE = re.compile(r"(?im)^\s*(?:>|(?:from|to|cc|bcc|subject|sent|date|reply-to)\s*:|-{2,}\s*(?:original|forwarded)|"
                    r"begin forwarded)|forwarded message|original message|```|~~~|<\s*/?\s*[a-z][a-z0-9]*(?:\s[^>]*)?/?>")
_SENTENCE = re.compile(r"(?<=[.!?;])\s+")


def _is_paste(raw: str) -> bool:
    lines = [ln for ln in re.split(r"[\r\n  \x0b\x0c\x85]+", raw) if ln.strip()]
    return len(lines) >= 3 or len(re.findall(r"(?i)\b(?:https?|ftp)://", raw)) > 1 or bool(_PASTE.search(raw))


def _candidates(sentence: str) -> set[str]:
    out = {sentence}
    for rx in (_CMD_ONLY, _CMD_FULL):
        m = rx.match(sentence)
        if m:
            out.add(sentence[m.end():])
    return {n for n in (normalise_quote(c) for c in out) if n}


def _owner_ok(owner: str) -> str | None:
    """The cleaned owner message when it is short, not a paste and not a question/conditional; else None."""
    if not owner.strip() or len(owner) > MAX_OWNER_MESSAGE or _is_paste(owner):
        return None
    c = _clean(owner)
    if c is None or _DOUBT.search(c):
        return None
    return c


def _memory_text_ok(piece: object, owner: str) -> bool:
    """``piece`` is the owner's whole sentence (optionally minus a leading command) and the rest of the message is short."""
    q = normalise_quote(piece)
    c = _owner_ok(owner)
    if q is None or c is None or len(c) - len(q) > MAX_REST:
        return False
    return any(q in _candidates(s) for s in _SENTENCE.split(c) if s.strip())


def _tag_ok(piece: object, owner: str) -> bool:
    q = normalise_quote(piece)
    c = _owner_ok(owner)
    return q is not None and c is not None and q in c


_MEMORY_ARGS = {"content", "tier", "importance", "tags"}


def _memory_write_ok(args: dict, owner: str) -> bool:
    if set(args) - _MEMORY_ARGS or not _memory_text_ok(args.get("content"), owner):
        return False
    if args.get("tier") not in (None, "", "core", "relevant", "archive"):
        return False
    imp = args.get("importance")
    if imp is not None and (isinstance(imp, bool) or not isinstance(imp, (int, float)) or not 0.0 <= imp <= 1.0):
        return False
    tags = args.get("tags")
    if tags in (None, "", [], ()):
        return True
    return isinstance(tags, list) and len(tags) <= 5 and all(isinstance(t, str) and _tag_ok(t, owner) for t in tags)


_URL_DELIMS = re.compile("[\\s\"'`<>()\\[\\]{}“”‘’«»]+")
_URL_TRAIL = ".,;:!?"


def _url_token(owner: str) -> str | None:
    """The owner's single URL token, or None when the message has zero or several, or is not short/clean."""
    c = _clean(owner)
    if c is None or len(owner) >= MAX_OWNER_MESSAGE or _is_paste(owner):
        return None
    if len(re.findall(r"(?i)(?:https?|ftp|file)://", c)) != 1:
        return None
    toks = [t for t in _URL_DELIMS.split(c) if re.match(r"(?i)https?://", t)]
    return toks[0] if len(toks) == 1 else None


def _same_url(url: str, token: str) -> bool:
    if url not in (token, token.rstrip(_URL_TRAIL)):
        return False
    if not url.isascii() or not url.isprintable() or any(ch in url for ch in "\\#@ "):
        return False       # backslash, fragment, userinfo, whitespace, controls, non-ASCII: fail closed
    a = urlsplit(url)
    host = a.hostname or ""
    if a.scheme.lower() not in ("http", "https") or not host:
        return False
    labels = host.split(".")
    if host.endswith(".") or any(not lab or lab.startswith("xn--") for lab in labels):
        return False       # trailing dot, empty label, punycode
    try:
        a.port
    except ValueError:
        return False
    return True


def _url_in_owner(url: object, owner: str) -> bool:
    if not isinstance(url, str) or not url or url != url.strip() or len(url) > 300:
        return False
    token = _url_token(owner)
    return token is not None and _same_url(url, token)


def _web_fetch_ok(args: dict, owner: str) -> bool:
    if set(args) - {"url", "max_chars"}:
        return False
    mc = args.get("max_chars")
    if mc is not None and (isinstance(mc, bool) or not isinstance(mc, int) or not 0 < mc <= 100_000):
        return False
    return _url_in_owner(args.get("url"), owner)


def _http_request_ok(args: dict, owner: str) -> bool:
    if set(args) - {"url", "method"}:
        return False
    method = args.get("method")
    if method not in (None, "") and not (isinstance(method, str) and method.strip().upper() in ("GET", "HEAD")):
        return False
    return _url_in_owner(args.get("url"), owner)


_CHECKS = {"memory_write": _memory_write_ok, "web_fetch": _web_fetch_ok, "http_request": _http_request_ok}


def exempt(tool: object, args: object, owner_text: object) -> bool:
    """True only when ``tool(args)`` carries nothing but characters from ``owner_text`` (see the module docstring)."""
    try:
        check = _CHECKS.get(tool) if isinstance(tool, str) else None
        if (check is None or not isinstance(args, dict) or not isinstance(owner_text, str)
                or not owner_text.strip() or len(owner_text) > MAX_OWNER_MESSAGE):
            return False
        if not os.environ.get("IRIS_TOKEN", "").strip():
            return False        # SG-A5: dev mode (no authentication): any local process can type as the owner
        return bool(check(args, owner_text))
    except Exception:  # noqa: BLE001 - any doubt asks
        log.warning("owner-quote check failed (asking)", exc_info=True)
        return False


def verified_write(content: object) -> bool:
    """For the registry: is ``content`` exactly the memory_write content the gate just verified for this dispatch?"""
    got = _verified_write.get()
    return got is not None and normalise_quote(content) == got


def set_verified_write(args: dict | None):
    """Mark the call about to be dispatched (token for ``reset``). A non-memory call or no quote marks nothing."""
    q = normalise_quote(args.get("content")) if isinstance(args, dict) else None
    return _verified_write.set(q)


def reset(token) -> None:
    _verified_write.reset(token)
