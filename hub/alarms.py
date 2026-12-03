"""NF-09 alarms (hub side): real alarms the client rings on a chosen device.

The hub is the source of truth for *planning* (calendar-relative recompute, repeat rules, tools) and
pushes a full ``alarm_sync`` snapshot to clients on every change; the client keeps its own local copy
and fires it with a local timer, so a hub hiccup cannot drop an alarm. The hub also publishes an
``alarm`` ring signal when one comes due (a second path, for clients that are connected).

Time rules: alarms are stored as UTC instants but computed from *local wall-clock* times in ``TZ``
(a real zone, so DST is right): a daily 07:00 alarm stays 07:00 across spring-forward / fall-back.

Calendar access is injected (``set_event_provider``) so this module needs no connector and tests use
fakes. Provider contract: ``fn(start: datetime, end: datetime) -> [{"id", "title", "start"(ISO)}]``.
If the calendar fails, alarms are left untouched. If an event is cancelled the alarm is KEPT (the
owner may still want to be up) and a card says so once.
"""
from __future__ import annotations

import logging
import os
import re
import sqlite3
from datetime import date, datetime, time as dtime, timedelta, timezone, tzinfo
from typing import Callable

from hub import events, memory, scheduler
from hub.autonomy import taintscope

log = logging.getLogger("iris.alarms")

RECOMPUTE_EVERY_S = 300
SNOOZE_DEFAULT_MIN = 9
REPEATS = ("daily", "weekdays")


def _default_tz() -> tzinfo:
    name = os.environ.get("IRIS_TZ", "").strip()
    if name:
        try:
            from zoneinfo import ZoneInfo

            return ZoneInfo(name)
        except Exception:  # noqa: BLE001 - bad name / no tzdata: fall back to the system zone
            log.warning("IRIS_TZ=%r not usable; using the system time zone", name)
    return datetime.now().astimezone().tzinfo or timezone.utc


TZ: tzinfo = _default_tz()

EventProvider = Callable[[datetime, datetime], list[dict]]
_provider: EventProvider | None = None
_last_recompute: datetime | None = None


def set_event_provider(fn: EventProvider | None) -> None:
    global _provider, _last_recompute
    _provider = fn
    _last_recompute = None


# ------------------------------------------------------------------ storage

_SCHEMA = """
CREATE TABLE IF NOT EXISTS alarms (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    label          TEXT NOT NULL,
    fire_at        TEXT NOT NULL,
    device         TEXT NOT NULL DEFAULT '',
    status         TEXT NOT NULL DEFAULT 'active',
    repeat         TEXT,
    tod            TEXT,
    event_id       TEXT,
    event_title    TEXT,
    event_start    TEXT,
    minutes_before INTEGER NOT NULL DEFAULT 0,
    event_state    TEXT NOT NULL DEFAULT 'ok',
    created_at     TEXT NOT NULL,
    taint          TEXT NOT NULL DEFAULT 'none'
)
"""


def _conn() -> sqlite3.Connection:
    conn = memory._connect()
    conn.execute(_SCHEMA)
    # taintscope level of the task that stored the label (as timers do): alarm_list marks it from this
    memory._add_column(conn, "alarms", "taint", "TEXT NOT NULL DEFAULT 'none'")
    return conn


def _local(dt: datetime) -> datetime:
    return dt.astimezone(TZ)


def _fmt(dt: datetime) -> str:
    return _local(dt).strftime("%Y-%m-%d %H:%M")


def _public(row: sqlite3.Row | dict) -> dict:
    r = dict(row)
    r["fire_local"] = _fmt(datetime.fromisoformat(r["fire_at"]))
    return r


def list_alarms() -> list[dict]:
    with _conn() as conn:
        rows = conn.execute("SELECT * FROM alarms WHERE status = 'active' ORDER BY fire_at").fetchall()
    return [_public(r) for r in rows]


def _sync() -> None:
    """Full snapshot for clients' local copies."""
    snap = [{"id": a["id"], "label": a["label"], "fire_at": a["fire_at"], "device": a["device"],
             "repeat": a["repeat"]} for a in list_alarms()]
    events.publish("signals", {"type": "alarm_sync", "alarms": snap})


