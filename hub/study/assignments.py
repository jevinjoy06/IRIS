"""R2-05 A1 assignment store and merge.

One ``assignments`` table fed by four sources (feeds, courses, tasks, manual). Items from different sources that
describe the same work collapse on a dedupe key (normalised course + title + due day). Rules: a manual row is never
overwritten by an automatic source, a done/dismissed row is never revived, bad items are skipped not raised.
Owner data only: nothing here leaves the hub. Storage: hub DB via ``memory._connect`` (tests point it at a temp DB).
Time is passed in (``now``) so tests need no clock.
"""
from __future__ import annotations

import re
import sqlite3
import time
from datetime import datetime, timezone

from hub import memory

SOURCES = ("feeds", "courses", "tasks", "manual")
STATUSES = ("open", "done", "dismissed")
_DAY = 86400

_SCHEMA = """CREATE TABLE IF NOT EXISTS assignments (
    id INTEGER PRIMARY KEY AUTOINCREMENT, dedupe_key TEXT NOT NULL UNIQUE, title TEXT NOT NULL,
    course TEXT NOT NULL DEFAULT '', due REAL NOT NULL, source TEXT NOT NULL, source_ref TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'open', notes TEXT NOT NULL DEFAULT '', created REAL NOT NULL, updated REAL NOT NULL)"""


def _conn() -> sqlite3.Connection:
    c = memory._connect()
    c.execute(_SCHEMA)
    return c


def _norm(text: object) -> str:
    return re.sub(r"[^a-z0-9]", "", str(text or "").lower())


def _clean(text: object, n: int) -> str:
    return " ".join(str(text or "").split())[:n]


def _due(v: object) -> float | None:
    if isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return float(v) if v == v and v >= 0 else None
    if isinstance(v, str) and v.strip():
        try:
            d = datetime.fromisoformat(v.strip().replace("Z", "+00:00"))
        except ValueError:
            return None
        if d.tzinfo is None:
            d = d.replace(tzinfo=timezone.utc)
        return d.timestamp()
    return None


def dedupe_key(course: object, title: object, due: float) -> str:
    return f"{_norm(course)}|{_norm(title)}|{int(due // _DAY)}"


def merge(items: list, source: str, *, now: float | None = None) -> dict:
    """Merge normalised items ``{title, due, course?, ref?, notes?}`` from one source."""
    if source not in SOURCES:
        raise ValueError(f"unknown assignment source: {source!r}")
    now = time.time() if now is None else now
    out = {"added": 0, "updated": 0, "skipped": 0}
    with _conn() as c:
        for it in items if isinstance(items, list) else []:
            title = _clean(it.get("title"), 160) if isinstance(it, dict) else ""
            due = _due(it.get("due")) if isinstance(it, dict) else None
            if not title or due is None:
                out["skipped"] += 1
                continue
            course, notes = _clean(it.get("course"), 60), _clean(it.get("notes"), 500)
            ref = _clean(it.get("ref"), 200)
            key = dedupe_key(course, title, due)
            row = c.execute("SELECT id, source, status, notes FROM assignments WHERE dedupe_key=?", (key,)).fetchone()
            if row is None:
                c.execute("INSERT INTO assignments (dedupe_key,title,course,due,source,source_ref,notes,created,updated)"
                          " VALUES (?,?,?,?,?,?,?,?,?)", (key, title, course, due, source, ref, notes, now, now))
                out["added"] += 1
            elif row["source"] != "manual" and row["status"] == "open" and notes and notes != row["notes"]:
                c.execute("UPDATE assignments SET notes=?, updated=? WHERE id=?", (notes, now, row["id"]))
                out["updated"] += 1
    return out


def add_manual(title: str, course: str, due: object, *, notes: str = "", now: float | None = None) -> dict:
    now = time.time() if now is None else now
    t, d = _clean(title, 160), _due(due)
    if not t or d is None:
        return {"ok": False, "error": "an assignment needs a title and a due date"}
    course = _clean(course, 60)
    key = dedupe_key(course, t, d)
    with _conn() as c:
        row = c.execute("SELECT id FROM assignments WHERE dedupe_key=?", (key,)).fetchone()
        if row:
            c.execute("UPDATE assignments SET source='manual', updated=? WHERE id=?", (now, row["id"]))
            return {"ok": True, "id": row["id"], "created": False}
        cur = c.execute("INSERT INTO assignments (dedupe_key,title,course,due,source,notes,created,updated)"
                        " VALUES (?,?,?,?,'manual',?,?,?)", (key, t, course, d, _clean(notes, 500), now, now))
        return {"ok": True, "id": cur.lastrowid, "created": True}


def list_open(*, now: float | None = None, days: int | None = None) -> list[dict]:
    """Open assignments by due date; ``days`` limits to due within that many days of now (overdue included)."""
    now = time.time() if now is None else now
    sql, args = "SELECT * FROM assignments WHERE status='open'", []
    if days is not None:
        sql += " AND due <= ?"
        args.append(now + int(days) * _DAY)
    with _conn() as c:
        return [dict(r) for r in c.execute(sql + " ORDER BY due, id", args)]


def update(aid: int, *, status: str | None = None, due: object = None, title: str | None = None,
           now: float | None = None) -> dict:
    now = time.time() if now is None else now
    if status is not None and status not in STATUSES:
        return {"ok": False, "error": f"status must be one of {', '.join(STATUSES)}"}
    d = None
    if due is not None:
        d = _due(due)
        if d is None:
            return {"ok": False, "error": "that due date is not valid"}
    with _conn() as c:
        if not c.execute("SELECT 1 FROM assignments WHERE id=?", (aid,)).fetchone():
            return {"ok": False, "error": f"no assignment #{aid}"}
        if status is not None:
            c.execute("UPDATE assignments SET status=?, updated=? WHERE id=?", (status, now, aid))
        if d is not None:
            c.execute("UPDATE assignments SET due=?, updated=? WHERE id=?", (d, now, aid))
        if title is not None and _clean(title, 160):
            c.execute("UPDATE assignments SET title=?, updated=? WHERE id=?", (_clean(title, 160), now, aid))
    return {"ok": True}
