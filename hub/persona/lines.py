"""The one table of canned, user-facing lines (human-voice design 2026-11-22, section 4).

``say(key)`` returns a ``Line(text, speech)``. Most keys have ``speech == text``; config-gap lines carry a separate speech
form that never names a setting, file or path. Several variants per key rotate deterministically and never repeat
immediately for the same (session, key). Templates only take counts, tool names from the registry or the owner's own
fact text, never model, tool or web wording (INV: third-party text is never put into a template here).

    lines.say("fail.model", session_id=sid)        -> Line(text=..., speech=...)
    lines.pick("greet.evening", session_id=sid)    -> str
    lines.reset()                                  -> forget rotation state (tests)

Everything here is wording only: no gate, trigger or approval decision reads these strings.
"""
from __future__ import annotations

import threading
import zlib
from collections import OrderedDict
from typing import NamedTuple


class Line(NamedTuple):
    text: str
    speech: str


# A variant is a plain string or a (text, speech) pair.
LINES: dict[str, tuple] = {
    "fail.model": (
        "Something went wrong on my end, so that's not done. Give it another go in a second.",
        "That fell over on my side and didn't get done. Try it again in a moment.",
        "My end broke partway through, so that's not finished. Say it again and I'll have another go.",
    ),
    "fail.stalled": (
        "The model went quiet partway through, so that's not finished. Give it a minute.",
        "The model stopped answering mid-way. That's not done yet; try again in a minute.",
    ),
    "fail.unreachable": (
        "I can't reach the model right now, so I couldn't do that. Give it a minute.",
        "The model isn't answering at the moment. Try again in a minute or two.",
    ),
    "plan.timeout": ("No answer on the plan, so I held off. Nothing's changed.",),
    "plan.cancelled": ("Okay, leaving it. Nothing's changed.", "Fine, I won't. Nothing's changed."),
    "unconfirmed": (
        "I ran it, but nothing came back to show it worked.",
        "It ran, but I've got nothing that shows it actually did anything.",
    ),
    "narrated_fail": ("I couldn't get it to work.",),
    "narrated_fail.empty": ("I tried a few ways and couldn't get it to work.",),
    "declined": ("Left it alone.", "Okay, didn't touch it."),
    "negative.nosearch": (
        "I only looked at folder listings, not inside the files, so I can't say it isn't there. "
        "A proper search would settle it.",
    ),
    "negative.nosearch.failed": ("The search inside the files failed, so I can't say it isn't there.",),
    "negative.partial": ("{note}, so I can't rule it out.",),
    "wrap.time": ("That was taking too long, so I stopped.",),
    "wrap.time.steps": ("That was taking too long, so I stopped. {done} of {n} steps went through.",),
    "wrap.budget": ("That turned into more steps than I get in one go, so I stopped.",),
    "wrap.budget.steps": ("That turned into more steps than I get in one go, so I stopped. {done} of {n} went through.",),
    "wrap.repeat": ("Already got that.",),
    "wrap.other": ("I couldn't finish that.",),
    "generic.failed": ("I couldn't get that done.",),
    "generic.lost": ("I lost the thread on that one. Say it again and I'll get on it.",),
    # No setting, file or env var name in the words IRIS says (text == speech): she can't search yet, and offers to help.
    "web.not_configured.first": ("I can't search the web yet. It still needs connecting, and I can help you set that up.",),
    "web.not_configured.again": (
        "Still no web search here. It isn't connected yet.",
        "No web search yet, same as before.",
        "Web search isn't set up, so I can't look that up.",
    ),
    "ack.thanks": ("Sure thing.", "Anytime.", "You bet.", "No problem.", "Of course."),
    "ack.ok": ("Okay.", "Sure.", "Right.", "Got it.", "Yep."),
    "greet.morning": ("Morning.", "Hey, morning.", "Morning. Ready when you are.", "Morning. What's up?"),
    "greet.afternoon": ("Hey.", "Afternoon.", "Hey, afternoon.", "Hey, what's up?"),
    "greet.evening": ("Hey.", "Evening.", "Hey, evening.", "Hey, what's up?"),
    "greet.night": ("Hey. Late one.", "Hey. Still up?", "Hey.", "Hey, quiet hour."),
    "greet.again": ("Hey again.", "Back again.", "Hey, welcome back.", "Hey, there you are."),
    "receipt.one": ("I went on this: {fact}. {provenance}.",),
    "receipt.many": ("I had {n} things in mind. {listing} If one's off, tell me its number.",),
    "which_one": ("Which one? {listing}",),
    "receipt.none": ("Nothing I know about you went into that.",),
    "receipt.nothing_to_drop": ("Nothing I know about you went into that, so there's nothing to drop.",),
    "receipt.write_failed": ("That didn't save on my end. Try again in a sec.",),
    "undo.none": ("Nothing to undo.",),
    "run.failed": ("{name} didn't run; something broke on my end.",),
    "run.failed.plain": ("{name} didn't run.",),
    "skill.pending": ("The {title} skill needs your OK first, in Settings under Skills. I can do it the normal way meanwhile.",),
    "recap.empty": ("Nothing yet. We've only just started.", "Not much so far. This is the start."),
    "handoff.same": ("You're already on it.",),
    "handoff.sent": ("Sent. Pick it up on the other device.",),
    "progress.default": ("Working on it.", "On it.", "One sec."),
    "digest.batch.title": ("Holding the small stuff for your digest",),
    "digest.batch.body": (
        "That's my quota of approval cards for today, so I'm saving the low-risk ones for your digest. "
        "Anything risky still gets its own card.",
    ),
    "approval.voice": ("That needs your OK. It's on screen.", "Need you to OK that on screen."),
    "why.not_failed": ("That one didn't fail.",),
    "why.asked": ("{tool} can change things, so I check with you first.",),
    "executor.stuck": ("I'm stuck on '{title}': three tries, no progress. A hint would help.",),
    "executor.budget": ("'{title}' is out of budget. Extend it if you want me to keep going.",),
    "executor.chain": ("Automatic triggers started this, not you. Say if it should run.",),
    "gpu.free": ("GPU's free again. Back to normal.",),
    "taskdone.done": ("That task's done.",),
    "taskdone.stopped": ("That task stopped.",),
    "mail.count": ("{n} emails need you.",),
    "loop.followup": ("Any update on this: {text}?", "How did this go: {text}?"),
    "digest.quiet": ("Quiet day. Nothing done on my own, nothing waiting on you.",),
}

