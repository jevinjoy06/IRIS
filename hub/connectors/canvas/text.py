"""Canvas rich text -> inert plain text. Teacher-authored HTML/markdown is an injection channel, so this module
only ever REMOVES: no tag survives, no URL is kept or fetched, script/style/iframe/object/embed/svg/template
bodies are dropped, comments and entities are neutralised, then control/bidi characters and length are handled."""
from __future__ import annotations

from html.parser import HTMLParser

from hub.mcp import sanitize

_SKIP = frozenset({"script", "style", "iframe", "object", "embed", "svg", "math", "template", "noscript", "head",
                   "title", "applet", "frame", "frameset", "form", "canvas", "audio", "video"})
_BLOCK = frozenset({"p", "div", "br", "li", "ul", "ol", "tr", "table", "h1", "h2", "h3", "h4", "h5", "h6",
                    "blockquote", "pre", "section", "article", "hr"})
MAX_INPUT = 200_000          # never feed the parser more than this


class _Strip(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.out: list[str] = []
        self._skip = 0

    def handle_starttag(self, tag, attrs):
        if tag in _SKIP:
            self._skip += 1
        elif tag in _BLOCK:
            self.out.append(" ")

    def handle_startendtag(self, tag, attrs):
        if tag in _BLOCK:
            self.out.append(" ")

    def handle_endtag(self, tag):
        if tag in _SKIP and self._skip:
            self._skip -= 1
        elif tag in _BLOCK:
            self.out.append(" ")

    def handle_data(self, data):
        if not self._skip:
            self.out.append(data)

    # comments, doctype, processing instructions and CDATA are dropped by not overriding their handlers


def to_text(html: object, limit: int = 1500) -> str:
    """Plain text of ``html`` (or already-plain text), at most ``limit`` characters. Never raises."""
    if not isinstance(html, str) or not html:
        return ""
    raw = html[:MAX_INPUT]
    p = _Strip()
    try:
        p.feed(raw)
        p.close()
        text = "".join(p.out)
    except Exception:  # noqa: BLE001 - malformed markup: fall back to dropping every angle bracket
        text = raw.replace("<", " ").replace(">", " ")
    return sanitize.clean_text(text, limit)


def short(value: object, limit: int = 200) -> str:
    """A name/title field: plain text, single line, capped."""
    return to_text(value if isinstance(value, str) else "", limit)
