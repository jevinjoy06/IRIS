"""R2-05 A2: time-blocking planner for open assignments.

``plan_blocks`` is PURE: assignments + busy intervals + constraints + ``now`` in, study blocks out (no clock, no
network, no DB), so tests drive it with fake calendars. It places work earliest-deadline-first into free slots
before each due date, never inside busy time (calendar free/busy, weekly class blocks) or quiet hours (sleep),
caps daily study time, and reports what did not fit. Effort per assignment comes from the study-session ledger
(``estimate_minutes``): courses where the owner's real sessions run long get longer estimates.

Plans are stored in ``study_plans`` (hub DB) so ``plan_week_apply`` can apply exactly what was previewed: the plan
hash is frozen into the approval and re-checked before any calendar event is created.
"""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import time
import uuid
from datetime import datetime, timedelta
from typing import Iterable

from hub import memory

DEFAULT_MINUTES = 90
MIN_BLOCK = 30
MAX_BLOCK = 90
BREAK_MIN = 15
DAY_CAP_MIN = 240
DAY_START_MIN = 9 * 60
DAY_END_MIN = 21 * 60
DUE_BUFFER_MIN = 60                  # finish at least this long before the deadline
MAX_BLOCKS = 20
TITLE_PREFIX = "[IRIS study] "

_SCHEMA = """CREATE TABLE IF NOT EXISTS study_plans (
    id TEXT PRIMARY KEY, created REAL NOT NULL, plan_json TEXT NOT NULL, plan_hash TEXT NOT NULL,
    created_ids TEXT NOT NULL DEFAULT '[]')"""
Interval = tuple[float, float]


# --------------------------------------------------------------------------- effort
def estimate_minutes(course: str, ledger: Iterable[tuple[str, float]] = ()) -> int:
    """Minutes of work to plan for one assignment. ``ledger``: ``(course, minutes)`` of the owner's finished sessions.
    With at least two sessions for the course: twice the average session, 45 to 240; else the default."""
    mins = [m for c, m in ledger if c.strip().lower() == course.strip().lower() and m > 0]
    if len(mins) >= 2:
        return int(max(45, min(240, round(2 * sum(mins) / len(mins) / 5) * 5)))
    return DEFAULT_MINUTES


