"""Hub-side sink for what the user did with a proactive card.

Clients send ``{"type":"nudge_feedback","nudge_id","verdict","until"?}`` (dismiss, snooze, useful,
acted, less, never, expired). Rows land in ``nudge_feedback`` so every device shares one answer and
the plays can learn from it (``plays/learning.py``). Snooze is hub-side: the card is stored with
the row and re-published when ``until`` passes (``due_snoozes``), on whichever device is connected.

Tables: ``nudge_feedback(id, nudge_id, play, key, verdict, ts, until, card_json, done)``.
Events: none published here; the runtime calls ``record`` and then ``due_snoozes`` on its tick.
Settings: none.
"""
from __future__ import annotations

import json
import logging
import sqlite3
from datetime import datetime
from typing import Any

from hub import memory
from hub.proactive.clock import Clock

log = logging.getLogger("iris.proactive.feedback")

VERDICTS = frozenset({"dismiss", "snooze", "useful", "acted", "less", "never", "expired", "thumbs_down"})
MAX_SNOOZE_S = 7 * 86400

_SCHEMA = """
CREATE TABLE IF NOT EXISTS nudge_feedback (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    nudge_id  TEXT NOT NULL,
    play      TEXT,
    key       TEXT,
    verdict   TEXT NOT NULL,
    ts        REAL NOT NULL,
    until     REAL,
    card_json TEXT,
    done      INTEGER NOT NULL DEFAULT 0
)
"""


def init_tables(conn: sqlite3.Connection) -> None:
    conn.execute(_SCHEMA)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_nudge_feedback_play ON nudge_feedback(play, ts)")


def _conn() -> sqlite3.Connection:
    conn = memory._connect()
    init_tables(conn)
    return conn


def _parse_until(until: Any, now: float) -> float | None:
    """Accept epoch seconds / epoch milliseconds / ISO string; clamp to (now, now+7d]."""
    if until is None:
        return None
    try:
        if isinstance(until, bool):
            return None
        if isinstance(until, (int, float)):
            value = float(until) / 1000.0 if until > 1e11 else float(until)
        else:
            value = datetime.fromisoformat(str(until).replace("Z", "+00:00")).timestamp()
    except (ValueError, TypeError, OverflowError):
        return None
    if value != value:
        return None
    return min(max(value, now + 1), now + MAX_SNOOZE_S)


def record(nudge_id: str, verdict: str, *, play: str | None = None, key: str | None = None,
           until: Any = None, card: dict | None = None, clock: Clock | None = None) -> dict | None:
    """Store one feedback row. Returns it, or None when the input is invalid."""
    if not isinstance(nudge_id, str) or not nudge_id or len(nudge_id) > 200:
        return None
    if verdict not in VERDICTS:
        return None
    now = (clock or Clock()).time()
    until_ts = _parse_until(until, now) if verdict == "snooze" else None
    if verdict == "snooze" and until_ts is None:
        until_ts = now + 3600  # default snooze: one hour
    if card is not None:
        play = play or card.get("play")
        key = key or card.get("key")
    card_json = json.dumps(card, ensure_ascii=False)[:20000] if (card and verdict == "snooze") else None
    try:
        with _conn() as conn:
            cur = conn.execute(
                "INSERT INTO nudge_feedback (nudge_id, play, key, verdict, ts, until, card_json) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (nudge_id, (play or None), (key or None), verdict, now, until_ts, card_json))
            rid = cur.lastrowid
    except sqlite3.Error:
        log.exception("could not store nudge feedback")
        return None
    return {"id": rid, "nudge_id": nudge_id, "play": play, "key": key, "verdict": verdict,
            "ts": now, "until": until_ts}


def due_snoozes(clock: Clock | None = None) -> list[dict]:
    """Snoozed cards whose time has come. Each is returned once (marked done)."""
    now = (clock or Clock()).time()
    out: list[dict] = []
    try:
        with _conn() as conn:
            rows = conn.execute(
                "SELECT id, nudge_id, card_json FROM nudge_feedback "
                "WHERE verdict = 'snooze' AND done = 0 AND until IS NOT NULL AND until <= ? ORDER BY until",
                (now,)).fetchall()
            for r in rows:
                conn.execute("UPDATE nudge_feedback SET done = 1 WHERE id = ?", (r["id"],))
                try:
                    card = json.loads(r["card_json"]) if r["card_json"] else None
                except ValueError:
                    card = None
                out.append({"nudge_id": r["nudge_id"], "card": card})
    except sqlite3.Error:
        log.exception("due_snoozes failed")
    return out


def pending_snoozes() -> list[dict]:
    """Snoozes still waiting (nudge_id, until): lets a client show 'Snoozed (n)'."""
    try:
        with _conn() as conn:
            rows = conn.execute(
                "SELECT nudge_id, until FROM nudge_feedback WHERE verdict = 'snooze' AND done = 0 "
                "ORDER BY until").fetchall()
        return [{"nudge_id": r["nudge_id"], "until": r["until"]} for r in rows]
    except sqlite3.Error:
        log.exception("pending_snoozes failed")
        return []


def counts(play: str, since_ts: float = 0.0) -> dict[str, int]:
    """verdict -> count for one play."""
    try:
        with _conn() as conn:
            rows = conn.execute(
                "SELECT verdict, COUNT(*) AS n FROM nudge_feedback WHERE play = ? AND ts >= ? GROUP BY verdict",
                (play, since_ts)).fetchall()
        return {r["verdict"]: r["n"] for r in rows}
    except sqlite3.Error:
        log.exception("feedback counts failed")
        return {}
