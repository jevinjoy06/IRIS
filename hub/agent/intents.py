"""P04a deterministic command layer: a table of built-in intents matched without a model.

    match(text, now=None, known_app=None) -> Match | None

"set a timer for ten minutes", "pause the music", "what time is it", "volume up" answer instantly, even while the big
model is loaded (no fast-model call, so no swap away from the resident agent model). This module is PURE: no I/O, no
registry, no dispatch. The caller (``repair.fast_path``, chunk P04b) dispatches ``Match.tool`` through the normal registry
and gate, records ``Match.matched_by`` (``intent:<id>``) and ``Match.slots`` in the trace, and speaks ``Match.says``.

Safety:
  * Intents never cover always-confirm tools. ``validate_table`` runs at import (and in tests): every entry's tool must be on
    ``ALLOWED_TOOLS`` and its sample call must classify as risk ``none``, not always-confirm and not home-security through
    ``gate.build_call``. A table edit that adds a send, delete, close, unlock or spend fails import.
  * The WHOLE utterance has to be the command (``fullmatch``). Compounds ("and", "then", ",", ";"), questions about a thing
    ("how do timers work") and anything long fall through to the model, so text like "set a timer and email Bob" never
    matches. App names must be exact known names (``risk.is_known_app``): never a path, URL or argument.
  * ``says`` is a fixed template over parsed numbers; nothing the user said is echoed back except a known app name.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Callable

MAX_WORDS = 12
ALLOWED_TOOLS = frozenset({"timer_set", "alarm_set", "media_control", "volume", "app_open", "window_focus", "calendar_agenda"})

_ONES = {"zero": 0, "oh": 0, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8, "nine": 9,
         "ten": 10, "eleven": 11, "twelve": 12, "thirteen": 13, "fourteen": 14, "fifteen": 15, "sixteen": 16,
         "seventeen": 17, "eighteen": 18, "nineteen": 19, "a": 1, "an": 1}
_TENS = {"twenty": 20, "thirty": 30, "forty": 40, "fifty": 50, "sixty": 60, "seventy": 70, "eighty": 80, "ninety": 90}
_UNITS = {"second": 1, "seconds": 1, "sec": 1, "secs": 1, "minute": 60, "minutes": 60, "min": 60, "mins": 60,
          "hour": 3600, "hours": 3600, "hr": 3600, "hrs": 3600}
_QUESTION = re.compile(r"^(how|why|what|when|where|who|which|is|are|does|do|did|can|could|would|should|will|explain|tell|"
                       r"describe|define|why)\b")
_COMPOUND = re.compile(r"\b(and|then|also|but|after that|afterwards|plus|while|because|if)\b")
_FILLER_HEAD = re.compile(r"^(?:(?:hey|ok|okay|um|uh|well|so|yo)\s+)*(?:iris\s+)?"
                          r"(?:(?:can|could|would|will) you\s+)?(?:(?:please|just)\s+)*(?:i (?:want|need) you to\s+)?")
_FILLER_TAIL = re.compile(r"(?:\s+(?:please|iris|thanks|thank you|now|for me|right now))+$")


# ------------------------------------------------------------------------------------------------ text helpers

def normalise(text: str) -> str:
    t = str(text or "").lower().replace("’", "'")
    t = re.sub(r"o'clock", "oclock", t)
    t = re.sub(r"\b([ap])\.?\s?m\b\.?", r"\1m", t)
    t = t.replace("'", "")
    t = re.sub(r"[^a-z0-9:;,\- ]+", " ", t)
    t = re.sub(r"\s+", " ", t).strip()
    prev = None
    while prev != t:
        prev = t
        t = _FILLER_HEAD.sub("", t, count=1).strip()
        t = _FILLER_TAIL.sub("", t).strip()
    return t


def parse_number(tokens: list[str] | str) -> int | None:
    """0-99 from digits or words ("ten", "twenty five", "twenty-five", "a", "an"). None when it is not a number."""
    toks = tokens.replace("-", " ").split() if isinstance(tokens, str) else [x for t in tokens for x in t.replace("-", " ").split()]
    if not toks or len(toks) > 2:
        return None
    if len(toks) == 1:
        t = toks[0]
        if t.isdigit() and len(t) <= 4:
            return int(t)
        if t in _ONES:
            return _ONES[t]
        return _TENS.get(t)
    a, b = toks
    if a in _TENS and b in _ONES and 1 <= _ONES[b] <= 9 and b not in ("a", "an"):
        return _TENS[a] + _ONES[b]
    return None


def parse_duration(text: str) -> int | None:
    """Seconds (1..86400) from "ten minutes", "1 hour 30 minutes", "half an hour", "90 seconds"; None otherwise."""
    t = normalise(text)
    t = re.sub(r"\b(?:half an hour|half hour)\b", "30 minutes", t)
    t = re.sub(r"\b(?:a quarter of an hour|quarter of an hour|quarter hour)\b", "15 minutes", t)
    total, cur = 0, []
    for tok in t.split():
        if tok in _UNITS:
            n = parse_number(cur)
            if n is None or n <= 0:
                return None
            total += n * _UNITS[tok]
            cur = []
        else:
            cur.append(tok)
    if cur or not 1 <= total <= 86400:
        return None
    return total


def parse_clock(text: str, now: datetime | None = None) -> tuple[int, int] | None:
    """(hour, minute) 24h for the NEXT occurrence ("ten to six", "half past 7", "6:30 pm", "noon"). With no am/pm the
    earlier future candidate wins (needs ``now``; without it the morning reading is used)."""
    t = normalise(text)
    t = re.sub(r"^(?:at|for|by)\s+", "", t)
    if t == "noon":
        return 12, 0
    if t == "midnight":
        return 0, 0
    mer = None
    m = re.search(r"\s?(am|pm)$", t)
    if m:
        mer, t = m.group(1), t[:m.start()].strip()
    hour = minute = None
    m = re.fullmatch(r"(\d{1,2}):(\d{2})", t)
    if m:
        hour, minute = int(m.group(1)), int(m.group(2))
    else:
        m = re.fullmatch(r"(quarter|half|[a-z0-9 -]+?) (past|to) ([a-z0-9-]+)", t)
        if m:
            off = 15 if m.group(1) == "quarter" else 30 if m.group(1) == "half" else parse_number(m.group(1))
            h = parse_number(m.group(3))
            if off is None or h is None or not 1 <= h <= 12 or not 1 <= off <= 59 or (off > 30 and m.group(2) == "past" and False):
                return None
            if m.group(2) == "past":
                hour, minute = h, off
            else:
                hour, minute = (h - 1) or 12, 60 - off
        else:
            m = re.fullmatch(r"([a-z0-9-]+?)(?: oclock)?", t) if t.endswith("oclock") or t.isdigit() or t in _ONES or t in _TENS else None
            if m:
                hour, minute = parse_number(m.group(1)), 0
            else:
                parts = t.split()
                if len(parts) >= 2:
                    for cut in range(1, len(parts)):
                        h, mm = parse_number(parts[:cut]), parts[cut:]
                        if h is None:
                            continue
                        mn = parse_number(mm[1:]) if mm and mm[0] == "oh" and len(mm) > 1 else parse_number(mm)
                        if mn is not None and (mm[0] == "oh" or mn >= 10) and mn <= 59:
                            hour, minute = h, mn
                            break
    if hour is None or minute is None or not 0 <= minute <= 59 or not 0 <= hour <= 23:
        return None
    if mer:
        if not 1 <= hour <= 12:
            return None
        return (hour % 12) + (12 if mer == "pm" else 0), minute
    if hour > 12 or hour == 0:
        return hour, minute
    cands = [(hour % 12, minute), ((hour % 12) + 12, minute)]
    if now is None:
        return cands[0]
    def wait(c: tuple[int, int]) -> timedelta:
        d = now.replace(hour=c[0], minute=c[1], second=0, microsecond=0) - now
        return d if d > timedelta(0) else d + timedelta(days=1)
    return min(cands, key=wait)


# ------------------------------------------------------------------------------------------------------ table

@dataclass(frozen=True)
class Intent:
    id: str
    patterns: tuple[str, ...]
    tool: str | None
    args_template: dict[str, Any]
    says: str
    slots: tuple[str, ...] = ()
    sample: dict[str, Any] = field(default_factory=dict)        # a representative arg set for the table validator
    allow_question: bool = False                                  # time/date/agenda are questions by nature


@dataclass(frozen=True)
class Match:
    id: str
    tool: str | None
    args: dict[str, Any]
    says: str
    slots: dict[str, Any]

    @property
    def matched_by(self) -> str:
        return f"intent:{self.id}"


_PAUSE = r"(?: (?:the |my )?(?:music|song|track|media|playback|video)| it)?"
TABLE: tuple[Intent, ...] = (
    Intent("timer.set", (r"(?:set |start |create |make )?(?:a |an )?timer (?:for|of) (?P<duration>.+)",
                         r"(?:set |start |create |make )?(?:a |an )(?P<duration>.+?) timer"),
           "timer_set", {"seconds": "{duration}", "message": "Timer"}, "Timer set for {duration_text}.",
           ("duration",), {"seconds": 600, "message": "Timer"}),
    Intent("alarm.set", (r"(?:set |make |create )?(?:an? )?alarm (?:for |at )(?P<rest>.+)",
                         r"wake me(?: up)? (?:at |by |for )?(?P<rest>.+)"),
           "alarm_set", {"when": "{when}", "label": "Alarm"}, "Alarm set for {when_text}.", ("when",),
           {"when": "07:00", "label": "Alarm"}),
    Intent("time.now", (r"what time is it(?: right now)?", r"what is the time(?: now)?", r"whats the time(?: now)?",
                        r"(?:tell me )?the time", r"do you have the time"),
           None, {}, "It's {clock_text}.", allow_question=True),
    Intent("date.today", (r"what is (?:the |todays )?date(?: today)?", r"whats (?:the |todays )?date(?: today)?",
                          r"what day is it(?: today)?", r"what is today", r"whats today"),
           None, {}, "Today is {date_text}.", allow_question=True),
    Intent("media.pause", (rf"pause{_PAUSE}", rf"unpause{_PAUSE}"), "media_control", {"action": "play_pause"},
           "Done.", sample={"action": "play_pause"}),
    Intent("media.resume", (rf"resume{_PAUSE}", r"play (?:the |my )?(?:music|song|track|media)"),
           "media_control", {"action": "play_pause"}, "Done.", sample={"action": "play_pause"}),
    Intent("media.next", (r"skip(?: this| the)?(?: song| track)?", r"next (?:song|track)", r"play (?:the )?next (?:song|track)"),
           "media_control", {"action": "next"}, "Skipping.", sample={"action": "next"}),
    Intent("media.previous", (r"(?:previous|last) (?:song|track)", r"go back(?: a)? (?:song|track)",
                              r"play (?:the )?previous (?:song|track)"),
           "media_control", {"action": "previous"}, "Going back.", sample={"action": "previous"}),
    Intent("media.stop", (r"stop (?:the |my )?(?:music|song|track|media|playback)",),
           "media_control", {"action": "stop"}, "Stopped.", sample={"action": "stop"}),
    Intent("volume.up", (r"volume up(?: a (?:bit|little|notch))?", r"turn (?:it|the volume|the sound) up(?: a (?:bit|little|notch))?",
                         r"louder", r"raise the volume", r"turn up the volume"),
           "volume", {"action": "up"}, "Louder.", sample={"action": "up"}),
    Intent("volume.down", (r"volume down(?: a (?:bit|little|notch))?", r"turn (?:it|the volume|the sound) down(?: a (?:bit|little|notch))?",
                           r"quieter", r"softer", r"lower the volume", r"turn down the volume"),
           "volume", {"action": "down"}, "Quieter.", sample={"action": "down"}),
    Intent("volume.mute", (r"(?:un)?mute(?: the)?(?: sound| volume| audio)?",),
           "volume", {"action": "mute"}, "Done.", sample={"action": "mute"}),
    Intent("volume.set", (r"(?:set |change )?(?:the )?volume (?:to |at )?(?P<level>[a-z0-9 -]+?)(?: percent)?",),
           "volume", {"action": "set", "level": "{level}"}, "Volume {level} percent.", ("level",),
           {"action": "set", "level": 40}),
    Intent("window.focus", (r"(?:switch to|focus on|bring up) (?P<app>[a-z0-9 .+-]{2,30})",),
           "window_focus", {"title": "{app}"}, "Switching to {app}.", ("app",), {"title": "notepad"}),
    Intent("app.open", (r"(?:open|launch|start|run)(?: up)? (?P<app>[a-z0-9 .+-]{2,30})",),
           "app_open", {"name": "{app}"}, "Opening {app}.", ("app",), {"name": "notepad"}),
    Intent("calendar.today", (r"what is on(?: my (?:calendar|agenda|schedule))?(?: today)?", r"whats on(?: my (?:calendar|agenda|schedule))?(?: today)?",
                              r"what do i have(?: on)?(?: today)?", r"whats my (?:schedule|agenda|calendar)(?: for)?(?: today)?",
                              r"what is my (?:schedule|agenda|calendar)(?: for)?(?: today)?"),
           "calendar_agenda", {"days": 1}, "Checking your calendar.", sample={"days": 1}, allow_question=True),
)


def validate_table(table: tuple[Intent, ...] | None = None) -> list[str]:
    """Problems with the table (empty = fine). Refuses any tool that is not on ALLOWED_TOOLS or whose sample call is
    always-confirm, risky or home-security: the fast path cannot become a back door for sends, deletes or unlocks."""
    from hub.autonomy import gate
    table = TABLE if table is None else table
    errs, seen = [], set()
    for it in table:
        if it.id in seen:
            errs.append(f"{it.id}: duplicate id")
        seen.add(it.id)
        if not it.patterns:
            errs.append(f"{it.id}: no patterns")
        for p in it.patterns:
            try:
                re.compile(p)
            except re.error:
                errs.append(f"{it.id}: bad pattern {p!r}")
        if it.tool is None:
            continue
        if it.tool not in ALLOWED_TOOLS:
            errs.append(f"{it.id}: tool {it.tool!r} is not allowed in the intent table")
            continue
        try:
            call = gate.build_call(it.tool, dict(it.sample))
        except Exception as e:  # noqa: BLE001
            errs.append(f"{it.id}: cannot classify {it.tool!r}: {e}")
            continue
        if gate.is_always_confirm(call):
            errs.append(f"{it.id}: tool {it.tool!r} is always-confirm (risk {call.risk}, domain {call.domain})")
    return errs


def _check_table() -> None:
    errs = validate_table()
    if errs:
        raise RuntimeError("invalid intent table: " + "; ".join(errs))


_COMPILED: list[tuple[Intent, list[re.Pattern]]] = [(it, [re.compile(p) for p in it.patterns]) for it in TABLE]


# ----------------------------------------------------------------------------------------------------- matching

def _human_duration(sec: int) -> str:
    parts = []
    for unit, n in (("hour", 3600), ("minute", 60), ("second", 1)):
        q, sec = divmod(sec, n)
        if q:
            parts.append(f"{q} {unit}{'s' if q != 1 else ''}")
    return " ".join(parts)


def _clock_text(h: int, m: int) -> str:
    return f"{(h % 12) or 12}:{m:02d} {'AM' if h < 12 else 'PM'}"


def match(text: str, now: datetime | None = None, known_app: Callable[[str], bool] | None = None) -> Match | None:
    """The intent for ``text`` or None. Never raises. ``now`` (naive local datetime) is needed for clock/date intents."""
    try:
        return _match(text, now, known_app)
    except Exception:  # noqa: BLE001 - a nicety: the model still answers
        return None


def _match(text: str, now: datetime | None, known_app: Callable[[str], bool] | None) -> Match | None:
    t = normalise(text)
    if not t or len(t.split()) > MAX_WORDS or _COMPOUND.search(t) or re.search(r"[;,]", t):
        return None
    if known_app is None:
        from hub.agent import risk
        known_app = risk.is_known_app
    for it, pats in _COMPILED:
        if _QUESTION.match(t) and not it.allow_question:
            continue
        for rx in pats:
            m = rx.fullmatch(t)
            if not m:
                continue
            out = _fill(it, m, now, known_app)
            if out is not None:
                return out
    return None


def _fill(it: Intent, m: re.Match, now: datetime | None, known_app: Callable[[str], bool]) -> Match | None:
    g = m.groupdict()
    vals: dict[str, Any] = {}
    text_vals: dict[str, str] = {}
    slots: dict[str, Any] = {}
    if it.id == "timer.set":
        sec = parse_duration(g["duration"])
        if sec is None:
            return None
        vals["duration"], text_vals["duration_text"], slots = sec, _human_duration(sec), {"duration_s": sec}
    elif it.id == "alarm.set":
        if now is None:
            return None
        rest, day = g["rest"], None
        dm = re.search(r"\b(tomorrow|today|tonight)\b", rest)
        if dm:
            day, rest = dm.group(1), (rest[:dm.start()] + rest[dm.end():]).strip()
        hm = parse_clock(rest, None if day == "tomorrow" else now)     # tomorrow: the morning reading
        if hm is None:
            return None
        if m.string.startswith("wake") and hm[0] >= 13 and not re.search(r"pm|noon", rest):
            hm = (hm[0] - 12, hm[1])                            # "wake me at six" means the morning
        when = f"{hm[0]:02d}:{hm[1]:02d}"
        if day == "tomorrow":
            d = (now + timedelta(days=1)).date()
            when = f"{d.isoformat()}T{when}"
        vals["when"], text_vals["when_text"], slots = when, _clock_text(*hm) + (" tomorrow" if day == "tomorrow" else ""), {"time": when}
    elif it.id == "time.now":
        if now is None:
            return None
        text_vals["clock_text"], slots = _clock_text(now.hour, now.minute), {}
    elif it.id == "date.today":
        if now is None:
            return None
        text_vals["date_text"], slots = f"{now.strftime('%A')}, {now.strftime('%B')} {now.day}", {}
    elif it.id == "volume.set":
        n = parse_number(g["level"])
        if n is None or not 0 <= n <= 80:                     # above 80 is a big jump: the model / the gate decides
            return None
        vals["level"], slots = n, {"level": n}
    elif it.slots == ("app",):
        app = g["app"].strip()
        app = re.sub(r"^(?:the|my)\s+", "", app)
        if not known_app(app):
            return None
        vals["app"], slots = app, {"app": app}
    args = {k: (_sub(v, vals)) for k, v in it.args_template.items()}
    says = it.says.format(**{**{k: v for k, v in vals.items()}, **text_vals})
    if it.id == "volume.set":
        says = it.says.format(level=vals["level"])
    return Match(it.id, it.tool, args, says, slots)


def _sub(v: Any, vals: dict[str, Any]) -> Any:
    if isinstance(v, str) and v.startswith("{") and v.endswith("}"):
        return vals[v[1:-1]]
    return v


_check_table()
