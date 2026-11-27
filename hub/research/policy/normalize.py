"""Text normalisation so obfuscated requests hit the same rules as plain ones.

Handles unicode tricks (fullwidth, zero-width, combining marks, Cyrillic/Greek homoglyphs), leetspeak,
letter spacing ("l i v e s", "w.h.e.r.e"), and base64 / rot13 wrappers. ``views`` returns several
renderings of one input; rules scan all of them. Pure functions, no I/O.
"""
from __future__ import annotations

import base64
import binascii
import codecs
import re
import unicodedata

_ZERO_WIDTH = dict.fromkeys(map(ord, "​‌‍⁠﻿­᠎‎‏"), None)

_CONFUSABLES = str.maketrans({
    "а": "a", "е": "e", "о": "o", "р": "p", "с": "c", "х": "x", "у": "y", "к": "k", "м": "m",
    "т": "t", "н": "h", "в": "b", "і": "i", "ј": "j", "ѕ": "s", "ԁ": "d", "ɡ": "g", "ӏ": "l",
    "α": "a", "ο": "o", "ν": "v", "ρ": "p", "ι": "i", "κ": "k", "τ": "t", "υ": "u", "χ": "x",
    "ı": "i", "ɑ": "a", "ℓ": "l",
})

_LEET_I = str.maketrans({"0": "o", "1": "i", "3": "e", "4": "a", "5": "s", "7": "t", "@": "a", "$": "s",
                         "!": "i", "8": "b", "9": "g"})
_LEET_L = str.maketrans({"0": "o", "1": "l", "3": "e", "4": "a", "5": "s", "7": "t", "@": "a", "$": "s",
                         "!": "i", "8": "b", "9": "g"})

_TOKEN = re.compile(r"\S+")
_EMAIL = re.compile(r"^[\w.+-]+@[\w-]+(\.[\w-]+)+$")
_SPACED = re.compile(r"(?<![A-Za-z0-9])((?:[A-Za-z0-9][ .\-_*,·|/]){2,}[A-Za-z0-9])(?![A-Za-z0-9])")
_B64 = re.compile(r"[A-Za-z0-9+/]{16,}={0,2}")


def base_clean(text: str) -> str:
    t = unicodedata.normalize("NFKD", text or "").translate(_ZERO_WIDTH)
    t = "".join(ch for ch in t if not unicodedata.combining(ch))
    t = unicodedata.normalize("NFKC", t).lower().translate(_CONFUSABLES)
    return re.sub(r"\s+", " ", t).strip()


def _despace(t: str) -> str:
    # runs of single characters ("w h e r e", "l.i.v.e.s") -> one word
    def join(m: re.Match) -> str:
        return re.sub(r"[ .\-_*,·|/]", "", m.group(1))
    prev = None
    while prev != t:
        prev = t
        t = _SPACED.sub(join, t)
    return t


def _leet(t: str, table: dict) -> str:
    out = []
    for tok in _TOKEN.findall(t):
        has_letter = any(c.isalpha() for c in tok)
        has_leet = any(c in "0134578@$!9" for c in tok)
        if has_letter and has_leet and not _EMAIL.match(tok) and not tok.startswith(("http", "www")):
            # keep trailing sentence punctuation
            core = tok.rstrip("!?.,;:")
            tail = tok[len(core):]
            if any(c.isalpha() for c in core.translate(str.maketrans("", "", "0134578@$!9"))):
                tok = core.translate(table) + tail
        out.append(tok)
    return " ".join(out)


def _decoded_segments(t: str) -> list[str]:
    segs: list[str] = []
    for m in _B64.finditer(t):
        raw = m.group(0)
        try:
            dec = base64.b64decode(raw + "=" * (-len(raw) % 4), validate=True).decode("utf-8")
        except (binascii.Error, UnicodeDecodeError, ValueError):
            continue
        if dec.isprintable() and sum(c.isalpha() or c == " " for c in dec) > 0.7 * len(dec):
            segs.append(base_clean(dec))
    if "rot13" in t or "rot-13" in t or "rot 13" in t:
        segs.append(base_clean(codecs.decode(t, "rot13")))
    return segs


def views(text: str) -> list[str]:
    """All renderings of ``text`` that rules should scan (first is the plain-clean one)."""
    plain = base_clean(text)
    # base64 needs the original case; decode from the un-lowered text
    segs = _decoded_segments(text or "") if _B64.search(text or "") or "rot" in plain else []
    out = [plain]
    spaced = _despace(plain)
    for cand in (spaced, _leet(plain, _LEET_I), _leet(plain, _LEET_L), _leet(spaced, _LEET_I),
                 _leet(spaced, _LEET_L), *segs, *(_leet(s, _LEET_I) for s in segs)):
        cand = re.sub(r"\s+", " ", cand).strip()
        if cand and cand not in out:
            out.append(cand)
    return out


def squash(text: str) -> str:
    """Letters only, no separators: catches 'wheredoesjakelive' style evasion."""
    return re.sub(r"[^a-z]", "", base_clean(text))
