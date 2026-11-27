"""VO-03: end-of-utterance hints. Pure functions, no audio, no model.

A transcript that stops on a trailing conjunction, preposition, article, comma or an unfinished number
("set a timer for", "turn on the lights and", "it costs two hundred") usually means the speaker paused
mid-clause, not that they are done. The pipeline uses :func:`ends_mid_clause` to grant a short, bounded
extra wait for more speech (see ``Pipeline._maybe_extend``); :func:`extension_frames` does the bounding.
"""
from __future__ import annotations

import re
from typing import Iterable

# Hard ceiling on the total trailing-silence wait (normal cutoff + extension), whatever the config says.
HARD_CAP_MS = 3000
VAD_FRAME_MS = 30

DEFAULT_WORDS: tuple[str, ...] = (
    # conjunctions
    "and", "but", "or", "so", "because", "although", "though", "while", "if", "unless", "then", "than", "plus",
    # prepositions / particles that need an object
    "to", "of", "for", "with", "in", "on", "at", "by", "from", "into", "about", "after", "before", "until",
    "around", "between", "over", "under", "through", "without", "like", "as",
    # articles / determiners / possessives
    "a", "an", "the", "my", "your", "his", "her", "its", "our", "their", "this", "that", "these", "those",
    "some", "any", "each", "every",
    # relative words and fillers
    "which", "who", "whose", "where", "when", "what", "whether", "um", "uh", "er", "hmm",
    # unfinished numbers
    "hundred", "thousand", "million", "billion", "point", "dot", "negative", "minus",
)

_TERMINAL = re.compile(r"[.!?]['\")\]]*$")
_TRAIL_OPEN = re.compile(r"(?:,|;|:|-|–|—|\.\.\.|…)['\")\]]*$")
_LAST_WORD = re.compile(r"([A-Za-z']+)\W*$")


def ends_mid_clause(text: str, words: Iterable[str] | None = None) -> bool:
    """True if ``text`` looks like it stopped mid-clause. ``words`` replaces :data:`DEFAULT_WORDS` when given."""
    t = (text or "").strip()
    if not t:
        return False
    if _TRAIL_OPEN.search(t):
        return True
    if _TERMINAL.search(t):
        return False
    m = _LAST_WORD.search(t)
    if not m:
        return False
    wordset = {str(w).strip().lower() for w in (DEFAULT_WORDS if words is None else words) if str(w).strip()}
    return m.group(1).lower() in wordset


def extension_frames(tail_ms: int, extend_ms: int, cap_ms: int, frame_ms: int = VAD_FRAME_MS) -> int:
    """Extra VAD frames to wait: ``extend_ms``, but never beyond ``cap_ms`` of total trailing silence.

    ``tail_ms`` is the silence already waited. Returns 0 when disabled, or when the cap is already reached
    (the user already stopped for the long timeout).
    """
    cap = min(int(cap_ms), HARD_CAP_MS)
    room = cap - max(0, int(tail_ms))
    allowed = min(int(extend_ms), room)
    return max(0, allowed) // frame_ms
