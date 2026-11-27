"""Daily owner-visible volume: cards per day, and what happens to the overflow (sandbox findings 6 and 7).

One persistent counter (``budget_ledger`` scope ``cards``) counts EVERY card the owner is shown today: attention
cards, confirmation cards and "Working on it" cards. ``proactive_cards_per_day`` (default 12) is the cap.

Over the cap nothing safety-relevant is lost and nothing always-confirm is batched:
  * always-confirm asks (risk outbound/spend/destructive, home security, protected paths, self-governance) ALWAYS get
    their own card, whatever the count (they still count, so the low-priority stuff is what overflows);
  * low-risk asks are NOT shown as a card each: each is recorded in ``held_items`` and the owner gets ONE batch card
    per day ("N low-risk requests are waiting in your digest"); the digest lists them;
  * calls refused only because a daily action / notification budget is spent are recorded the same way (kind
    ``budget``), so the owner can see what was held back.
Duplicate asks (same tool, text and reason) share one card while it is open.
"""
from __future__ import annotations

import logging
import sqlite3
from typing import Any

from hub import memory, settings
from hub.autonomy import budgets

log = logging.getLogger("iris.autonomy.cardbudget")

SCOPE = "cards"
KIND_CARD = "card"            # what attention routes as a card (any source)
KIND_CONFIRM = "confirm"      # approval ("Approve this action?") cards
KIND_NOTE = "working"         # transparency cards
MAX_HELD_TEXT = 200

_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS held_items (
        id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT NOT NULL, day TEXT NOT NULL, kind TEXT NOT NULL,
        tool TEXT NOT NULL DEFAULT '', summary TEXT NOT NULL DEFAULT '', reason TEXT NOT NULL DEFAULT '')""",
)


def init_tables(conn: sqlite3.Connection) -> None:
    for stmt in _SCHEMA:
        conn.execute(stmt)


def _conn() -> sqlite3.Connection:
    conn = memory._connect()
    init_tables(conn)
    return conn


def cap() -> int:
    try:
        return max(0, int(settings.get("proactive_cards_per_day")))
    except Exception:  # noqa: BLE001 - cannot read the cap: use the documented default
        return 12


def cards_today(day: str | None = None) -> int:
    day = day or budgets.today()
    return int(budgets.usage(SCOPE, "", day=day)["actions"])


def note_card(kind: str = KIND_CARD, day: str | None = None) -> int:
    """Count one card shown to the owner today. Never raises."""
    try:
        return int(budgets.charge(SCOPE, "", actions=1, day=day or budgets.today())["actions"])
    except Exception:  # noqa: BLE001 - accounting must not block a card
        log.exception("could not count a card")
        return 0


def over_cap(day: str | None = None) -> bool:
    try:
        return cards_today(day) >= cap()
    except Exception:  # noqa: BLE001 - cannot tell: low-risk items go to the digest (never an always-confirm one)
        return True


def hold(kind: str, tool: str, summary: str, reason: str, *, day: str | None = None) -> int:
    """Record an item held for the digest instead of shown now. Returns how many were held today."""
    day = day or budgets.today()
    from hub import clock as hub_clock
    ts = hub_clock.get().now().isoformat(timespec="seconds")
    text = " ".join(str(summary).split())[:MAX_HELD_TEXT]
    conn = _conn()
    try:
        if conn.execute("SELECT 1 FROM held_items WHERE day=? AND kind=? AND tool=? AND summary=?",
                        (day, kind[:20], tool[:60], text)).fetchone():       # the same ask retried: one line, not many
            return int(conn.execute("SELECT COUNT(*) FROM held_items WHERE day=?", (day,)).fetchone()[0])
        conn.execute("INSERT INTO held_items (ts, day, kind, tool, summary, reason) VALUES (?,?,?,?,?,?)",
                     (ts, day, kind[:20], tool[:60], text, reason[:MAX_HELD_TEXT]))
        conn.commit()
        return int(conn.execute("SELECT COUNT(*) FROM held_items WHERE day=?", (day,)).fetchone()[0])
    finally:
        conn.close()


def held_since(since: str) -> list[dict]:
    conn = _conn()
    try:
        return [dict(r) for r in conn.execute(
            "SELECT id, ts, kind, tool, summary, reason FROM held_items WHERE ts>=? ORDER BY id", (since,)).fetchall()]
    finally:
        conn.close()


def held_today(day: str | None = None) -> int:
    conn = _conn()
    try:
        return int(conn.execute("SELECT COUNT(*) FROM held_items WHERE day=?", (day or budgets.today(),)).fetchone()[0])
    finally:
        conn.close()


class Ledger:
    """``attention.Ledger`` backed by the persistent counters, so every card source shares one daily total."""

    def __init__(self) -> None:
        from hub.autonomy.attention import MemoryLedger
        self._mem = MemoryLedger()             # speech / interrupt counters and the burst window stay in-process

    def interrupts_today(self, day: str) -> int:
        return self._mem.interrupts_today(day)

    def cards_today(self, day: str) -> int:
        return max(self._mem.cards_today(day), cards_today(day))

    def speech_today(self, day: str) -> int:
        return self._mem.speech_today(day)

    def interrupts_since(self, ts: float) -> int:
        return self._mem.interrupts_since(ts)

    def record(self, ts: float, route: Any) -> None:
        self._mem.record(ts, route)
        if getattr(route, "surface", "") in ("speak", "card"):
            from hub.autonomy.attention import _day
            note_card(KIND_CARD, day=_day(ts))
