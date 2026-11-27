"""C1 Pre-meeting / pre-class card, ``premeeting_lead_min`` (default 20) minutes ahead.

Works from ANY calendar source registered in ``plays.state`` (Google today; Canvas/ICS and other
connectors register a ``fn(start, end) -> events`` and need no change here). ``next_due`` is each
event's start minus the lead, so the card lands at 09:40 for a 10:00 class, not at the next poll.

Evidence: time, location, meeting link (an ``open`` action; the client only opens allow-listed hosts),
up to 3 local files whose names match the event title words (read-only ``file_search``, sandbox
roots, 3 s budget), and a leave-by time when a ``places`` entry matches the location.
Skips all-day and declined events. If a meeting app is in the foreground the card is demoted from a
toast to a plain card; if that window is this very event the card is skipped.
Calendar text is sanitized for display and never fetched or followed.
Settings: ``premeeting_lead_min``, ``places``. Tables: play_fires.
"""
from __future__ import annotations

import json
import logging
import re
from datetime import datetime, timedelta
from typing import Any
from urllib.parse import urlparse

from hub.proactive.plays import compose
from hub.proactive.plays.base import Candidate, Draft, Play

log = logging.getLogger("iris.plays.premeeting")

MEETING_APPS = ("zoom", "teams", "webex", "slack huddle")
_STOP = frozenset({"the", "and", "for", "with", "meeting", "class", "lecture", "lab", "call", "sync",
                   "weekly", "daily", "review", "room", "from", "your", "our", "team", "standup"})
MAX_FILES = 3


def _words(title: str) -> list[str]:
    out = []
    for w in re.findall(r"[A-Za-z0-9]{3,}", title):
        if w.lower() not in _STOP and w not in out:
            out.append(w)
    return out[:3]


def _safe_link(url: Any) -> str | None:
    """Only a plain https URL is ever offered as an action; the client applies its own host allow-list."""
    try:
        u = urlparse(str(url or ""))
    except ValueError:
        return None
    if u.scheme != "https" or not u.netloc or len(str(url)) > 500 or re.search(r"[\s<>\"'`]", str(url)):
        return None
    return str(url)


def _in_meeting_app(state: Any) -> tuple[bool, str]:
    """(some meeting app is foreground, its window title)."""
    for ctx in state.contexts().values():
        if not isinstance(ctx, dict) or ctx.get("stale"):
            continue
        proc = str(ctx.get("process") or "").lower()
        if any(a in proc for a in MEETING_APPS):
            return True, str(ctx.get("window") or "")
    return False, ""


class PreMeeting(Play):
    id = "premeeting"
    name = "Before a class or meeting"
    area = "Calendar"
    default = "on"
    cooldown_s = 6 * 3600.0
    daily_cap = 0          # one card per event, however many events there are
    max_age_s = 25 * 60.0
    subscribes = ()

    def _lead(self, state: Any) -> timedelta:
        try:
            return timedelta(minutes=max(1, int(state.conf().get("premeeting_lead_min", 20))))
        except (TypeError, ValueError):
            return timedelta(minutes=20)

    def _events(self, state: Any, now: datetime, horizon: timedelta) -> list[dict]:
        if not state.has_calendar():
            return []
        evs = state.calendar_between(now - timedelta(minutes=5), now + horizon)
        return [e for e in evs if not e["all_day"] and not e["declined"]]

    def when(self, state: Any, now: datetime) -> list[Candidate]:
        lead = self._lead(state)
        out = []
        for e in self._events(state, now, lead + timedelta(minutes=1)):
            start = e["start_dt"]
            if start - lead <= now < start:
                out.append(Candidate(key=f"pre:{e.get('id') or e['title']}:{start.isoformat()}", data={"event": e}))
        return out

    def next_due(self, state: Any, now: datetime) -> datetime | None:
        lead = self._lead(state)
        times = [e["start_dt"] - lead for e in self._events(state, now, timedelta(hours=24))
                 if e["start_dt"] - lead > now]
        return min(times) if times else None

    def gather(self, cand: Candidate, state: Any) -> dict[str, Any]:
        e = cand.data["event"]
        ev: dict[str, Any] = {
            "title": e["title"], "start": e["start_dt"], "location": compose.clean(e.get("location"), 80),
            "link": _safe_link(e.get("meet_link")), "files": [], "leave_by": None,
        }
        loc = (ev["location"] or "").casefold()
        try:
            places = json.loads(state.conf().get("places") or "[]")
        except ValueError:
            places = []
        for p in places if isinstance(places, list) else []:
            if not isinstance(p, dict):
                continue
            match = str(p.get("match") or p.get("name") or "").casefold()
            travel = p.get("travel_min")
            if match and loc and match in loc and isinstance(travel, (int, float)) and 0 < travel <= 240:
                ev["leave_by"] = e["start_dt"] - timedelta(minutes=float(travel))
                ev["place"] = compose.clean(p.get("name") or match, 40)
                break
        ev["files"] = self._files(e["title"])
        in_app, window = _in_meeting_app(state)
        ev["in_meeting_app"] = in_app
        ev["already_in"] = bool(in_app and e["title"].casefold() in window.casefold())
        return ev

    @staticmethod
    def _files(title: str) -> list[str]:
        words = _words(title)
        if not words:
            return []
        try:
            from hub.tools import file_search
        except ImportError:  # pragma: no cover
            return []
        found: list[str] = []
        for w in words:
            try:
                res = file_search.search(w, include_content=False, max_results=MAX_FILES,
                                         max_seconds=1.5, max_files=2000)
            except Exception:  # noqa: BLE001 - file search is best effort
                log.warning("file_search failed for %r", w, exc_info=True)
                continue
            for m in (res.get("matches") or []) if isinstance(res, dict) and res.get("ok") else []:
                name = str(m.get("path") or "").replace("\\", "/").rsplit("/", 1)[-1]
                if name and name not in found:
                    found.append(compose.clean(name, 60))
            if len(found) >= MAX_FILES:
                break
        return found[:MAX_FILES]

    def compose(self, cand: Candidate, ev: dict[str, Any]) -> Draft | None:
        if ev.get("already_in"):
            return None
        state_now = cand.data["event"]["start_dt"]
        parts = []
        if ev["location"]:
            parts.append(ev["location"] + ".")
        if ev.get("leave_by"):
            parts.append(f"Leave by {compose.clock_text(ev['leave_by'])}" +
                         (f" for {ev['place']}." if ev.get("place") else "."))
        if ev["files"]:
            parts.append(f"{compose.plural(len(ev['files']), 'file')} that may help: {', '.join(ev['files'])}.")
        actions = []
        if ev["link"]:
            actions.append({"id": "open", "label": "Join", "url": ev["link"]})
        actions.append({"id": "dismiss", "label": "Got it"})
        title = compose.render("{t} at {when}", {"t": ev["title"], "when": compose.clock_text(state_now)})
        return Draft(
            title=title, body=" ".join(parts), level="info",
            tier="card" if ev.get("in_meeting_app") else "interrupt",
            why=f"It is on your calendar and starts at {compose.clock_text(state_now)}; "
                "IRIS shows this shortly before so you can get ready.",
            speech=f"{ev['title']} starts at {compose.clock_text(state_now)}.",
            actions=actions, fields={k: v for k, v in ev.items() if k != "start"})
