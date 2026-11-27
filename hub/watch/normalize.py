"""Text normalisation, hashing, diffing and deterministic conditions (pure, no I/O)."""
from __future__ import annotations

import difflib
import hashlib
import re
import unicodedata

MAX_TEXT = 64 * 1024
MAX_DIFF_LINES = 200
MAX_DIFF_BYTES = 8 * 1024
EXCERPT_CHARS = 160

# lines that change on every load and would make a page look "changed" forever
_NOISE = [
    re.compile(r"^\W*\d{1,2}:\d{2}(:\d{2})?\s*([ap]\.?m\.?)?\W*$", re.I),                    # a bare clock time
    re.compile(r"^\W*(updated|last updated|posted|refreshed)?\W*\d+\s*(second|minute|hour|day)s?\s+ago\W*$", re.I),
    re.compile(r"^\W*(just now|a moment ago|yesterday)\W*$", re.I),
]
_CACHE_BUSTER = re.compile(r"([?&])(_|v|ver|t|ts|cb|cachebust|nocache|rand)=[\w.-]+", re.I)
_NUMBER = re.compile(r"[-+]?\d[\d,]*(\.\d+)?")
_CTRL = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f‪-‮⁦-⁩​-‏﻿]")


def normalize(text: str) -> str:
    """NFKC, control/bidi chars removed, whitespace collapsed per line, empty and noise lines dropped. Idempotent."""
    out: list[str] = []
    for line in unicodedata.normalize("NFKC", str(text or "")).splitlines():
        line = _CACHE_BUSTER.sub("", _CTRL.sub("", line))
        line = " ".join(line.split())
        if line and not any(p.match(line) for p in _NOISE):
            out.append(line)
    return "\n".join(out)[:MAX_TEXT]


def sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()


def diff_lines(old: str, new: str) -> tuple[int, int, str, str]:
    """(added, removed, unified diff capped at 200 lines / 8 KB, 160-char excerpt: first added else removed line)."""
    a, b = old.splitlines(), new.splitlines()
    added = removed = 0
    body: list[str] = []
    first_add = first_rm = ""
    for ln in difflib.unified_diff(a, b, lineterm="", n=0):
        if ln.startswith(("---", "+++", "@@")):
            continue
        if ln.startswith("+"):
            added += 1
            first_add = first_add or ln[1:]
        elif ln.startswith("-"):
            removed += 1
            first_rm = first_rm or ln[1:]
        body.append(ln)
    diff = "\n".join(body[:MAX_DIFF_LINES])
    diff = diff.encode("utf-8", "replace")[:MAX_DIFF_BYTES].decode("utf-8", "ignore")
    return added, removed, diff, (first_add or first_rm)[:EXCERPT_CHARS]


def first_number(text: str) -> float | None:
    m = _NUMBER.search(text or "")
    if not m:
        return None
    try:
        return float(m.group(0).replace(",", ""))
    except ValueError:
        return None


def evaluate(cond: dict, text: str, *, changed: bool, new_count: int = 0) -> tuple[bool, float | None]:
    """(condition met now, the number used). Deterministic; never calls a model."""
    t = (cond or {}).get("type", "any_change")
    v = (cond or {}).get("value")
    if t == "any_change":
        return changed, None
    if t in ("new_items", "new_files"):
        return new_count > 0, None
    if t == "contains":
        return str(v).lower() in (text or "").lower(), None
    if t == "not_contains":
        return str(v).lower() not in (text or "").lower(), None
    if t in ("number_below", "number_above"):
        n = first_number(text)
        if n is None:
            return False, None
        try:
            lim = float(v)
        except (TypeError, ValueError):
            return False, n
        return (n < lim if t == "number_below" else n > lim), n
    return False, None
