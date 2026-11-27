"""Owner review requests (``forge_f4a_requests``): the one-open-request rule, its resolution and its expiry (SA-F4 F-2).

``forge_tools.forge_request_approval`` records a ``pending`` row; the owner paths in ``hub/forge/api.py`` (approve, reject,
retire, demote, for REST and CLI alike) call ``resolve`` so the row is closed and the model may submit the next tool.
Rows older than ``STALE_S`` (7 days) are expired by ``expire_stale`` (called before every count and by maintenance).
Pure sqlite on the forge store's connection; nothing here promotes, approves or changes a tier.
"""
from __future__ import annotations

import logging

log = logging.getLogger("iris.forge.requests")

STALE_S = 7 * 86400.0
DDL = ("CREATE TABLE IF NOT EXISTS forge_f4a_requests (id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL, "
       "hash TEXT NOT NULL, ts REAL NOT NULL, status TEXT NOT NULL DEFAULT 'pending')",)


def ensure(store) -> None:
    with store._lock:
        for stmt in DDL:
            store._db.execute(stmt)


def expire_stale(store, now: float | None = None) -> int:
    """Mark pending rows older than 7 days ``expired``. Returns how many."""
    ensure(store)
    t = store.now() if now is None else now
    with store._lock:
        cur = store._db.execute("UPDATE forge_f4a_requests SET status='expired' WHERE status='pending' AND ts < ?",
                                (t - STALE_S,))
        return cur.rowcount or 0


_OUTCOME = {"approved_per_call": "approved", "approved_for_task": "approved", "trusted": "approved",
            "rejected": "rejected", "retired": "retired", "superseded": "approved"}


def reconcile(store) -> int:
    """F6-2: close every ``pending`` row whose version is no longer ``quarantined`` with the matching outcome (an owner
    decision whose bookkeeping was lost to a crash). Only closes, never opens; a still-quarantined version stays pending, a
    pending row older than 7 days is left to ``expire_stale``. Never raises. Returns how many rows were closed."""
    try:
        ensure(store)
        n = 0
        with store._lock:
            rows = store._db.execute("SELECT id, hash FROM forge_f4a_requests WHERE status='pending'").fetchall()
            for r in rows:
                v = store.get_version(r["hash"])
                if v is not None and v.tier == "quarantined":
                    continue
                outcome = "retired" if v is None else _OUTCOME.get(v.tier, "demoted")
                store._db.execute("UPDATE forge_f4a_requests SET status=? WHERE id=? AND status='pending'", (outcome, r["id"]))
                n += 1
        return n
    except Exception:  # noqa: BLE001
        log.warning("could not reconcile the review requests", exc_info=True)
        return 0


def open_count(store) -> int:
    """Pending rows plus quarantined tools that have no request row at all (F6-3 belt and braces: a crash between the tier
    move and the row insert must still count as an open request). An expired or closed row is a recorded decision, so the
    7-day expiry still frees the model."""
    expire_stale(store)
    with store._lock:
        n = int(store._db.execute("SELECT COUNT(*) FROM forge_f4a_requests WHERE status='pending'").fetchone()[0])
        n += int(store._db.execute(
            "SELECT COUNT(*) FROM forge_versions v WHERE v.tier='quarantined' AND NOT EXISTS ("
            "SELECT 1 FROM forge_f4a_requests r WHERE r.hash=v.hash)").fetchone()[0])
        return n


def is_open(store, hash_: str) -> bool:
    expire_stale(store)
    with store._lock:
        return store._db.execute("SELECT 1 FROM forge_f4a_requests WHERE status='pending' AND hash=?",
                                 (hash_,)).fetchone() is not None


def add(store, name: str, hash_: str) -> None:
    ensure(store)
    with store._lock:
        store._db.execute("INSERT INTO forge_f4a_requests(name, hash, ts) VALUES(?,?,?)", (name, hash_, store.now()))


def add_in_txn(store, name: str, hash_: str) -> None:
    """Insert the row inside the caller's open transaction (``Lifecycle.transition(in_txn=...)``); ``ensure`` ran before."""
    store._db.execute("INSERT INTO forge_f4a_requests(name, hash, ts) VALUES(?,?,?)", (name, hash_, store.now()))


def resolve(store, name: str, status: str) -> int:
    """Close every pending request for ``name`` (the owner decided: ``approved`` / ``rejected`` / ``retired`` / ``demoted``).
    Never raises: a bookkeeping failure must not undo or block the owner's decision."""
    try:
        ensure(store)
        with store._lock:
            cur = store._db.execute("UPDATE forge_f4a_requests SET status=? WHERE status='pending' AND name=?",
                                    (status, name))
            return cur.rowcount or 0
    except Exception:  # noqa: BLE001
        log.warning("could not close the review request for %s", name, exc_info=True)
        return 0
