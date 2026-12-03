"""Capture storage: hub DB table ``captures`` (own ``init_tables``). The owner's own typed words; nothing else.

Status: new -> routed | failed -> undone. The row is the source of truth: a routing failure never loses the text.
"""
from __future__ import annotations

import json
import sqlite3
import time

from hub import memory

MAX_TEXT = 1000
STATUSES = ("new", "routed", "failed", "undone")
SOURCES = ("typed", "voice", "hotkey", "api", "tool")

_SCHEMA = """CREATE TABLE IF NOT EXISTS captures (
    id INTEGER PRIMARY KEY AUTOINCREMENT, created REAL NOT NULL, text TEXT NOT NULL,
    kind TEXT NOT NULL, title TEXT NOT NULL, due TEXT, all_day INTEGER NOT NULL DEFAULT 0,
    has_attendees INTEGER NOT NULL DEFAULT 0, confidence REAL NOT NULL DEFAULT 0, parse_source TEXT NOT NULL DEFAULT 'rules',
    source TEXT NOT NULL DEFAULT 'typed', status TEXT NOT NULL DEFAULT 'new',
    target TEXT, result TEXT, error TEXT, updated REAL NOT NULL, untrusted_source TEXT NOT NULL DEFAULT '')"""


def _conn() -> sqlite3.Connection:
    return memory._connect()


def init_tables() -> None:
    c = _conn()
    c.execute(_SCHEMA)
    memory._add_column(c, "captures", "untrusted_source", "TEXT NOT NULL DEFAULT ''")
    c.execute("CREATE INDEX IF NOT EXISTS captures_created ON captures(created)")
    c.commit()


def _row(r: sqlite3.Row | None) -> dict | None:
    if r is None:
        return None
    d = dict(r)
    d["all_day"], d["has_attendees"] = bool(d["all_day"]), bool(d["has_attendees"])
    try:
        d["result"] = json.loads(d["result"]) if d["result"] else None
    except ValueError:
        d["result"] = None
    return d


def add(text: str, parsed: dict, source: str = "typed", now: float | None = None) -> dict:
    """Store one capture with its parse result; returns the row."""
    init_tables()
    t = str(text or "").strip()[:MAX_TEXT]
    if not t:
        raise ValueError("capture text is empty")
    source = source if source in SOURCES else "typed"
    ts = time.time() if now is None else now
    c = _conn()
    cur = c.execute(
        "INSERT INTO captures(created,text,kind,title,due,all_day,has_attendees,confidence,parse_source,source,updated)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        (ts, t, parsed.get("kind", "note"), str(parsed.get("title") or t)[:300], parsed.get("due"),
         int(bool(parsed.get("all_day"))), int(bool(parsed.get("has_attendees"))),
         float(parsed.get("confidence") or 0), str(parsed.get("source") or "rules"), source, ts))
    c.commit()
    return get(cur.lastrowid)


def get(capture_id: int) -> dict | None:
    init_tables()
    return _row(_conn().execute("SELECT * FROM captures WHERE id=?", (int(capture_id),)).fetchone())


def list_recent(limit: int = 50, status: str | None = None) -> list[dict]:
    init_tables()
    limit = max(1, min(int(limit), 200))
    if status:
        rows = _conn().execute("SELECT * FROM captures WHERE status=? ORDER BY id DESC LIMIT ?", (status, limit))
    else:
        rows = _conn().execute("SELECT * FROM captures ORDER BY id DESC LIMIT ?", (limit,))
    return [_row(r) for r in rows.fetchall()]


def set_status(capture_id: int, status: str, *, target: str | None = None, result: dict | None = None,
               error: str | None = None) -> dict | None:
    if status not in STATUSES:
        raise ValueError(f"unknown capture status {status!r}")
    init_tables()
    c = _conn()
    c.execute("UPDATE captures SET status=?, target=COALESCE(?, target), result=?, error=?, updated=? WHERE id=?",
              (status, target, json.dumps(result) if result is not None else None, (error or None) and error[:300],
               time.time(), int(capture_id)))
    c.commit()
    return get(capture_id)


def set_untrusted(capture_id: int, source: str) -> dict | None:
    """Record that this row's ``error`` quotes an untrusted result of ``source``. A strict mark is never replaced."""
    init_tables()
    c = _conn()
    c.execute("UPDATE captures SET untrusted_source=? WHERE id=? AND untrusted_source IN ('', 'web', 'file', 'voice')",
              (source, int(capture_id)))
    c.commit()
    return get(capture_id)
