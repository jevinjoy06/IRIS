"""NF-03 study sessions and the per-course time ledger.

Only sessions the owner starts are recorded (voice "start a 45-minute block for linear algebra"); no window titles,
no app usage. One session is active at a time. ``focus_until()`` is the local flag the proactive engine can check
to hold non-critical cards (wiring it into hub/proactive is a separate, deferred touch).
Time is passed in (``now``) so tests need no clock. Storage: hub DB via ``memory._connect``.
"""
from __future__ import annotations

import sqlite3
import time
from datetime import datetime, timedelta

from hub import memory

MAX_MINUTES = 8 * 60
DEFAULT_MINUTES = 45

_SCHEMA = """CREATE TABLE IF NOT EXISTS study_sessions (
    id INTEGER PRIMARY KEY AUTOINCREMENT, course_id INTEGER, course TEXT NOT NULL, started REAL NOT NULL,
    planned_min INTEGER NOT NULL, ended REAL, status TEXT NOT NULL DEFAULT 'active', alarm_id INTEGER,
    reflection TEXT)"""


def _conn() -> sqlite3.Connection:
    c = memory._connect()
    c.execute(_SCHEMA)
    return c


def _minutes(v: object) -> int | None:
    if isinstance(v, bool) or not isinstance(v, (int, float)) or v != v:
        return None
    m = int(v)
    return m if 1 <= m <= MAX_MINUTES else None


def active() -> dict | None:
    with _conn() as c:
        r = c.execute("SELECT * FROM study_sessions WHERE status='active' ORDER BY id DESC LIMIT 1").fetchone()
    return dict(r) if r else None


def start(course: str, minutes: object = DEFAULT_MINUTES, *, course_id: int | None = None,
          now: float | None = None) -> dict:
    now = time.time() if now is None else now
    label = " ".join(str(course or "").split())[:80]
    if not label:
        return {"ok": False, "error": "which course is this study block for?"}
    m = _minutes(minutes)
    if m is None:
        return {"ok": False, "error": f"minutes must be a whole number from 1 to {MAX_MINUTES}"}
    cur = active()
    if cur:
        return {"ok": False, "error": f"a study block for {cur['course']} is already running; stop it first"}
    with _conn() as c:
        cid = c.execute("INSERT INTO study_sessions (course_id, course, started, planned_min) VALUES (?,?,?,?)",
                        (course_id, label, now, m)).lastrowid
    return {"ok": True, "id": cid, "course": label, "minutes": m, "ends_at": now + m * 60}


def set_alarm(session_id: int, alarm_id: int | None) -> None:
    with _conn() as c:
        c.execute("UPDATE study_sessions SET alarm_id=? WHERE id=?", (alarm_id, session_id))


def extend(minutes: object, *, now: float | None = None) -> dict:
    m = _minutes(minutes)
    cur = active()
    if cur is None:
        return {"ok": False, "error": "no study block is running"}
    if m is None or cur["planned_min"] + m > MAX_MINUTES:
        return {"ok": False, "error": f"cannot extend by {minutes!r} minutes"}
    with _conn() as c:
        c.execute("UPDATE study_sessions SET planned_min=planned_min+? WHERE id=?", (m, cur["id"]))
    total = cur["planned_min"] + m
    return {"ok": True, "course": cur["course"], "minutes": total, "ends_at": cur["started"] + total * 60}


def stop(reflection: str | None = None, *, now: float | None = None) -> dict:
    """End the active block; the ledger records the time actually spent (capped at 8 h)."""
    now = time.time() if now is None else now
    cur = active()
    if cur is None:
        return {"ok": False, "error": "no study block is running"}
    spent = max(0, min(MAX_MINUTES, round((now - cur["started"]) / 60)))
    note = " ".join(str(reflection or "").split())[:1000] or None
    with _conn() as c:
        c.execute("UPDATE study_sessions SET status='done', ended=?, reflection=? WHERE id=?",
                  (now, note, cur["id"]))
    return {"ok": True, "id": cur["id"], "course": cur["course"], "course_id": cur["course_id"],
            "minutes": spent, "alarm_id": cur["alarm_id"], "reflection": note}


def focus_until() -> float | None:
    """End time of the running block (epoch) or None. Read by the proactive engine to hold non-critical cards."""
    cur = active()
    return cur["started"] + cur["planned_min"] * 60 if cur else None


def week_bounds(now: float, weeks_back: int = 0) -> tuple[float, float]:
    """Local Monday 00:00 to next Monday 00:00 containing ``now`` (shifted back by ``weeks_back`` weeks)."""
    d = datetime.fromtimestamp(now).replace(hour=0, minute=0, second=0, microsecond=0)
    mon = d - timedelta(days=d.weekday()) - timedelta(weeks=max(0, weeks_back))
    return mon.timestamp(), (mon + timedelta(weeks=1)).timestamp()


def weekly_totals(now: float | None = None, weeks_back: int = 0) -> dict:
    now = time.time() if now is None else now
    lo, hi = week_bounds(now, weeks_back)
    with _conn() as c:
        rows = c.execute("SELECT course, started, ended FROM study_sessions "
                         "WHERE status='done' AND started>=? AND started<?", (lo, hi)).fetchall()
    per: dict[str, int] = {}
    for r in rows:
        per[r["course"]] = per.get(r["course"], 0) + max(0, min(MAX_MINUTES, round((r["ended"] - r["started"]) / 60)))
    return {"week_start": datetime.fromtimestamp(lo).date().isoformat(), "minutes_by_course": per,
            "total_minutes": sum(per.values())}
