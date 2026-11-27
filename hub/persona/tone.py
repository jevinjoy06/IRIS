"""Two deterministic backstops on the final answer text (human-voice design 4.3).

``trim_closer`` removes ONE trailing generic closer ("Let me know if...", "Anything else?") when other content remains.
``generic_question_guard`` replaces an answer that is ONLY a generic question ("What would you like me to do?").
Pure string functions: they never change tools, risk, taint or approvals.
"""
from __future__ import annotations

import re

from hub.persona import lines

_CLOSER = re.compile(
    r"^(?:let me know if\b.*|(?:is there )?anything else(?: (?:i can|you need|you'd like|for you|today|to)\b.*)?|is there anything (?:else )?(?:i can|you need|you'd like)\b.*|"
    r"hope (?:this|that) helps\b.*|does that help\b.*|(?:do you )?want me to do anything else\b.*|"
    r"feel free to\b.*|don'?t hesitate to\b.*|i'?m (?:here|happy) (?:if|to help|whenever)\b.*|happy to help\b.*)$",
    re.I)
_GENERIC_Q = re.compile(
    r"^\W*(?:what (?:would|can|do) you (?:like|want|need)(?: me)?(?: to do)?|how can i (?:help|assist)(?: you)?(?: today)?|"
    r"what do you need(?: me to do)?|what can i do(?: for you)?|how may i (?:help|assist)(?: you)?)\s*\?\W*$", re.I)
_SPLIT = re.compile(r"(?<=[.!?])\s+")


def trim_closer(answer: str, *, protect: bool = False) -> str:
    """Drop one trailing generic closer sentence if something else is left. ``protect`` (ask_user, read-backs) skips it."""
    if protect or not answer:
        return answer
    parts = _SPLIT.split(answer.strip())
    if len(parts) < 2:
        return answer
    last = parts[-1].strip().rstrip("?.!").strip()
    if not _CLOSER.match(last):
        return answer
    kept = " ".join(parts[:-1]).strip()
    return kept or answer


def is_generic_question(answer: str) -> bool:
    return bool(_GENERIC_Q.match((answer or "").strip()))


def generic_question_guard(answer: str, steps: list, *, session_id: str | None = None) -> str | None:
    """A replacement when the WHOLE answer is a generic question, else None."""
    if not is_generic_question(answer):
        return None
    if steps and not getattr(steps[-1], "ok", True):
        done = sum(1 for s in steps if getattr(s, "ok", False))
        base = lines.pick("generic.failed", session_id=session_id)
        return f"{base} {done} of {len(steps)} steps went through." if len(steps) > 1 else base
    return lines.pick("generic.lost", session_id=session_id)


# --- filler tails -------------------------------------------------------------------------------------------------
# A sampled model sometimes runs on past its answer with stop-word-like fragments glued on with no space
# ("Sounds rough.Done.Got it.End.Sure."). Real prose never has a sentence end followed at once by a capitalised word,
# and no canned acknowledgement is ever a reply tail, so such a tail is cut. Nothing here ever adds text.
_FILLER_WORDS = frozenset({
    "done", "got it", "end", "sure", "ok", "okay", "sure thing", "noted", "understood", "alright", "right", "yes",
    "yep", "finished", "complete", "over", "no problem", "thanks", "will do", "roger", "cool", "fine"})
_GLUE = re.compile(r"(?<=[a-z0-9)\"'])[.!?](?=[A-Z][a-z])")


def split_glue(prev: str, chunk: str) -> tuple[str, bool]:
    """``(keep, stop)`` for a streamed chunk: when a capitalised word follows a sentence end with no space (across the
    boundary or inside the chunk) only the part up to and including the sentence end is kept and ``stop`` is True."""
    tail = prev[-3:]
    m = _GLUE.search(tail + chunk)
    if m is None:
        return chunk, False
    return (tail + chunk)[len(tail):m.end()], True


def strip_filler_tail(answer: str) -> str:
    """Cut a glued run of canned filler sentences off the end of ``answer`` (the first real sentence is kept)."""
    if not answer:
        return answer
    for m in _GLUE.finditer(answer):
        head, tail = answer[:m.end()], answer[m.end():]
        sentences = [s.strip().rstrip(".!?").strip().lower() for s in re.split(r"(?<=[.!?])", tail) if s.strip()]
        if sentences and all(s in _FILLER_WORDS for s in sentences):
            return head.strip()
    return answer