# ------------------------------------------------------------------ time helpers

_TOD = re.compile(r"(?:at\s+)?(\d{1,2}):(\d{2})\s*(am|pm)?", re.I)


def _at(day: date, hh: int, mm: int) -> datetime:
    return datetime.combine(day, dtime(hh, mm), tzinfo=TZ).astimezone(timezone.utc)


def _next_tod(hh: int, mm: int, now: datetime) -> datetime:
    day = _local(now).date()
    cand = _at(day, hh, mm)
    return cand if cand > now else _at(day + timedelta(days=1), hh, mm)


def _parse_when(when: str, now: datetime) -> tuple[datetime, str | None]:
    """(fire instant UTC, 'HH:MM' when it was a time of day). Raises ValueError."""
    if not isinstance(when, str) or not when.strip():
        raise ValueError("when is required")
    text = when.strip().lower()
    m = _TOD.fullmatch(text)
    if m:
        hh, mm = int(m.group(1)), int(m.group(2))
        if m.group(3) == "pm" and hh < 12:
            hh += 12
        if m.group(3) == "am" and hh == 12:
            hh = 0
        if not (0 <= hh < 24 and 0 <= mm < 60):
            raise ValueError("invalid time of day")
        return _next_tod(hh, mm, now), f"{hh:02d}:{mm:02d}"
    return scheduler.parse_when(when, now), None


def _resolve_day(day: str | None, now: datetime) -> date:
    today = _local(now).date()
    text = (day or "tomorrow").strip().lower()
    if text == "today":
        return today
    if text == "tomorrow":
        return today + timedelta(days=1)
    try:
        return date.fromisoformat(text)
    except ValueError:
        raise ValueError(f"day must be 'today', 'tomorrow' or YYYY-MM-DD, got {day!r}") from None


def _event_start(ev: dict) -> datetime:
    dt = datetime.fromisoformat(str(ev["start"]))
    return (dt if dt.tzinfo else dt.replace(tzinfo=TZ)).astimezone(timezone.utc)


def _events_between(start: datetime, end: datetime) -> list[dict]:
    if _provider is None:
        raise LookupError("no calendar connected")
    return list(_provider(start, end))


# ------------------------------------------------------------------ create / cancel

def add(label: str = "Alarm", when: str | None = None, device: str = "", repeat: str | None = None,
        event: str | None = None, day: str | None = None, minutes_before: int = 0,
        now: datetime | None = None) -> dict:
    """Create an alarm at a time (``when``) or relative to a calendar event (``event`` + ``day``)."""
    now = now or datetime.now(timezone.utc)
    label = (label or "Alarm").strip()[:200] or "Alarm"
    if repeat in ("", "none", "once"):
        repeat = None
    if repeat is not None and repeat not in REPEATS:
        return {"ok": False, "error": f"repeat must be one of {', '.join(REPEATS)} or omitted"}
    try:
        minutes_before = int(minutes_before or 0)
    except (TypeError, ValueError):
        return {"ok": False, "error": "minutes_before must be a whole number"}
    if not 0 <= minutes_before <= 24 * 60:
        return {"ok": False, "error": "minutes_before must be between 0 and 1440"}
    ev_id = ev_title = ev_start = tod = None
    try:
        if event:
            if repeat:
                return {"ok": False, "error": "calendar-relative alarms cannot repeat; set one per day"}
            target = _resolve_day(day, now)
            lo, hi = _at(target, 0, 0), _at(target + timedelta(days=1), 0, 0)
            evs = [e for e in _events_between(lo, hi) if lo <= _event_start(e) < hi]
            if event.strip().lower() not in ("first", "next", "any"):
                evs = [e for e in evs if event.strip().lower() in str(e.get("title", "")).lower()]
            evs = [e for e in evs if _event_start(e) - timedelta(minutes=minutes_before) > now]
            if not evs:
                return {"ok": False, "error": f"no matching calendar event on {target.isoformat()}"}
            first = min(evs, key=_event_start)
            ev_id, ev_title, ev_start = str(first.get("id", "")), str(first.get("title", "")), _event_start(first)
            fire = ev_start - timedelta(minutes=minutes_before)
            ev_start = ev_start.isoformat()
        else:
            fire, tod = _parse_when(when or "", now)
            if repeat and not tod:
                return {"ok": False, "error": "a repeating alarm needs a time of day like '07:00'"}
    except LookupError as e:
        return {"ok": False, "error": str(e)}
    except ValueError as e:
        return {"ok": False, "error": str(e)}
    taint = taintscope.creator_level.get()
    with _conn() as conn:
        cur = conn.execute(
            "INSERT INTO alarms (label, fire_at, device, repeat, tod, event_id, event_title, event_start, "
            "minutes_before, created_at, taint) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (label, fire.isoformat(), (device or "").strip()[:100], repeat, tod, ev_id, ev_title, ev_start,
             minutes_before, now.isoformat(), taint))
        aid = cur.lastrowid
    _sync()
    return {"ok": True, "id": aid, "label": label, "fire_at": fire.isoformat(), "fire_local": _fmt(fire),
            "device": device or "", "repeat": repeat, "event_title": ev_title,
            **({"taint": taint} if taint != "none" else {})}


