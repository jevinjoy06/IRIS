"""RSS 2.0 / Atom reader. Titles + short summaries only; everything is third-party text (untrusted).

XML safety: any DOCTYPE or ENTITY declaration (the carrier of billion-laughs, quadratic blow-up and XXE tricks)
makes the document be REFUSED before the parser sees it, so no entity is ever expanded and no external resource
is ever resolved. Input size and item counts are capped. HTML in summaries is reduced to plain text.
"""
from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from html.parser import HTMLParser

MAX_BYTES = 1_000_000
MAX_ITEMS = 50
_FORBIDDEN = re.compile(rb"<!\s*(DOCTYPE|ENTITY)|<\?xml-stylesheet", re.IGNORECASE)
_CTRL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f  ‪-‮⁦-⁩​-‏﻿]")


class FeedError(Exception):
    """The document is not a usable (or not a safe) feed. Message is user-safe."""


@dataclass
class Item:
    title: str
    summary: str
    link: str
    published: str


class _Strip(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self._skip = 0

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style"):
            self._skip += 1
        elif tag in ("br", "p", "div", "li"):
            self.parts.append(" ")

    def handle_endtag(self, tag):
        if tag in ("script", "style") and self._skip:
            self._skip -= 1

    def handle_data(self, data):
        if not self._skip:
            self.parts.append(data)


def plain(text: str | None, limit: int) -> str:
    if not text:
        return ""
    p = _Strip()
    try:
        p.feed(text[:20_000])
        p.close()
    except Exception:  # noqa: BLE001 - malformed HTML: fall back to the raw text without tags
        return _CTRL.sub("", re.sub(r"<[^>]*>", " ", text))[:limit]
    out = re.sub(r"\s+", " ", _CTRL.sub("", "".join(p.parts))).strip()
    return out if len(out) <= limit else out[:limit - 1] + "…"


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1].lower() if isinstance(tag, str) else ""


def _text(el: ET.Element | None) -> str:
    return "".join(el.itertext()) if el is not None else ""


def _first(f: dict, *names: str):
    return next((f[n] for n in names if f.get(n) is not None), None)


def _safe_link(url: str) -> str:
    u = url.strip()
    return u[:500] if re.match(r"https?://", u, re.IGNORECASE) else ""


def looks_like_feed(data: bytes | str) -> bool:
    head = (data[:2000] if isinstance(data, (bytes, str)) else b"")
    head = head.lower() if isinstance(head, bytes) else head.lower().encode("utf-8", "ignore")
    return b"<rss" in head or b"<feed" in head or b"<rdf:rdf" in head


def parse_feed(data: bytes | str, max_items: int = MAX_ITEMS) -> tuple[str, list[Item]]:
    """(feed title, items). Raises FeedError for oversized, entity-bearing or malformed documents."""
    raw = data.encode("utf-8", "replace") if isinstance(data, str) else data
    if len(raw) > MAX_BYTES:
        raise FeedError("feed is larger than 1 MB; refused")
    if _FORBIDDEN.search(raw) or _FORBIDDEN.search(raw.replace(b"\x00", b"")):    # also catches UTF-16 spellings
        raise FeedError("feed contains a DOCTYPE/ENTITY declaration; refused for safety")
    try:
        root = ET.fromstring(raw)
    except ET.ParseError:
        raise FeedError("not a valid RSS/Atom document") from None
    except Exception:  # noqa: BLE001 - e.g. recursion/memory limits: refuse, never crash
        raise FeedError("feed could not be parsed safely") from None
    kind = _local(root.tag)
    if kind not in ("rss", "feed", "rdf"):
        raise FeedError("not an RSS or Atom feed")
    items: list[Item] = []
    title = ""
    if kind == "feed":                                        # Atom
        title = plain(_text(next((c for c in root if _local(c.tag) == "title"), None)), 120)
        for e in root:
            if _local(e.tag) != "entry":
                continue
            f = {_local(c.tag): c for c in e}
            link = ""
            for c in e:
                if _local(c.tag) == "link" and c.get("rel", "alternate") == "alternate":
                    link = c.get("href", "")
                    break
            items.append(Item(plain(_text(f.get("title")), 200), plain(_text(_first(f, "summary", "content")), 500),
                              _safe_link(link), plain(_text(_first(f, "updated", "published")), 40)))
            if len(items) >= max_items:
                break
    else:                                                     # RSS 2.0 / RDF
        channel = root if kind == "rdf" else next((c for c in root if _local(c.tag) == "channel"), root)
        title = plain(_text(next((c for c in channel if _local(c.tag) == "title"), None)), 120)
        for e in root.iter():
            if _local(e.tag) != "item":
                continue
            f = {_local(c.tag): c for c in e}
            items.append(Item(plain(_text(f.get("title")), 200), plain(_text(f.get("description")), 500),
                              _safe_link(_text(f.get("link"))), plain(_text(_first(f, "pubdate", "date")), 40)))
            if len(items) >= max_items:
                break
    return title, items