def ledger_from_db(limit: int = 200) -> list[tuple[str, float]]:
    from hub.study import sessions
    with sessions._conn() as c:
        rows = c.execute("SELECT course, started, ended FROM study_sessions WHERE status='done' AND ended IS NOT NULL "
                         "ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
    return [(r["course"], (r["ended"] - r["started"]) / 60.0) for r in rows]


# --------------------------------------------------------------------------- intervals
def _subtract(free: list[Interval], cut: list[Interval]) -> list[Interval]:
    out = free
    for c0, c1 in sorted(cut):
        nxt: list[Interval] = []
        for f0, f1 in out:
            if c1 <= f0 or c0 >= f1:
                nxt.append((f0, f1))
                continue
            if c0 > f0:
                nxt.append((f0, c0))
            if c1 < f1:
                nxt.append((c1, f1))
        out = nxt
    return out


def parse_quiet(spec: str) -> tuple[int, int] | None:
    m = re.fullmatch(r"\s*(\d{1,2}):(\d{2})\s*-\s*(\d{1,2}):(\d{2})\s*", spec or "")
    if not m:
        return None
    a, b = int(m[1]) * 60 + int(m[2]), int(m[3]) * 60 + int(m[4])
    return (a, b) if 0 <= a < 1440 and 0 <= b < 1440 and a != b else None


def _midnight(ts: float) -> datetime:
    return datetime.fromtimestamp(ts).replace(hour=0, minute=0, second=0, microsecond=0)


def _at(day: datetime, minute: int) -> float:
    return (day + timedelta(minutes=minute)).timestamp()


def _minutes(hhmm: str) -> int | None:
    m = re.fullmatch(r"(\d{1,2}):(\d{2})", str(hhmm).strip())
    return int(m[1]) * 60 + int(m[2]) if m and int(m[1]) < 24 and int(m[2]) < 60 else None


def free_windows(day: datetime, busy: list[Interval], *, quiet: tuple[int, int] | None, classes: list[dict],
                 start_min: int = DAY_START_MIN, end_min: int = DAY_END_MIN) -> list[Interval]:
    """Free intervals of one local day: the study window, minus quiet hours, weekly class blocks and busy time."""
    free = [(_at(day, start_min), _at(day, end_min))]
    cut = list(busy)
    if quiet:
        a, b = quiet
        cut += [(_at(day, 0), _at(day, b)), (_at(day, a), _at(day, 1440))] if a > b else [(_at(day, a), _at(day, b))]
    for cl in classes:
        s, e = _minutes(cl.get("start", "")), _minutes(cl.get("end", ""))
        if cl.get("dow") == day.weekday() and s is not None and e is not None and e > s:
            cut.append((_at(day, s), _at(day, e)))
    return _subtract(free, cut)


# --------------------------------------------------------------------------- the planner
def plan_blocks(assignments: list[dict], busy: list[Interval], now: float, *, ledger: Iterable[tuple[str, float]] = (),
                quiet_hours: str = "23:00-07:30", classes: list[dict] | None = None, days: int = 7,
                day_cap_min: int = DAY_CAP_MIN) -> dict:
    """``{"blocks": [{assignment_id, title, course, start, end, minutes}], "unplaced": [{assignment_id, title,
    missing_min}]}``. Earliest deadline first; blocks of 30-90 minutes with a 15 minute gap; at most ``day_cap_min``
    study minutes per day; nothing inside busy time, class blocks or quiet hours; every block ends before its due
    date minus an hour."""
    ledger = list(ledger)
    quiet = parse_quiet(quiet_hours)
    classes = classes or []
    horizon = now + max(1, min(int(days), 14)) * 86400
    used: dict[str, int] = {}
    taken: list[Interval] = []
    blocks: list[dict] = []
    unplaced: list[dict] = []
    for a in sorted((x for x in assignments if isinstance(x, dict) and x.get("id") is not None),
                    key=lambda x: (x.get("due", 0), x["id"])):
        need = estimate_minutes(str(a.get("course") or ""), ledger)
        last = min(float(a.get("due", horizon)) - DUE_BUFFER_MIN * 60, horizon)
        day = _midnight(now)
        while need >= MIN_BLOCK // 2 and day.timestamp() < last and len(blocks) < MAX_BLOCKS:
            key = day.date().isoformat()
            for f0, f1 in free_windows(day, busy + taken, quiet=quiet, classes=classes):
                f0, f1 = max(f0, now), min(f1, last)
                while need > 0 and f1 - f0 >= MIN_BLOCK * 60 and used.get(key, 0) < day_cap_min \
                        and len(blocks) < MAX_BLOCKS:
                    room = (day_cap_min - used.get(key, 0))
                    length = min(MAX_BLOCK, need, room, int((f1 - f0) // 60))
                    if length < min(MIN_BLOCK, need):
                        break
                    s = f0
                    blocks.append({"assignment_id": a["id"], "title": str(a.get("title") or "")[:120],
                                   "course": str(a.get("course") or "")[:60], "start": s, "end": s + length * 60,
                                   "minutes": length})
                    taken.append((s, s + (length + BREAK_MIN) * 60))
                    used[key] = used.get(key, 0) + length
                    need -= length
                    f0 = s + (length + BREAK_MIN) * 60
            day += timedelta(days=1)
        if need >= MIN_BLOCK // 2:
            unplaced.append({"assignment_id": a["id"], "title": str(a.get("title") or "")[:120], "missing_min": int(need)})
    blocks.sort(key=lambda b: (b["start"], b["assignment_id"]))
    return {"blocks": blocks, "unplaced": unplaced}


# --------------------------------------------------------------------------- plan store (preview -> apply)
def _conn() -> sqlite3.Connection:
    c = memory._connect()
    c.execute(_SCHEMA)
    return c


def plan_hash(blocks: list[dict]) -> str:
    blob = json.dumps([[b["assignment_id"], b["title"], b["course"], round(b["start"]), round(b["end"])]
                       for b in blocks], separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def save_plan(blocks: list[dict], now: float | None = None) -> dict:
    pid = uuid.uuid4().hex[:10]
    for i, b in enumerate(blocks):
        b["bid"] = f"b{i}"
    h = plan_hash(blocks)
    with _conn() as c:
        c.execute("INSERT INTO study_plans (id, created, plan_json, plan_hash) VALUES (?,?,?,?)",
                  (pid, time.time() if now is None else now, json.dumps(blocks), h))
        c.execute("DELETE FROM study_plans WHERE id NOT IN (SELECT id FROM study_plans ORDER BY created DESC LIMIT 20)")
    return {"id": pid, "hash": h}


def get_plan(pid: str) -> dict | None:
    with _conn() as c:
        r = c.execute("SELECT * FROM study_plans WHERE id=?", (str(pid)[:40],)).fetchone()
    if r is None:
        return None
    blocks = json.loads(r["plan_json"])
    return {"id": r["id"], "blocks": blocks, "hash": r["plan_hash"], "created_ids": json.loads(r["created_ids"]),
            "intact": plan_hash(blocks) == r["plan_hash"]}


def mark_created(pid: str, bid: str) -> None:
    with _conn() as c:
        r = c.execute("SELECT created_ids FROM study_plans WHERE id=?", (pid,)).fetchone()
        if r is not None:
            ids = json.loads(r["created_ids"])
            if bid not in ids:
                c.execute("UPDATE study_plans SET created_ids=? WHERE id=?", (json.dumps(ids + [bid]), pid))