def cancel(alarm_id: int) -> dict:
    with _conn() as conn:
        cur = conn.execute("UPDATE alarms SET status = 'cancelled' WHERE id = ? AND status IN ('active','ringing')",
                           (alarm_id,))
        changed = cur.rowcount > 0
    if not changed:
        return {"ok": False, "error": f"no active alarm with id {alarm_id}"}
    _sync()
    return {"ok": True, "id": alarm_id}


def dismiss(alarm_id: int) -> dict:
    """The owner turned a ringing alarm off. Repeating alarms already hold their next occurrence."""
    with _conn() as conn:
        cur = conn.execute("UPDATE alarms SET status = 'done' WHERE id = ? AND status = 'ringing'", (alarm_id,))
        changed = cur.rowcount > 0
    if not changed:
        return {"ok": False, "error": f"alarm {alarm_id} is not ringing"}
    _sync()
    return {"ok": True, "id": alarm_id}


def snooze(alarm_id: int, minutes: int = SNOOZE_DEFAULT_MIN, now: datetime | None = None) -> dict:
    now = now or datetime.now(timezone.utc)
    try:
        minutes = int(minutes)
    except (TypeError, ValueError):
        return {"ok": False, "error": "minutes must be a whole number"}
    if not 1 <= minutes <= 120:
        return {"ok": False, "error": "snooze must be 1 to 120 minutes"}
    fire = now + timedelta(minutes=minutes)
    with _conn() as conn:
        row = conn.execute("SELECT * FROM alarms WHERE id = ?", (alarm_id,)).fetchone()
        if row is None or row["status"] not in ("ringing", "active"):
            return {"ok": False, "error": f"no alarm with id {alarm_id} to snooze"}
        if row["status"] == "ringing" and not row["repeat"]:
            conn.execute("UPDATE alarms SET status = 'active', fire_at = ? WHERE id = ?", (fire.isoformat(), alarm_id))
            new_id = alarm_id
        else:  # a repeating alarm keeps its schedule; the snooze is its own one-shot
            cur = conn.execute(
                "INSERT INTO alarms (label, fire_at, device, created_at, taint) VALUES (?,?,?,?,?)",
                (row["label"], fire.isoformat(), row["device"], now.isoformat(),
                 # a copy of the label keeps where it came from, including a calendar event's title
                 "strict" if row["event_title"] else row["taint"]))
            new_id = cur.lastrowid
    _sync()
    return {"ok": True, "id": new_id, "fire_at": fire.isoformat(), "fire_local": _fmt(fire)}


# ------------------------------------------------------------------ firing

def _next_occurrence(tod: str, repeat: str, after: datetime) -> datetime:
    hh, mm = (int(x) for x in tod.split(":"))
    day = _local(after).date() + timedelta(days=1)
    while repeat == "weekdays" and day.weekday() >= 5:
        day += timedelta(days=1)
    return _at(day, hh, mm)


