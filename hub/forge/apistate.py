"""Persistent owner-approval state (SA-F4 F-6 / LOWER b): the single open review card and the hourly/daily rate limits
live in the forge DB, so a hub restart or a fresh ``python -m hub forge`` process cannot reset them.

Pure sqlite on the store's connection and lock. Time is the caller's ``store.now()`` (monotonic, persisted)."""
from __future__ import annotations

import logging
from typing import Any

log = logging.getLogger("iris.forge.apistate")

_DDL = (
    "CREATE TABLE IF NOT EXISTS forge_f4c_card (id INTEGER PRIMARY KEY CHECK (id = 1), nonce TEXT NOT NULL, name TEXT NOT NULL, "
    "hash TEXT NOT NULL, to_tier TEXT NOT NULL, tier TEXT NOT NULL, pid TEXT NOT NULL, shown_at REAL NOT NULL, "
    "expires_at REAL NOT NULL, wrong INTEGER NOT NULL DEFAULT 0, used INTEGER NOT NULL DEFAULT 0, "
    "proof_spent INTEGER NOT NULL DEFAULT 0)",
    "CREATE TABLE IF NOT EXISTS forge_f4c_rate (id INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT NOT NULL, ts REAL NOT NULL)",
    "CREATE INDEX IF NOT EXISTS forge_f4c_rate_kind ON forge_f4c_rate(kind, ts)",
)
DAY = 86400.0


def ensure(store) -> None:
    if getattr(store, "_f4c_ready", False):
        return
    with store._lock:
        for stmt in _DDL:
            store._db.execute(stmt)
    store._f4c_ready = True


def rate_count(store, kind: str, now: float, window: float) -> int:
    ensure(store)
    with store._lock:
        store._db.execute("DELETE FROM forge_f4c_rate WHERE ts < ?", (now - DAY,))
        return int(store._db.execute("SELECT COUNT(*) FROM forge_f4c_rate WHERE kind=? AND ts > ?",
                                     (kind, now - window)).fetchone()[0])


def rate_add(store, kind: str, now: float) -> None:
    ensure(store)
    with store._lock:
        store._db.execute("INSERT INTO forge_f4c_rate(kind, ts) VALUES(?,?)", (kind, now))


def rate_hit(store, kind: str, limit: int, now: float, window: float) -> bool:
    """Record one event; False (and nothing recorded) when ``limit`` events already happened in ``window``."""
    ensure(store)
    with store._lock:
        if rate_count(store, kind, now, window) >= limit:
            return False
        rate_add(store, kind, now)
        return True


def card_get(store) -> dict[str, Any] | None:
    ensure(store)
    with store._lock:
        r = store._db.execute("SELECT * FROM forge_f4c_card WHERE id=1").fetchone()
    if r is None:
        return None
    return {"nonce": r["nonce"], "name": r["name"], "hash": r["hash"], "to": r["to_tier"], "tier": r["tier"],
            "principal_id": r["pid"], "shown_at": r["shown_at"], "expires_at": r["expires_at"], "wrong": int(r["wrong"]),
            "used": bool(r["used"]), "proof_spent": bool(r["proof_spent"])}


def card_put(store, c: dict[str, Any]) -> None:
    ensure(store)
    with store._lock:
        store._db.execute(
            "INSERT OR REPLACE INTO forge_f4c_card(id, nonce, name, hash, to_tier, tier, pid, shown_at, expires_at, wrong, "
            "used, proof_spent) VALUES(1,?,?,?,?,?,?,?,?,?,?,?)",
            (c["nonce"], c["name"], c["hash"], c["to"], c["tier"], c["principal_id"], c["shown_at"], c["expires_at"],
             int(c["wrong"]), int(c["used"]), int(c["proof_spent"])))


def clear(store) -> None:
    ensure(store)
    with store._lock:
        store._db.execute("DELETE FROM forge_f4c_card")
        store._db.execute("DELETE FROM forge_f4c_rate")
