"""ONE shared helper for third-party text (MCP descriptions/results, connector fields, approval cards).

Invisible characters are an attack channel: the Unicode TAG block (U+E0000-E007F) can encode a whole
instruction that a human cannot see and a model can read ("ASCII smuggling"); variation selectors, zero-width,
bidi and other format (Cf) characters can hide payloads or reorder what is displayed. Connectors import this
module; they must not keep their own character lists.

* ``strip``  - remove invisible characters (model-bound text: results, descriptions, schema text).
* ``escape`` - show them as ``<U+2060>`` (human-bound text: approval cards, args summaries) so the user SEES them.
* ``decode_smuggled`` - the ASCII hidden in tag characters, for warnings/tests.
Newline and tab are kept; other control characters are treated as invisible.
"""
from __future__ import annotations

import unicodedata

_KEEP = frozenset("\n\t")
_VS_KEEP = frozenset(chr(0xFE0E) + chr(0xFE0F))   # emoji/text presentation: allowed right after a non-ASCII char
_BAD_CATS = frozenset({"Cc", "Cf", "Co", "Cs", "Cn", "Zl", "Zp"})


def _is_vs(o: int) -> bool:
    return 0xFE00 <= o <= 0xFE0F or 0xE0100 <= o <= 0xE01EF or 0x180B <= o <= 0x180D or o == 0x180F


def is_invisible(ch: str) -> bool:
    if ch in _KEEP:
        return False
    return unicodedata.category(ch) in _BAD_CATS or _is_vs(ord(ch))


def _scan(text: str):
    """Yield (char, hidden). A single emoji selector directly after a visible non-ASCII char is allowed."""
    prev = ""
    prev_hidden = True
    for ch in text:
        hidden = is_invisible(ch)
        if hidden and ch in _VS_KEEP and prev and not prev.isascii() and not prev_hidden:
            hidden = False
        yield ch, hidden
        prev, prev_hidden = ch, hidden or ch in _VS_KEEP


def strip(text: object) -> str:
    return "".join(ch for ch, hidden in _scan("" if text is None else str(text)) if not hidden)


def escape(text: object, fmt: str = "<U+{:04X}>") -> str:
    return "".join(fmt.format(ord(ch)) if hidden else ch for ch, hidden in _scan("" if text is None else str(text)))


def has_invisible(text: object) -> bool:
    return any(h for _c, h in _scan("" if text is None else str(text)))


def decode_smuggled(text: object) -> str:
    """ASCII encoded in the TAG block (U+E0020-E007E), or ''. For warnings and tests."""
    return "".join(chr(ord(c) - 0xE0000) for c in str(text) if 0xE0020 <= ord(c) <= 0xE007E)
