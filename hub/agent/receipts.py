"""R3-07 memory receipts: "how do you know that?", "forget that", "that's outdated". Pure and deterministic.

The facts used by the previous answer come from ``memory.turn_facts``; the caller passes them in (and an ``archive``
callable), so this module does no I/O. Fact text is user/tool-derived and may be hostile or secret-looking, so it
reaches speech only through a strict allow-pattern and the secret redactor; anything else is said as "something you
told me". Phrase matching is whole-utterance only, so "forget that I have a car" still goes to the memory tool.
"""
from __future__ import annotations

import re
from datetime import datetime

from hub.persona import lines

INTENTS = ("how_do_you_know", "forget_that", "thats_outdated")
MAX_LISTED = 3

_MAX_CHARS = 60
_MAX_WORDS = 8
_FILLER = re.compile(r"^(?:(?:hey|ok|okay|um|uh|well|so|and)\s+)*(?:iris\s+)?(?:please\s+)?")
_WORDNUM = {"one": 1, "first": 1, "1": 1, "two": 2, "second": 2, "2": 2, "three": 3, "third": 3, "3": 3}
_N = "one|two|three|first|second|third|[123]"
_PICK = rf"(?:(?:number|no|num) (?P<n1>{_N})|(?:the )?(?P<n2>{_N}) (?:one|fact))"
_PATTERNS: tuple[tuple[str, re.Pattern], ...] = tuple((n, re.compile(p)) for n, p in (
    ("how_do_you_know", r"how (?:do|did) you know(?: that| this| it)?|where did you (?:get|hear|learn) that"
                        r"|what (?:do|did) you (?:know|remember) about that|how come you know that"),
    # Only "forget": bare "delete/remove/drop it|that" and "forget it" (never mind) belong to tools and chat.
    ("forget_that", rf"forget (?:that|this)(?: one)?|forget {_PICK}"),
    ("thats_outdated", rf"(?:that|that is|thats|it|its) (?:is |was )?(?:outdated|out of date|old news|not true anymore|"
                       rf"no longer true|not true any more)|{_PICK} (?:is |was )?(?:outdated|out of date|wrong now)"),
))


def _normalize(text: str) -> str:
    t = text.lower().replace("’", "'")
    t = re.sub(r"[^a-z0-9' ]+", " ", t).replace("'", "")
    t = re.sub(r"\s+", " ", t).strip()
    for _ in range(2):
        t = _FILLER.sub("", t).strip()
    return t


def match(text: str | None) -> tuple[str, int | None] | None:
    """``(intent, picked_number_or_None)`` for a WHOLE-utterance receipt phrase, else None."""
    if not text or len(text) > _MAX_CHARS + 24:
        return None
    t = _normalize(text)
    if not t or len(t) > _MAX_CHARS or len(t.split()) > _MAX_WORDS:
        return None
    for name, pat in _PATTERNS:
        m = pat.fullmatch(t)
        if m:
            g = m.groupdict()
            raw = g.get("n1") or g.get("n2") or ""
            return name, _WORDNUM.get(raw) if raw else None
    return None


# ------------------------------------------------------------------------------------------------ rendering
_SAFE_TEXT = re.compile(r"[A-Za-z][A-Za-z0-9 ,.'-]{0,89}")
_SAFE_DEVICE = re.compile(r"[A-Za-z0-9 _.-]{1,30}")
_FALLBACK = "something you told me"
NONE_USED = lines.variants("receipt.none")[0].text
NOTHING_TO_FORGET = lines.variants("receipt.nothing_to_drop")[0].text


def _speakable(content) -> str:
    """Fact text only if it is plain prose and carries no secret/URL/markup; else a neutral phrase."""
    if not isinstance(content, str):
        return _FALLBACK
    c = " ".join(content.split())
    if not _SAFE_TEXT.fullmatch(c) or re.search(r"\d{5,}|https?|www\.|@", c, re.I):
        return _FALLBACK
    try:
        from hub import logs
        if logs.redact(c) != c:
            return _FALLBACK
    except Exception:  # noqa: BLE001 - cannot verify: do not speak it
        return _FALLBACK
    try:
        from hub import memory_quality as mq
        if mq.suspect_reason(c) is not None:
            return _FALLBACK
    except Exception:  # noqa: BLE001
        return _FALLBACK
    return c


def _ordinal(n: int) -> str:
    suf = "th" if 10 <= n % 100 <= 20 else {1: "st", 2: "nd", 3: "rd"}.get(n % 10, "th")
    return f"{n}{suf}"


def _date(iso) -> str | None:
    try:
        d = datetime.fromisoformat(str(iso).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    return f"{d.strftime('%B')} {_ordinal(d.day)}"


def _provenance(f: dict) -> str:
    when = _date(f.get("turn_at") or f.get("created_at"))
    dev = f.get("device")
    where = f", on {dev}" if isinstance(dev, str) and _SAFE_DEVICE.fullmatch(dev) else ""
    on = f" on {when}" if when else ""
    src = f.get("source")
    if src in ("user_said", "user_confirmed"):
        return f"You told me{on}{where}"
    if src == "inferred":
        return f"I picked that up{on}{where}"
    return f"I have that saved{on}{where}"


def _listing(facts: list[dict]) -> str:
    return " ".join(f"{i}, {_speakable(f.get('content'))}." for i, f in enumerate(facts[:MAX_LISTED], 1))


def receipt(facts: list[dict]) -> str:
    """The "how do you know that?" answer. Says "had in mind", never "this is why"."""
    facts = facts[:MAX_LISTED]
    if not facts:
        return NONE_USED
    if len(facts) == 1:
        return lines.pick("receipt.one", fact=_speakable(facts[0].get("content")), provenance=_provenance(facts[0]))
    return lines.pick("receipt.many", n=len(facts), listing=_listing(facts))


def _drop(intent: str, facts: list[dict], pick: int | None, archive, delete=None) -> str | None:
    if not facts:
        return None  # nothing was used: let the normal memory path / model handle the phrase
    facts = facts[:MAX_LISTED]
    if pick is None and len(facts) > 1:
        return lines.pick("which_one", listing=_listing(facts))
    if pick is not None and not 1 <= pick <= len(facts):
        return f"I only had {len(facts)} {'thing' if len(facts) == 1 else 'things'} in mind."
    f = facts[(pick or 1) - 1]
    erase = intent == "forget_that" and delete is not None  # "forgotten" is only said for a real hard delete
    try:
        ok = bool((delete if erase else archive)(f["id"]))
    except Exception:  # noqa: BLE001 - say so rather than claim it worked
        ok = False
    if not ok:
        return lines.pick("receipt.write_failed")
    what = _speakable(f.get("content"))
    if erase:
        return f"Okay, I've forgotten that: {what}." if what != _FALLBACK else "Okay, I've forgotten it."
    note = " It's archived, not erased, and I won't use it."
    why = " as outdated" if intent == "thats_outdated" else ""
    if what == _FALLBACK:
        return f"Okay, I've archived it{why}.{note}"
    return f"Okay, I've archived that{why}: {what}.{note}"


def answer(intent: str, pick: int | None, facts: list[dict], archive, delete=None) -> str | None:
    """Spoken text for a receipt intent, or None when the phrase should fall through to the normal path.
    ``delete(fact_id) -> bool`` (hard delete, used by "forget that") and ``archive(fact_id) -> bool`` ("outdated")
    are only called for a single, unambiguous fact."""
    if intent == "how_do_you_know":
        return receipt(facts)
    if intent in ("forget_that", "thats_outdated"):
        return _drop(intent, facts, pick, archive, delete)
    return None