def claim_due(now: datetime | None = None) -> list[dict]:
    """Return due alarms and advance them atomically (a crash mid-ring never re-fires a one-shot)."""
    now = now or datetime.now(timezone.utc)
    due: list[dict] = []
    with _conn() as conn:
        rows = conn.execute("SELECT * FROM alarms WHERE status = 'active' AND fire_at <= ? ORDER BY fire_at",
                            (now.isoformat(),)).fetchall()
        for r in rows:
            due.append(_public(r))
            if r["repeat"] and r["tod"]:
                nxt = _next_occurrence(r["tod"], r["repeat"], datetime.fromisoformat(r["fire_at"]))
                while nxt <= now:
                    nxt = _next_occurrence(r["tod"], r["repeat"], nxt)
                conn.execute("UPDATE alarms SET fire_at = ? WHERE id = ?", (nxt.isoformat(), r["id"]))
            else:
                conn.execute("UPDATE alarms SET status = 'ringing' WHERE id = ?", (r["id"],))
    return due


# ------------------------------------------------------------------ calendar recompute

def _card(kind: str, text: str, alarm_id: int) -> None:
    events.publish("signals", {"type": "alarm_card", "kind": kind, "alarm_id": alarm_id, "text": text})


def recompute(now: datetime | None = None) -> list[dict]:
    """Re-read the calendar for event-relative alarms. Returns ``[{"id", "kind"}]`` for each change."""
    now = now or datetime.now(timezone.utc)
    changes: list[dict] = []
    if _provider is None:
        return changes
    with _conn() as conn:
        rows = conn.execute("SELECT * FROM alarms WHERE status = 'active' AND event_id IS NOT NULL "
                            "AND event_state = 'ok'").fetchall()
    for r in rows:
        old_start = datetime.fromisoformat(r["event_start"])
        try:
            evs = _events_between(old_start - timedelta(days=1), old_start + timedelta(days=1))
        except Exception as e:  # noqa: BLE001 - calendar down: leave the alarm exactly as it was
            log.warning("alarm %s: calendar lookup failed: %s", r["id"], e)
            continue
        match = next((e for e in evs if str(e.get("id", "")) == r["event_id"]), None)
        if match is None:
            with _conn() as conn:
                conn.execute("UPDATE alarms SET event_state = 'cancelled' WHERE id = ?", (r["id"],))
            _card("event_cancelled",
                  f"'{r['event_title']}' is no longer on your calendar. Your {_fmt(datetime.fromisoformat(r['fire_at']))} "
                  "alarm is still set; say 'cancel alarm' to remove it.", r["id"])
            changes.append({"id": r["id"], "kind": "event_cancelled"})
            continue
        new_start = _event_start(match)
        if new_start != old_start:
            fire = new_start - timedelta(minutes=r["minutes_before"])
            with _conn() as conn:
                conn.execute("UPDATE alarms SET fire_at = ?, event_start = ?, event_title = ? WHERE id = ?",
                             (fire.isoformat(), new_start.isoformat(), str(match.get("title", r["event_title"])), r["id"]))
            _card("moved", f"'{match.get('title', r['event_title'])}' moved to {_fmt(new_start)}. "
                           f"Your alarm is now {_fmt(fire)}.", r["id"])
            changes.append({"id": r["id"], "kind": "moved"})
    return changes


def tick(now: datetime | None = None) -> list[dict]:
    """One scheduler beat: recompute (throttled), ring what is due, resync clients if anything changed."""
    global _last_recompute
    now = now or datetime.now(timezone.utc)
    changes: list[dict] = []
    if _provider is not None and (_last_recompute is None or (now - _last_recompute).total_seconds() >= RECOMPUTE_EVERY_S):
        _last_recompute = now
        changes = recompute(now)
    fired = claim_due(now)
    for a in fired:
        events.publish("signals", {"type": "alarm", "id": a["id"], "label": a["label"], "device": a["device"],
                                   "fire_at": a["fire_at"]})
    if fired or changes:
        _sync()
    return fired
