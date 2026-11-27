"""Deterministic capture classifier. ``parse(text, now=..., tz=...)`` -> dict, never raises on odd input.

Result keys: kind (note|task|event), title, due (ISO 8601 string or None), all_day (bool), has_attendees (bool),
confidence (0..1), source ('rules'|'model'|'rules+model-refused'). Dates are resolved in ``tz`` so "thu 5pm" keeps
wall-clock 17:00 across a DST change; a wall time that does not exist (spring forward) moves forward, an ambiguous
one takes the first occurrence.

The optional ``fallback(text, now_iso) -> dict`` (fast-role JSON-schema call, injected) is consulted only below
``FALLBACK_BELOW`` confidence; its answer is validated field by field and anything off-schema is ignored.
"""
from __future__ import annotations

import logging
import re
from datetime import date, datetime, time, timedelta, timezone, tzinfo
from typing import Callable

log = logging.getLogger("iris.capture")

MAX_TEXT = 1000
FALLBACK_BELOW = 0.6
KINDS = ("note", "task", "event")

_DAYS = {"mon": 0, "monday": 0, "tue": 1, "tues": 1, "tuesday": 1, "wed": 2, "weds": 2, "wednesday": 2,
         "thu": 3, "thur": 3, "thurs": 3, "thursday": 3, "fri": 4, "friday": 4, "sat": 5, "saturday": 5,
         "sun": 6, "sunday": 6}
_MONTHS = {m: i for i, names in enumerate(
    ["jan january", "feb february", "mar march", "apr april", "may", "jun june", "jul july", "aug august",
     "sep sept september", "oct october", "nov november", "dec december"], 1) for m in names.split()}
_DAY_RE = "|".join(sorted(_DAYS, key=len, reverse=True))
_MON_RE = "|".join(sorted(_MONTHS, key=len, reverse=True))
_TIME_RE = (r"(?:(?:\bat|@)\s*)?(?P<h>\d{1,2})(?::(?P<m>\d{2}))?\s*(?P<ap>[ap]\.?m\.?)"
            r"|(?:\bat|@)\s*(?P<h2>\d{1,2})(?::(?P<m2>\d{2}))?(?![\d:/-])"
            r"|\b(?P<h3>[01]?\d|2[0-3]):(?P<m3>[0-5]\d)\b"
            r"|\b(?P<word>noon|midnight)\b")
_EVENT_WORDS = re.compile(r"\b(meeting|meet|call|lunch|dinner|breakfast|appointment|appt|interview|dentist|doctor|"
                          r"class|lecture|exam|flight|coffee|standup|sync|office hours)\b", re.I)
_TASK_WORDS = re.compile(r"\b(due|submit|finish|buy|pay|email|send|write|renew|book|order|pick up|"
                         r"remind(?: me)?|need to|have to|must|todo|to-do|turn in|study|read|clean|fix)\b", re.I)
_EMAIL = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")
_PREFIX = re.compile(r"^\s*(?P<k>todo|to-do|task|note|event|remind me to|remind me|reminder)\s*[:\-]?\s+", re.I)
_PREFIX_KIND = {"todo": "task", "to-do": "task", "task": "task", "note": "note", "event": "event",
                "remind me to": "task", "remind me": "task", "reminder": "task"}


def _tz(tz: tzinfo | None) -> tzinfo:
    if tz is not None:
        return tz
    return datetime.now().astimezone().tzinfo or timezone.utc


def _aware(d: date, t: time, tz: tzinfo) -> datetime:
    """Wall-clock d+t in tz; a nonexistent time (DST gap) moves forward, an ambiguous one is the first."""
    naive = datetime.combine(d, t)
    dt = naive.replace(tzinfo=tz, fold=0)
    back = dt.astimezone(timezone.utc).astimezone(tz)
    if back.replace(tzinfo=None) != naive:  # gap: normalise through UTC
        return back
    return dt


