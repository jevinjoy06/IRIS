"""SQLite state for plays.

Tables (created lazily, ``CREATE IF NOT EXISTS``):
  play_fires(id, play, key, ts, day, surface, shadow, why_json, nudge_id, digest_shown)
      every time a play fired, including shadow ("would have said") and deferred digest items
  play_state(play, key, last_fired, count_today, day)    cooldown / daily-cap bookkeeping
  play_config(play, mode, graduated, first_fire, muted_until)   enable / disable / shadow graduation
  play_stats(play, shown, acted, dismissed, snoozed, less, never, expired)   acceptance per play
Settings read elsewhere: ``plays_enabled``, ``plays_disabled``, ``plays_shadow_days``.
"""
from __future__ import annotations

import json
import logging
import sqlite3
from typing import Any

from hub import memory

log = logging.getLogger("iris.plays.store")

_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS play_fires (
        id INTEGER PRIMARY KEY AUTOINCREMENT, play TEXT NOT NULL, key TEXT NOT NULL, ts REAL NOT NULL,
        day TEXT NOT NULL, surface TEXT NOT NULL, shadow INTEGER NOT NULL DEFAULT 0,
        why_json TEXT, nudge_id TEXT, digest_shown INTEGER NOT NULL DEFAULT 0)""",
    "CREATE INDEX IF NOT EXISTS idx_play_fires_day ON play_fires(day, surface)",
    """CREATE TABLE IF NOT EXISTS play_state (
        play TEXT NOT NULL, key TEXT NOT NULL, last_fired REAL, count_today INTEGER NOT NULL DEFAULT 0,
        day TEXT, PRIMARY KEY (play, key))""",
    """CREATE TABLE IF NOT EXISTS play_config (
        play TEXT PRIMARY KEY, mode TEXT, graduated INTEGER NOT NULL DEFAULT 0,
        first_fire REAL, muted_until REAL)""",
    """CREATE TABLE IF NOT EXISTS play_stats (
        play TEXT PRIMARY KEY, shown INTEGER NOT NULL DEFAULT 0, acted INTEGER NOT NULL DEFAULT 0,
        dismissed INTEGER NOT NULL DEFAULT 0, snoozed INTEGER NOT NULL DEFAULT 0,
        less INTEGER NOT NULL DEFAULT 0, never INTEGER NOT NULL DEFAULT 0,
        expired INTEGER NOT NULL DEFAULT 0)""",
)


def init_tables(conn: sqlite3.Connection) -> None:
    for stmt in _SCHEMA:
        conn.execute(stmt)


def conn() -> sqlite3.Connection:
    c = memory._connect()
    init_tables(c)
    return c


def day_of(ts: float) -> str:
    from datetime import datetime
    return datetime.fromtimestamp(ts).strftime("%Y-%m-%d")


# ------------------------------------------------------------------ fires

def record_fire(play: str, key: str, ts: float, surface: str, *, shadow: bool = False,
                why: dict | None = None, nudge_id: str | None = None) -> int:
    day = day_of(ts)
    with conn() as c:
        cur = c.execute(
            "INSERT INTO play_fires (play, key, ts, day, surface, shadow, why_json, nudge_id) "
            "VALUES (?,?,?,?,?,?,?,?)",
            (play, key, ts, day, surface, 1 if shadow else 0,
             json.dumps(why or {}, ensure_ascii=False)[:4000], nudge_id))
        fire_id = int(cur.lastrowid)
        if not shadow and surface != "digest":
            prev = c.execute("SELECT day, count_today FROM play_state WHERE play=? AND key=?",
                             (play, key)).fetchone()
            count = (prev["count_today"] + 1) if prev and prev["day"] == day else 1
            c.execute(
                "INSERT INTO play_state (play, key, last_fired, count_today, day) VALUES (?,?,?,?,?) "
                "ON CONFLICT(play, key) DO UPDATE SET last_fired=excluded.last_fired, "
                "count_today=excluded.count_today, day=excluded.day",
                (play, key, ts, count, day))
        elif shadow:
            c.execute(
                "INSERT INTO play_state (play, key, last_fired, count_today, day) VALUES (?,?,?,0,?) "
                "ON CONFLICT(play, key) DO UPDATE SET last_fired=excluded.last_fired", (play, key, ts, day))
    return fire_id


def last_fired(play: str, key: str) -> float | None:
    with conn() as c:
        row = c.execute("SELECT last_fired FROM play_state WHERE play=? AND key=?", (play, key)).fetchone()
    return row["last_fired"] if row else None


def play_count_today(play: str, day: str) -> int:
    """Live (non-shadow, non-digest) fires of ``play`` on ``day``."""
    with conn() as c:
        row = c.execute("SELECT COUNT(*) AS n FROM play_fires WHERE play=? AND day=? AND shadow=0 "
                        "AND surface != 'digest'", (play, day)).fetchone()
    return int(row["n"])


def fired_today(play: str, key: str, day: str) -> bool:
    with conn() as c:
        row = c.execute("SELECT 1 FROM play_fires WHERE play=? AND key=? AND day=? AND shadow=0 "
                        "AND surface != 'digest' LIMIT 1", (play, key, day)).fetchone()
    return row is not None


def surface_count(surface: str, day: str) -> int:
    with conn() as c:
        row = c.execute("SELECT COUNT(*) AS n FROM play_fires WHERE day=? AND surface=? AND shadow=0",
                        (day, surface)).fetchone()
    return int(row["n"])


def interrupts_since(ts: float) -> int:
    with conn() as c:
        row = c.execute("SELECT COUNT(*) AS n FROM play_fires WHERE ts>=? AND surface='interrupt' "
                        "AND shadow=0", (ts,)).fetchone()
    return int(row["n"])


def speech_count(day: str) -> int:
    with conn() as c:
        row = c.execute("SELECT COUNT(*) AS n FROM play_fires WHERE day=? AND shadow=0 AND "
                        "why_json LIKE '%\"spoken\": true%'", (day,)).fetchone()
    return int(row["n"])


def digest_items(since_ts: float) -> list[dict]:
    with conn() as c:
        rows = c.execute("SELECT id, play, key, ts, why_json FROM play_fires WHERE surface='digest' "
                         "AND shadow=0 AND digest_shown=0 AND ts>=? ORDER BY ts", (since_ts,)).fetchall()
    out = []
    for r in rows:
        try:
            why = json.loads(r["why_json"] or "{}")
        except ValueError:
            why = {}
        out.append({"id": r["id"], "play": r["play"], "key": r["key"], "ts": r["ts"], "why": why})
    return out


def mark_digest_shown(ids: list[int]) -> None:
    if not ids:
        return
    with conn() as c:
        c.executemany("UPDATE play_fires SET digest_shown=1 WHERE id=?", [(int(i),) for i in ids])


def shadow_items(limit: int = 100) -> list[dict]:
    """'IRIS would have said' feed, newest first."""
    with conn() as c:
        rows = c.execute("SELECT id, play, key, ts, why_json FROM play_fires WHERE shadow=1 "
                         "ORDER BY ts DESC LIMIT ?", (limit,)).fetchall()
    out = []
    for r in rows:
        try:
            why = json.loads(r["why_json"] or "{}")
        except ValueError:
            why = {}
        out.append({"id": r["id"], "play": r["play"], "key": r["key"], "ts": r["ts"], "would_have_said": why})
    return out


def fires_for_nudge(nudge_id: str) -> dict | None:
    with conn() as c:
        row = c.execute("SELECT play, key, surface FROM play_fires WHERE nudge_id=? LIMIT 1",
                        (nudge_id,)).fetchone()
    return dict(row) if row else None


# ----------------------------------------------------------------- config

def get_config(play: str) -> dict[str, Any]:
    with conn() as c:
        row = c.execute("SELECT * FROM play_config WHERE play=?", (play,)).fetchone()
    return dict(row) if row else {"play": play, "mode": None, "graduated": 0, "first_fire": None,
                                  "muted_until": None}


def set_config(play: str, **fields: Any) -> None:
    allowed = {"mode", "graduated", "first_fire", "muted_until"}
    bad = set(fields) - allowed
    if bad:
        raise ValueError(f"unknown play_config field {sorted(bad)[0]}")
    with conn() as c:
        c.execute("INSERT OR IGNORE INTO play_config (play) VALUES (?)", (play,))
        for k, v in fields.items():
            c.execute(f"UPDATE play_config SET {k}=? WHERE play=?", (v, play))  # noqa: S608 - k is allow-listed


# ------------------------------------------------------------------ stats

STAT_FIELDS = ("shown", "acted", "dismissed", "snoozed", "less", "never", "expired")


def bump_stat(play: str, field_name: str, n: int = 1) -> None:
    if field_name not in STAT_FIELDS:
        raise ValueError(field_name)
    with conn() as c:
        c.execute("INSERT OR IGNORE INTO play_stats (play) VALUES (?)", (play,))
        c.execute(f"UPDATE play_stats SET {field_name}={field_name}+? WHERE play=?", (n, play))  # noqa: S608


def get_stats(play: str) -> dict[str, int]:
    with conn() as c:
        row = c.execute("SELECT * FROM play_stats WHERE play=?", (play,)).fetchone()
    out = {f: 0 for f in STAT_FIELDS}
    if row:
        out.update({f: row[f] for f in STAT_FIELDS})
    return out
