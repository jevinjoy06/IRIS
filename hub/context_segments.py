"""R3-12 topic segments: which turns of the one shared thread the MODEL should see.

The UI thread stays one thread. This module only decides which earlier turns are replayed into the model context:
the turns of the *current* segment, plus a one-line stub per earlier segment ("Earlier: Vivado build failure
(2 turns)"). Pure and deterministic; no I/O, no model. Opt in with ``IRIS_CONTEXT_SEGMENTS=1`` (see ``enabled``).

A new segment starts at a user turn when, in this order:

1. an explicit "new topic" phrase, which always splits; else
2. the turn is *anaphoric* ("it", "that", "also", "and ..." as an opener): never a split (a false split loses
   context, so the anaphor check runs before every other rule); else
3. the gap since the previous turn is more than ``GAP_S`` (15 min); or
4. the device differs from the previous user turn (a device switch with a non-anaphoric opener); or
5. optionally, an injected embedder says the turn's cosine to the segment centroid is below ``COSINE_MIN``.

"Go back to X", or an anaphoric turn whose content words match an earlier segment better than the current one,
re-includes that earlier segment. Stubs carry only a few words of the owner's own earlier text, control characters
stripped. Any internal error keeps every turn (fail toward context).
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Callable, Sequence

GAP_S = 15 * 60
COSINE_MIN = 0.35
STUB_WORDS = 8
MAX_STUBS = 6

_ANAPHORS = frozenset({"it", "its", "that", "this", "those", "these", "them", "they", "he", "she", "also", "and",
                       "too", "then", "so", "but", "same", "still"})
_PRONOUNS = frozenset({"it", "its", "that", "this", "those", "these", "them", "they", "he", "she"})
_ANAPHOR_PHRASES = re.compile(r"^(?:what|how) about\b")
_NEW_TOPIC = re.compile(
    r"\b(?:new topic|different topic|change (?:of )?(?:the )?subject|something (?:else|different|unrelated)"
    r"|unrelated question|let'?s talk about something else)\b", re.I)
_GO_BACK = re.compile(
    r"\b(?:go|going|get|getting|come|coming)\s+back\s+to\s+(?:the\s+|that\s+|my\s+)?(?P<x>[^.?!]{2,60})"
    r"|\bback to (?:the\s+|that\s+|my\s+)?(?P<y>[^.?!]{2,60})"
    r"|\bremember (?:the\s+|that\s+|my\s+)?(?P<z>[^.?!]{2,60}?) (?:thing|from earlier|we (?:talked|discussed))", re.I)
_WORD = re.compile(r"[a-z0-9]{3,}")
_STOP = frozenset("the and for with that this from have what about thing stuff back earlier then your you are was were "
                  "into onto over please can could would should just like want need tell".split())
_CTRL = re.compile(r"[\x00-\x1f\x7f-\x9f]+")


def enabled(env: dict | None = None) -> bool:
    """Off unless ``IRIS_CONTEXT_SEGMENTS`` is truthy (flip on once the conversation eval has been re-run)."""
    raw = (env if env is not None else os.environ).get("IRIS_CONTEXT_SEGMENTS", "0")
    return str(raw).strip().lower() in ("1", "true", "on", "yes")


def _ts(v) -> float | None:
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        return float(v)
    if isinstance(v, str):
        try:
            d = datetime.fromisoformat(v.replace("Z", "+00:00"))
        except ValueError:
            return None
        return (d if d.tzinfo else d.replace(tzinfo=timezone.utc)).timestamp()
    return None


def is_anaphoric(text: str) -> bool:
    """An opener that leans on the previous turn: starts with a connective/pronoun, or has a pronoun in its
    first three words ("is it going to rain" counts, which is the safe direction: no split)."""
    words = re.findall(r"[a-z']+", (text or "").lower())
    if not words:
        return False
    if words[0] in _ANAPHORS or _ANAPHOR_PHRASES.match(" ".join(words[:2])):
        return True
    return any(w in _PRONOUNS for w in words[:3])


def _content_words(text: str) -> set[str]:
    return {w for w in _WORD.findall((text or "").lower()) if w not in _STOP}


@dataclass
class Segment:
    idxs: list[int] = field(default_factory=list)


@dataclass
class Selection:
    keep: list[int]                  # indices (into the input turns) to replay, ascending
    stubs: list[str]                 # one line per earlier segment that is NOT replayed
    split: str | None = None         # why the new turn starts a new segment (None: it continues the current one)
    reincluded: bool = False


def _cosine(a: Sequence[float], b: Sequence[float]) -> float:
    num = sum(x * y for x, y in zip(a, b))
    da = sum(x * x for x in a) ** 0.5
    db = sum(y * y for y in b) ** 0.5
    return num / (da * db) if da and db else 0.0


def _boundary(prev_at, prev_dev, at, dev, text) -> str | None:
    """Deterministic boundary reason for a user turn that follows an earlier turn, or None."""
    if _NEW_TOPIC.search(text or ""):
        return "new_topic_phrase"
    if is_anaphoric(text):
        return None
    if prev_at is not None and at is not None and at - prev_at > GAP_S:
        return "gap"
    if prev_dev and dev and prev_dev != dev:
        return "device_switch"
    return None


def _semantic_boundary(turns, seg: Segment, text: str, embed) -> str | None:
    try:
        vecs = [embed(turns[i].get("content", "")) for i in seg.idxs]
        centroid = [sum(c) / len(vecs) for c in zip(*vecs)]
        return "semantic" if _cosine(embed(text), centroid) < COSINE_MIN else None
    except Exception:  # noqa: BLE001 - an embedder fault must never split
        return None


def _split_turns(turns: Sequence[dict], embed) -> list[Segment]:
    segs: list[Segment] = []
    prev_at = None
    prev_dev = None
    for i, t in enumerate(turns):
        at = _ts(t.get("at"))
        if t.get("role") == "user":
            text = t.get("content", "")
            why = _boundary(prev_at, prev_dev, at, t.get("device"), text) if segs else None
            if why is None and segs and embed is not None and not is_anaphoric(text):
                why = _semantic_boundary(turns, segs[-1], text, embed)
            if not segs or why:
                segs.append(Segment())
            prev_dev = t.get("device") or prev_dev
        if not segs:
            segs.append(Segment())
        segs[-1].idxs.append(i)
        prev_at = at if at is not None else prev_at
    return segs


def _stub(turns: Sequence[dict], seg: Segment) -> str:
    first = next((turns[i].get("content", "") for i in seg.idxs if turns[i].get("role") == "user"), "")
    topic = " ".join(_CTRL.sub(" ", first).split()[:STUB_WORDS]) or "an earlier topic"
    n = sum(1 for i in seg.idxs if turns[i].get("role") == "user")
    return f"Earlier: {topic} ({n} turn{'s' if n != 1 else ''})"


def _words_of(turns, seg: Segment) -> set[str]:
    out: set[str] = set()
    for i in seg.idxs:
        out |= _content_words(turns[i].get("content", ""))
    return out


def _wants_earlier(text: str, turns, earlier: list[Segment], current: Segment | None) -> Segment | None:
    """The earlier segment "go back to X" or an anaphor points at, if it matches clearly better than the current."""
    m = _GO_BACK.search(text or "")
    if m:
        want = _content_words(next((g for g in m.groups() if g), ""))
        best = max(earlier, key=lambda s: len(want & _words_of(turns, s)), default=None)
        return best if best is not None and want & _words_of(turns, best) else None
    if is_anaphoric(text):
        mine = _content_words(text)
        cur = _words_of(turns, current) if current is not None else set()
        best = max(earlier, key=lambda s: len(mine & _words_of(turns, s)), default=None)
        if best is not None and len(mine & _words_of(turns, best)) > len(mine & cur):
            return best
    return None


def select(turns: Sequence[dict], new_text: str, *, at=None, device: str | None = None,
           embed: Callable[[str], Sequence[float]] | None = None) -> Selection:
    """Pick the turns to replay for a new user turn. ``turns``: dicts with role, content, at, device (oldest first)."""
    all_idx = list(range(len(turns)))
    try:
        if not turns:
            return Selection(keep=[], stubs=[])
        segs = _split_turns(turns, embed)
        last_dev = next((t.get("device") for t in reversed(turns) if t.get("role") == "user" and t.get("device")), None)
        why = _boundary(_ts(turns[-1].get("at")), last_dev, _ts(at), device, new_text)
        if why is None and embed is not None and not is_anaphoric(new_text):
            why = _semantic_boundary(turns, segs[-1], new_text, embed)
        current = None if why else segs[-1]
        earlier = segs if why else segs[:-1]
        back = _wants_earlier(new_text, turns, earlier, current) if earlier else None
        if not why and not back and len(segs) == 1:
            return Selection(keep=all_idx, stubs=[])
        keep_segs = ([back] if back else []) + ([current] if current else [])
        keep = sorted({i for s in keep_segs for i in s.idxs})
        stubs = [_stub(turns, s) for s in earlier if s is not back][-MAX_STUBS:]
        return Selection(keep=keep, stubs=stubs, split=why, reincluded=back is not None)
    except Exception:  # noqa: BLE001 - never lose context because of a bug here
        return Selection(keep=all_idx, stubs=[])