# Keys whose variants may end in a question (a greeting, the needed disambiguation, the one config offer, follow-ups).
ALLOW_QUESTION = {"greet.*", "which_one", "loop.followup", "approval.voice"}


def allows_question(key: str) -> bool:
    return key in ALLOW_QUESTION or any(p.endswith(".*") and key.startswith(p[:-1]) for p in ALLOW_QUESTION)


_MAX = 500
_last: "OrderedDict[tuple[str | None, str], int]" = OrderedDict()
_lock = threading.Lock()


class _Safe(dict):
    def __missing__(self, key: str) -> str:   # unknown fields stay as written; format never raises
        return "{" + key + "}"


def _fmt(template: str, fmt: dict) -> str:
    try:
        return template.format_map(_Safe(fmt))
    except (ValueError, IndexError, KeyError, AttributeError):
        return template


def _index(key: str, session_id: str | None, n: int) -> int:
    with _lock:
        k = (session_id, key)
        if k in _last:
            idx = (_last[k] + 1) % n
        else:
            idx = zlib.crc32(f"{session_id}{key}".encode()) % n if session_id else 0
        _last[k] = idx
        _last.move_to_end(k)
        while len(_last) > _MAX:
            _last.popitem(last=False)
    return idx


def say(key: str, *, session_id: str | None = None, **fmt) -> Line:
    variants = LINES.get(key)
    if not variants:
        return Line("", "")
    v = variants[_index(key, session_id, len(variants))] if len(variants) > 1 else variants[0]
    if len(variants) == 1:
        _index(key, session_id, 1)
    text, speech = (v, v) if isinstance(v, str) else v
    return Line(_fmt(text, fmt), _fmt(speech, fmt))


def pick(key: str, *, session_id: str | None = None, **fmt) -> str:
    return say(key, session_id=session_id, **fmt).text


def variants(key: str) -> tuple[Line, ...]:
    """Every variant of a key unformatted (lint, tests)."""
    return tuple(Line(v, v) if isinstance(v, str) else Line(*v) for v in LINES.get(key, ()))


def reset() -> None:
    with _lock:
        _last.clear()
