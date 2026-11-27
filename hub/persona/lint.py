"""Banned / avoid phrase lists for IRIS's own words (human-voice design 5.3).

Used by tests on the canned strings and by the eval on model output. Pure regexes, no I/O.
Groups: G generic asks, C closers, R reassurance/corporate, S stiff (canned only), J jargon (speech forms).
"""
from __future__ import annotations

import re

GROUPS: dict[str, tuple[str, ...]] = {
    "G": (r"what would you like me to do", r"how can i (?:help|assist)", r"what do you need(?: me to do)?\?",
          r"is there anything", r"want me to try again", r"would you like me to", r"do you want me to"),
    "C": (r"let me know if", r"anything else", r"feel free to", r"don'?t hesitate", r"happy to help",
          r"hope (?:this|that) helps", r"i'?m here (?:if|to help|whenever)", r"does that help"),
    "R": (r"tripped me up", r"i'?m unable to", r"i am unable to", r"(?:outside|beyond|not within) my capabilities",
          r"as an ai", r"i apologi[sz]e", r"apologies", r"great question", r"^certainly", r"^absolutely",
          r"rest assured", r"no worries", r"please note", r"^i understand", r"i'?d be happy to"),
    "S": (r"\bI am\b", r"\bdid not\b", r"\bcould not\b", r"\bcannot\b", r"\bdo not\b", r"\bis not\b",
          r"\bwas not\b", r"there is nothing", r"^good (?:morning|afternoon|evening)\.$"),
    "J": (r"_API_KEY", r"\.env\b", r"hub/", r"\.py\b", r"https?://", r"[A-Z][a-z]+Error\b", r"Exception\b",
          r"exit code", r"stderr", r"step limit", r"\bepisodes?\b"),
}
_FLAGS = {"G": re.I, "C": re.I, "R": re.I, "S": 0, "J": 0}
_COMPILED = {g: [re.compile(p, _FLAGS[g] | (re.M if p.startswith("^") else 0)) for p in ps]
             for g, ps in GROUPS.items()}


def hits(text: str, groups: str = "GCR") -> list[tuple[str, str]]:
    """[(group, pattern)] for every banned pattern in ``groups`` that matches ``text``."""
    out = []
    for g in groups:
        for rx in _COMPILED[g]:
            if rx.search(text or ""):
                out.append((g, rx.pattern))
    return out


def question_count(text: str) -> int:
    """Sentences ending in '?' (the 'asks' metric)."""
    return len(re.findall(r"\?(?=\s|$|[\"')\]])", text or ""))
