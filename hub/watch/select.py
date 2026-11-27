"""CSS-subset selector walker (stdlib html.parser) and literal-phrase anchor.

Grammar: up to 3 whitespace-separated descendant parts, each ``tag``, ``#id``, ``.class``, ``tag.class`` or ``tag#id``.
At most 20 matches are kept and the extracted text is capped at 64 KB.
"""
from __future__ import annotations

import re
from html.parser import HTMLParser

MAX_SELECTOR = 120
MAX_PARTS = 3
MAX_MATCHES = 20
MAX_BYTES = 64 * 1024
MAX_DEPTH = 100          # deeper nesting is refused: the ancestor walk is O(depth) per tag (quadratic DoS)
MAX_WORK = 3_000_000     # total ancestor-walk steps per page
_PART = re.compile(r"^([a-zA-Z][a-zA-Z0-9]{0,15})?(?:([#.])([A-Za-z_][\w-]{0,60}))?$")
_VOID = {"br", "hr", "img", "input", "meta", "link", "area", "base", "col", "embed", "source", "track", "wbr"}
_SKIP = {"script", "style", "noscript", "svg", "template", "iframe"}
_BLOCK = {"p", "div", "li", "ul", "ol", "tr", "table", "section", "article", "h1", "h2", "h3", "h4", "h5", "h6",
          "pre", "blockquote", "main", "td", "th", "dd", "dt"}


class SelectorError(ValueError):
    """Message is shown to the model verbatim."""


def parse_selector(sel: str) -> list[tuple[str | None, str | None, str | None]]:
    """-> [(tag, kind '#'|'.'|None, name)] (raises SelectorError)."""
    if not isinstance(sel, str) or not sel.strip():
        raise SelectorError("selector is empty")
    if len(sel) > MAX_SELECTOR:
        raise SelectorError(f"selector is longer than {MAX_SELECTOR} characters")
    parts = sel.split()
    if len(parts) > MAX_PARTS:
        raise SelectorError(f"selector may have at most {MAX_PARTS} descendant parts")
    out = []
    for p in parts:
        m = _PART.match(p)
        if not m or not p:
            raise SelectorError("selector supports only tag, #id, .class, tag.class, tag#id parts (space = descendant)")
        out.append((m.group(1).lower() if m.group(1) else None, m.group(2), m.group(3)))
    return out


def _matches(part, tag: str, attrs: dict) -> bool:
    ptag, kind, name = part
    if ptag and ptag != tag:
        return False
    if kind == "#":
        return attrs.get("id") == name
    if kind == ".":
        return name in (attrs.get("class") or "").split()
    return True


class _Walker(HTMLParser):
    def __init__(self, parts) -> None:
        super().__init__(convert_charrefs=True)
        self.parts = parts
        self.stack: list[tuple[str, dict]] = []
        self.cap_depth: list[int] = []      # stack depth at which the current match started
        self.buf: list[str] = []
        self.matches: list[str] = []
        self.size = 0
        self.skip = 0
        self.work = 0

    def _chain_ok(self, tag: str, attrs: dict) -> bool:
        if not _matches(self.parts[-1], tag, attrs):
            return False
        i = len(self.parts) - 2
        for t, a in reversed(self.stack):
            if i < 0:
                break
            self.work += 1
            if self.work > MAX_WORK:
                raise SelectorError("the page is too complex to select from")
            if _matches(self.parts[i], t, a):
                i -= 1
        return i < 0

    def handle_starttag(self, tag, attrs_list):
        tag = tag.lower()
        attrs = {k.lower(): (v or "") for k, v in attrs_list}
        if len(self.matches) >= MAX_MATCHES or self.size >= MAX_BYTES:
            return
        if tag in _VOID:
            if self.cap_depth and tag == "br":
                self.buf.append("\n")
            return
        if self.cap_depth and tag in _SKIP:
            self.skip += 1
        if not self.cap_depth and self._chain_ok(tag, attrs):
            self.cap_depth.append(len(self.stack))
            self.buf = []
        if len(self.stack) >= MAX_DEPTH:
            raise SelectorError("the page nests elements too deeply to select from")
        self.stack.append((tag, attrs))
        if self.cap_depth and tag in _BLOCK:
            self.buf.append("\n")

    def handle_endtag(self, tag):
        tag = tag.lower()
        for i in range(len(self.stack) - 1, -1, -1):
            if self.stack[i][0] == tag:
                del self.stack[i:]
                break
        else:
            return
        if tag in _SKIP and self.skip:
            self.skip -= 1
        if self.cap_depth and len(self.stack) <= self.cap_depth[0]:
            self.cap_depth.clear()
            text = "".join(self.buf).strip()
            self.buf = []
            if text and len(self.matches) < MAX_MATCHES:
                self.matches.append(text)
                self.size += len(text.encode("utf-8", "ignore"))

    def handle_data(self, data):
        if self.cap_depth and not self.skip:
            self.buf.append(data)


def select_html(html: str, selector: str) -> str:
    """Text of the (first 20) elements matching ``selector``, joined by blank lines, capped at 64 KB."""
    w = _Walker(parse_selector(selector))
    try:
        w.feed(html)
        w.close()
    except SelectorError:
        raise
    except Exception:  # noqa: BLE001 - html.parser is lenient; keep what was gathered
        pass
    if w.cap_depth and w.buf and len(w.matches) < MAX_MATCHES:
        w.matches.append("".join(w.buf).strip())
    return "\n\n".join(w.matches).encode("utf-8", "ignore")[:MAX_BYTES].decode("utf-8", "ignore")


def validate_anchor(anchor: object) -> str:
    if not isinstance(anchor, str) or not (1 <= len(anchor.strip()) <= 80):
        raise SelectorError("anchor must be 1-80 characters")
    return anchor.strip()


def extract_anchor(text: str, anchor: str, lines: int = 5) -> str:
    """The text after the literal phrase: the rest of its line, then the next non-empty lines (5 in all)."""
    i = text.lower().find(anchor.lower())
    if i < 0:
        return ""
    rest = [ln.strip() for ln in text[i + len(anchor):].split("\n") if ln.strip()]
    return "\n".join(rest[:lines])
