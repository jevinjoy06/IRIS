"""A1 Morning briefing: one card at the first activity of the day, not at 07:00 sharp.

Trigger: the user is present (activity in the last 15 min), today's first activity has happened,
``briefing_window`` (default 06:00-11:00) is open, quiet hours are over, once per day.
Absorbs the poller's ``briefing:*`` signal so the old thin 07:00 card never double-fires.
Sections (each skipped when empty, at most 5 lines, no "0 events" filler):
  events today (any registered calendar source), unread mail (if a mail source is wired), schedules due
  today, tasks IRIS finished/failed overnight, hub health (disk/Ollama, only when something is off),
  devices that dropped off, then anything held back overnight (digest items).
Settings: ``briefing_window``. Tables: play_fires (digest items). Events: card with a 'Read it to me' action.
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta
from typing import Any, Callable

from hub.proactive.plays import compose, store
from hub.proactive.plays.base import Candidate, Draft, Play
from hub.proactive.plays.common import parse_ts, task_runs

log = logging.getLogger("iris.plays.morning")
PRESENT_S = 15 * 60
MAX_LINES = 5


class MorningBriefing(Play):
    id = "morning"
    name = "Morning briefing"
    area = "Day rhythm"
    default = "on"
    cooldown_s = 20 * 3600.0
    daily_cap = 1
    max_age_s = 2 * 3600.0
    absorbs = ("briefing:*",)
    subscribes = ()

    def __init__(self, overnight_fn: Callable[[], str | None] | None = None):
        # R10: "Overnight: N done, M need you." from the autonomy journal/approvals (seam for tests)
        self._overnight = overnight_fn or _autonomy_overnight

    def when(self, state: Any, now: datetime) -> list[Candidate]:
        if not state.in_window("briefing_window", "06:00-11:00", now) or state.in_quiet_hours(now):
            return []
        first, last = state.first_activity_today(), state.last_activity()
        if first is None or last is None or (now - last).total_seconds() > PRESENT_S:
            return []
        return [Candidate(key=f"{now.date().isoformat()}", data={"first_activity": first})]

    def gather(self, cand: Candidate, state: Any) -> dict[str, Any]:
        now = state.clock.now()
        ev: dict[str, Any] = {"date": now.date().isoformat()}

        if state.has_calendar():
            events = [e for e in state.calendar_day(fresh=True) if not e["declined"]]
            timed = [e for e in events if not e["all_day"] and e["start_dt"] >= now - timedelta(minutes=30)]
            ev["events"] = [{"title": e["title"], "time": compose.clock_text(e["start_dt"])} for e in timed[:6]]
            ev["all_day"] = [e["title"] for e in events if e["all_day"]][:3]

        mail = state.extra("mail")
        if isinstance(mail, list) and mail:
            senders = []
            for m in mail:
                name = str((m or {}).get("from") or (m or {}).get("sender") or "").split("<")[0].strip().strip('"')
                if name and name not in senders:
                    senders.append(name)
            ev["mail"] = {"count": len(mail), "senders": senders[:3]}

        today = now.date().isoformat()
        due = []
        for s in state.schedules():
            when = parse_ts(s.get("next_run"))
            if when and when.date().isoformat() == today and when >= now:
                due.append(str(s.get("goal") or "")[:60])
        if due:
            ev["schedules"] = due[:5]

        since = (now - timedelta(days=1)).replace(hour=20, minute=0, second=0, microsecond=0)
        runs = task_runs(state.recent_activity(400), since)
        if runs:
            ev["overnight"] = {"done": sum(1 for r in runs if not r["failed"]), "failed": sum(1 for r in runs if r["failed"])}

        sysr = state.system_latest() or {}
        health = []
        disk = _disk_free_pct(sysr)
        if disk is not None and disk < 15:
            health.append(f"disk is low ({disk:.0f}% free)")
        if (sysr.get("ollama") or {}).get("up") is False:
            health.append("Ollama is not running")
        if health:
            ev["health"] = health

        offline = []
        for rec in state.seen_devices().values():
            gone = rec.get("gone_since")
            if not rec.get("connected") and gone and (now - gone) > timedelta(minutes=10) and (now - gone) < timedelta(days=3):
                offline.append(rec["name"])
        if offline:
            ev["offline"] = offline[:3]

        try:
            line = self._overnight()
        except Exception:  # noqa: BLE001 - the autonomy line is optional; the briefing must still fire
            log.warning("overnight line failed", exc_info=True)
            line = None
        if line:
            ev["autonomy"] = line

        digest = state.digest_items(now.timestamp() - 36 * 3600)
        if digest:
            ev["digest"] = [{"id": d["id"], "title": (d.get("why") or {}).get("title") or d["play"]} for d in digest[:5]]
        weather = state.extra("weather")
        if isinstance(weather, str) and weather.strip():
            ev["weather"] = weather.strip()[:80]
        return ev

    def compose(self, cand: Candidate, ev: dict[str, Any]) -> Draft | None:
        lines: list[str] = []
        spoken: list[str] = []
        events = ev.get("events") or []
        if events:
            first = events[0]
            if len(events) == 1:
                lines.append(compose.render("{title} at {time}.", first))
            else:
                lines.append(compose.render("{n} events today, first {title} at {time}.",
                                            {"n": len(events), **first}))
        elif ev.get("all_day"):
            lines.append(compose.render("All day: {t}.", {"t": ", ".join(ev["all_day"])}))
        mail = ev.get("mail")
        if mail:
            who = f", from {', '.join(mail['senders'])}" if mail["senders"] else ""
            lines.append(f"{compose.plural(mail['count'], 'unread email')}{who}.")
        if ev.get("schedules"):
            lines.append(f"{compose.plural(len(ev['schedules']), 'schedule')} due today.")
        ov = ev.get("overnight")
        if ov:
            txt = f"{compose.plural(ov['done'], 'task')} finished overnight"
            if ov["failed"]:
                txt += f", {ov['failed']} failed"
            lines.append(txt + ".")
        if ev.get("autonomy"):
            lines.append(compose.clean(ev["autonomy"], 80))
        if ev.get("health"):
            lines.append(compose.clean("Heads up: " + " and ".join(ev["health"]) + ".", 160))
        if ev.get("offline"):
            lines.append(f"{', '.join(ev['offline'])} offline.")
        digest = ev.get("digest") or []
        extra_ids = [d["id"] for d in digest]
        if digest:
            lines.append(f"Held back overnight: {'; '.join(compose.clean(d['title'], 50) for d in digest[:3])}.")
        if ev.get("weather"):
            lines.append(compose.clean(ev["weather"], 80))

        shown = lines[:MAX_LINES]
        if len(lines) > MAX_LINES:
            shown[-1] = f"And {len(lines) - MAX_LINES + 1} smaller things."
        if not shown:
            shown = ["Nothing pressing this morning."]
        spoken = ["Good morning."] + [s.rstrip(".") + "." for s in shown]
        return Draft(
            title="Good morning", body="\n".join(shown), level="info", tier="card",
            why="You are at your computer for the first time today and a morning briefing is turned on.",
            speech=" ".join(spoken)[:600],
            actions=[{"id": "read", "label": "Read it to me"}, {"id": "dismiss", "label": "Got it"}],
            digest_ids=extra_ids, fields=dict(ev))


def _autonomy_overnight() -> str | None:
    from hub.autonomy import digest
    return digest.overnight_line()


def _disk_free_pct(reading: dict) -> float | None:
    """Free disk % from a SystemSensor reading ({'system': {'disk_percent': used%}})."""
    used = (reading.get("system") or {}).get("disk_percent") if isinstance(reading, dict) else None
    return None if isinstance(used, bool) or not isinstance(used, (int, float)) else 100.0 - float(used)
