"""R2-04 P2 (C8): after a class ends, offer once to summarise the lecture from the owner's own notes.

OFF by default (the owner turns it on in Settings > Proactive). Deterministic and read-only: no model, no tool, no
file read, nothing captured. It only notices that a calendar event whose title names one of the owner's courses
ended in the last 15 minutes and, while the owner is at the machine, offers a card saying how to ask for the
summary ("summarize my PHYS 2325 lecture" plus pasted notes, a note name or a whiteboard photo). The summary
itself is the owner-initiated ``lecture_summarize`` tool (R2-04 P1); this play never calls it.
At most one offer per class meeting, at most two a day, never during quiet hours or a study block.
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta
from typing import Any, Callable

from hub.proactive.plays import compose
from hub.proactive.plays.base import Candidate, Draft, Play

MIN_CLASS_MIN = 30
MAX_CLASS_MIN = 240
WINDOW = timedelta(minutes=15)
ACTIVE_IDLE_S = 10 * 60.0


def _key(text: Any) -> str:
    return re.sub(r"[^a-z0-9]", "", str(text or "").lower())


def default_courses() -> list[dict]:
    from hub.study import courses
    return courses.list_courses()


def default_focus() -> float | None:
    from hub.study import sessions
    return sessions.focus_until()


def match_course(title: str, courses: list[dict]) -> dict | None:
    """The owner's course the event title names: its code ('PHYS 2325' also matches 'PHYS2325'), else its full name."""
    t = _key(title)
    tl = str(title or "").casefold()
    for c in courses:
        code, name = _key(c.get("code")), str(c.get("name") or "").strip().casefold()
        if (code and len(code) >= 3 and code in t) or (len(name) >= 5 and name in tl):
            return c
    return None


class LectureCapture(Play):
    id = "lecture_capture"
    name = "Offer a lecture summary after class"
    area = "Study"
    default = "off"
    shadow_days = 0
    cooldown_s = 6 * 3600.0
    daily_cap = 2
    max_age_s = 30 * 60.0
    subscribes = ()

    def __init__(self, courses_fn: Callable[[], list[dict]] | None = None,
                 focus_fn: Callable[[], float | None] | None = None) -> None:
        self._courses = courses_fn or default_courses
        self._focus = focus_fn or default_focus

    def _ended(self, state: Any, now: datetime) -> list[dict]:
        if not state.has_calendar():
            return []
        out = []
        for e in state.calendar_between(now - WINDOW - timedelta(hours=MAX_CLASS_MIN // 60 + 1), now):
            end, start = e.get("end_dt"), e["start_dt"]
            if e["all_day"] or e["declined"] or end is None:
                continue
            minutes = (end - start).total_seconds() / 60
            if MIN_CLASS_MIN <= minutes <= MAX_CLASS_MIN and now - WINDOW <= end <= now:
                out.append(e)
        return out

    def when(self, state: Any, now: datetime) -> list[Candidate]:
        if state.in_quiet_hours(now):
            return []
        idle = state.presence_lite().get("idle_s")
        if idle is None or idle > ACTIVE_IDLE_S:
            return []
        try:
            until = self._focus()
            courses = self._courses() or []
        except Exception:  # noqa: BLE001 - a broken study read means no offer, never a crash
            return []
        if until and until > now.timestamp():
            return []
        out = []
        for e in self._ended(state, now):
            c = match_course(e["title"], courses)
            if c is not None:
                out.append(Candidate(key=f"lec:{e.get('id') or e['title']}:{e['start_dt'].isoformat()}",
                                     data={"course": compose.clean(c.get("code") or c.get("name"), 40),
                                           "ended": e["end_dt"]}))
        return out

    def next_due(self, state: Any, now: datetime) -> datetime | None:
        try:
            if not state.has_calendar():
                return None
            ends = [e["end_dt"] for e in state.calendar_between(now, now + timedelta(hours=24))
                    if e.get("end_dt") and not e["all_day"] and e["end_dt"] > now]
        except Exception:  # noqa: BLE001
            return None
        return min(ends) if ends else None

    def compose(self, cand: Candidate, ev: dict[str, Any]) -> Draft | None:
        course = ev["course"]
        return Draft(
            title=f"{course} just ended",
            body=(f"Want a summary of today's {course} lecture? Say \"summarize my {course} lecture\" and paste your "
                  "notes, name a note, or send a photo of the board. I only use what you give me."),
            level="suggest", tier="card",
            why=f"A {course} class on your calendar ended a few minutes ago and you are at the keyboard. "
                "You turned this offer on; it never records anything.",
            speech=f"{course} just ended. Want a lecture summary?",
            actions=[{"id": "dismiss", "label": "Not now"}], sticky=False)