def _clean_title(s: str) -> str:
    s = re.sub(r"\s+", " ", s).strip(" \t,;:-.")
    for _ in range(2):
        s = re.sub(r"\b(?:due|by|on|at|for|before|until|this|next|the|in)\s*$", "", s, flags=re.I).strip(" ,;:-.")
    s = re.sub(r"^(?:to|that)\s+", "", s, flags=re.I)
    return s


def _find_time(text: str):
    for m in re.finditer(_TIME_RE, text, re.I):
        word = m.group("word")
        if word:
            return m, time(12 if word.lower() == "noon" else 0, 0)
        if m.group("ap"):
            h, mi, ap = int(m.group("h")), int(m.group("m") or 0), m.group("ap").lower()[0]
            if not 1 <= h <= 12 or mi > 59:
                continue
            return m, time((h % 12) + (12 if ap == "p" else 0), mi)
        if m.group("h2"):
            h, mi = int(m.group("h2")), int(m.group("m2") or 0)
            if h > 23 or mi > 59:
                continue
            if h <= 6:
                h += 12  # "at 5" means 5pm
            return m, time(h, mi)
        if m.group("h3"):
            return m, time(int(m.group("h3")), int(m.group("m3")))
    return None, None


def _roll(today: date, month: int, day: int) -> date:
    d = date(today.year, month, day)  # ValueError for impossible dates, caught by the caller
    return d if d >= today else date(today.year + 1, month, day)


def _find_date(text: str, today: date):
    """(match, date, extra) for the first date phrase; extra is a timedelta, 'eod', 'tonight' or None."""
    low = text.lower()
    monday = today - timedelta(days=today.weekday())
    pats = [
        (r"\b(\d{4})-(\d{2})-(\d{2})\b", lambda m: date(int(m[1]), int(m[2]), int(m[3]))),
        (r"\bin\s+(\d{1,3})\s*(min|mins|minutes?|hours?|hrs?|days?|weeks?)\b", "rel"),
        (r"\b(?:today|tonight|tdy)\b", lambda m: today),
        (r"\b(?:tomorrow|tmrw|tmr)\b", lambda m: today + timedelta(days=1)),
        (r"\b(?:eod|end of day)\b", lambda m: today),
        (r"\bnext week\b", lambda m: monday + timedelta(days=7)),
        (rf"\bnext\s+({_DAY_RE})\b", lambda m: monday + timedelta(days=7 + _DAYS[m[1]])),
        (rf"\b({_DAY_RE})\b", lambda m: today + timedelta(days=(_DAYS[m[1]] - today.weekday() - 1) % 7 + 1)),
        (rf"\b({_MON_RE})\.?\s+(\d{{1,2}})(?:st|nd|rd|th)?\b", lambda m: _roll(today, _MONTHS[m[1]], int(m[2]))),
        (rf"\b(\d{{1,2}})(?:st|nd|rd|th)?\s+({_MON_RE})\b", lambda m: _roll(today, _MONTHS[m[2]], int(m[1]))),
        (r"\b(\d{1,2})/(\d{1,2})(?:/(\d{2,4}))?\b",
         lambda m: date((int(m[3]) + (2000 if int(m[3]) < 100 else 0)), int(m[1]), int(m[2])) if m[3]
         else _roll(today, int(m[1]), int(m[2]))),
    ]
    for pat, fn in pats:
        m = re.search(pat, low)
        if not m:
            continue
        try:
            if fn == "rel":
                n, unit = int(m[1]), m[2]
                if unit.startswith("min"):
                    return m, today, timedelta(minutes=n)
                if unit.startswith(("hour", "hr")):
                    return m, today, timedelta(hours=n)
                return m, today + timedelta(days=n * (7 if unit.startswith("week") else 1)), None
            d = fn(m)
        except (ValueError, KeyError):
            continue
        word = m[0]
        extra = "eod" if word in ("eod", "end of day") else "tonight" if word == "tonight" else None
        return m, d, extra
    return None, None, None


