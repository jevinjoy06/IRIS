"""NF-04 voice quiz: a small state machine over due cards. No LLM anywhere: grades are matched from words.

Loop: ``start`` -> prompt (state ``asking``) -> ``step(owner_answer)`` reveals the card's back (state ``grading``)
-> ``step("good")`` applies FSRS, asks the next card ... until the queue or the time budget runs out.
"stop" / "that's enough" ends the quiz from either state; cards not yet graded are left untouched.
A card graded "again" is re-queued once at the end so it is retried in the same sitting.
One quiz at a time, held in memory (a hub restart ends it; nothing is lost, grades are saved as they are given).
"""
from __future__ import annotations

import re
import time

from hub.study import cards

STOP_EXACT = frozenset({"stop", "quit", "end", "done", "enough", "end quiz", "stop quiz", "quit quiz",
                        "that's enough", "thats enough", "i'm done", "im done"})
_GRADE_PATTERNS: tuple[tuple[int, re.Pattern], ...] = (
    (cards.AGAIN, re.compile(r"\b(again|wrong|incorrect|missed|forgot|forgotten|no idea|don'?t know|didn'?t know|"
                             r"not good|not right|not correct|nope)\b")),
    (cards.HARD, re.compile(r"\b(hard|difficult|struggled|barely|tough)\b")),
    (cards.EASY, re.compile(r"\b(easy|trivial|effortless|too easy)\b")),
    (cards.GOOD, re.compile(r"\b(good|right|correct|got it|yes|yep|ok|okay|fine|nailed it)\b")),
)
_NAMES = {cards.AGAIN: "again", cards.HARD: "hard", cards.GOOD: "good", cards.EASY: "easy"}


def parse_grade(text: object) -> int | None:
    """1-4 for again/hard/good/easy, or None when the words are missing or ambiguous (never guessed)."""
    t = " ".join(str(text or "").lower().replace("’", "'").split())
    if not t:
        return None
    hits = {rating for rating, pat in _GRADE_PATTERNS if pat.search(t)}
    if cards.AGAIN in hits:          # "not good" matches both again and good: the negation wins
        hits.discard(cards.GOOD)
    return hits.pop() if len(hits) == 1 else None


def is_stop(text: object) -> bool:
    """Only a bare stop phrase counts, so an answer like "stop codon" is never mistaken for quitting."""
    t = re.sub(r"[^a-z' ]", "", str(text or "").lower().replace("’", "'"))
    t = " ".join(w for w in t.split() if w not in ("please", "the", "now"))
    return t in STOP_EXACT


_ACTIVE: dict | None = None


def active() -> bool:
    return _ACTIVE is not None


def reset() -> None:
    global _ACTIVE
    _ACTIVE = None


def _present(card: dict, note: str = "") -> dict:
    s = _ACTIVE
    return {"ok": True, "state": "asking", "say": (note + " " if note else "") + card["front"],
            "card_id": card["id"], "remaining": len(s["queue"]) + 1}


def _finish(reason: str) -> dict:
    global _ACTIVE
    s, _ACTIVE = _ACTIVE, None
    counts = s["counts"] if s else {}
    n = sum(counts.values())
    return {"ok": True, "state": "done", "reason": reason, "reviewed": n, "grades": counts,
            "say": f"Quiz finished. You reviewed {n} card{'s' if n != 1 else ''}."}


def start(deck: str | None = None, minutes: object = 10, *, limit: int = 30, now: float | None = None) -> dict:
    global _ACTIVE
    now = time.time() if now is None else now
    if _ACTIVE is not None:
        return {"ok": False, "error": "a quiz is already running; say stop to end it"}
    if isinstance(minutes, bool) or not isinstance(minutes, (int, float)) or not 1 <= minutes <= 120:
        return {"ok": False, "error": "minutes must be between 1 and 120"}
    queue = cards.due_cards(deck, now, limit=limit)
    if not queue:
        return {"ok": False, "error": "no cards are due" + (f" in {deck}" if deck else "")
                + "; import some with cards_import or approve drafts"}
    first, rest = queue[0], queue[1:]
    _ACTIVE = {"deck": deck, "queue": rest, "current": first, "state": "asking", "deadline": now + minutes * 60,
               "counts": {}, "retried": set()}
    return _present(first, f"Quiz of {len(queue)} cards.")


def step(text: object, *, now: float | None = None) -> dict:
    s = _ACTIVE
    if s is None:
        return {"ok": False, "error": "no quiz is running"}
    now = time.time() if now is None else now
    if is_stop(text):
        return _finish("stopped")
    card = s["current"]
    if s["state"] == "asking":
        s["state"] = "grading"
        return {"ok": True, "state": "grading", "card_id": card["id"], "answer": card["back"],
                "say": f"The answer: {card['back']}. How did you do: again, hard, good, or easy?"}
    rating = parse_grade(text)
    if rating is None:
        return {"ok": True, "state": "grading", "card_id": card["id"],
                "say": "Say again, hard, good, or easy."}
    cards.review(card["id"], rating, now)
    name = _NAMES[rating]
    s["counts"][name] = s["counts"].get(name, 0) + 1
    if rating == cards.AGAIN and card["id"] not in s["retried"]:
        s["retried"].add(card["id"])
        s["queue"].append(cards.get(card["id"]))
    if now >= s["deadline"]:
        return _finish("time")
    if not s["queue"]:
        return _finish("complete")
    s["current"], s["state"] = s["queue"].pop(0), "asking"
    return _present(s["current"])