def _cut(text: str, spans: list[tuple[int, int]]) -> str:
    for a, b in sorted(spans, reverse=True):
        text = text[:a] + " " + text[b:]
    return text


def parse(text: object, now: datetime | None = None, tz: tzinfo | None = None,
          fallback: Callable[[str, str], dict] | None = None) -> dict:
    raw = " ".join(str(text or "").split())[:MAX_TEXT]
    zone = _tz(tz)
    now = now or datetime.now(zone)
    now = now.astimezone(zone) if now.tzinfo else now.replace(tzinfo=zone)
    out = {"kind": "note", "title": raw, "due": None, "all_day": False, "has_attendees": False,
           "confidence": 0.0, "source": "rules"}
    if not raw:
        return out
    body, forced = raw, None
    pm = _PREFIX.match(body)
    if pm:
        forced = _PREFIX_KIND[pm["k"].lower()]
        body = body[pm.end():]
    out["has_attendees"] = bool(_EMAIL.search(body))

    spans: list[tuple[int, int]] = []
    dm, d, extra = _find_date(body, now.date())
    if dm:
        spans.append(dm.span())
    tm, t = _find_time(body)
    if tm and not (dm and dm.start() <= tm.start() < dm.end()):
        spans.append(tm.span())
    else:
        tm, t = None, None
    due: datetime | None = None
    all_day = False
    if isinstance(extra, timedelta):  # "in 2 hours": an instant relative to now
        due = (now.astimezone(timezone.utc) + extra).astimezone(zone).replace(second=0, microsecond=0)
    elif d is not None or t is not None:
        if d is None:  # time only: today, or tomorrow if already past
            d = now.date()
            if _aware(d, t, zone) <= now:
                d += timedelta(days=1)
        if t is None:
            if extra == "eod":
                t = time(17, 0)
            elif extra == "tonight":
                t = time(20, 0)
            else:
                all_day = True
        due = _aware(d, t or time(0, 0), zone)
    title = _clean_title(_cut(body, spans)) or raw

    event_like = bool(_EVENT_WORDS.search(body))
    task_like = bool(_TASK_WORDS.search(body))
    if forced:
        kind, conf = forced, 0.95
    elif due and event_like and tm is not None and not re.search(r"\b(due|submit|turn in)\b", body, re.I):
        kind, conf = "event", 0.85
    elif due and (task_like or all_day):
        kind, conf = "task", 0.85
    elif due:
        kind, conf = "task", 0.7
    elif task_like:
        kind, conf = "task", 0.65
    else:
        kind, conf = "note", (0.7 if len(raw.split()) <= 3 else 0.5)
    if kind == "event" and due is None:
        kind = "task"
    out.update(kind=kind, title=title[:300], all_day=all_day, confidence=conf,
               due=(due.date().isoformat() if all_day else due.isoformat()) if due else None)

    if fallback is not None and conf < FALLBACK_BELOW and not forced:
        out = _apply_fallback(out, raw, now, fallback)
    return out


def _apply_fallback(out: dict, raw: str, now: datetime, fallback) -> dict:
    try:
        ans = fallback(raw, now.isoformat())
    except Exception as e:  # noqa: BLE001 - a model failure must not lose the capture
        log.warning("capture fallback failed: %s", e)
        return out
    title, due = (ans.get("title"), ans.get("due")) if isinstance(ans, dict) else (None, None)
    ok = isinstance(ans, dict) and ans.get("kind") in KINDS and isinstance(title, str) and title.strip() \
        and len(title) <= 300
    if ok and due is not None:
        try:
            datetime.fromisoformat(str(due))
        except ValueError:
            ok = False
    if not ok:
        out["source"] = "rules+model-refused"
        return out
    kind = ans["kind"]
    if kind == "event" and not due:
        kind = "task"
    out.update(kind=kind, title=title.strip(), due=str(due) if due else None,
               all_day=bool(due) and len(str(due)) == 10, confidence=0.6, source="model")
    return out
