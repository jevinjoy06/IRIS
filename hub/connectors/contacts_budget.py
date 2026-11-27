"""Shared search budget for the contacts tools (Google People, Microsoft Graph): anti-enumeration (SA-W3 M3).

``gcontacts_search`` / ``ms_contacts_search`` are lookups, not exports, but nothing in the providers stops a loop of
2-character queries (``aa`` .. ``zz``) from dumping an address book into the model context. Every contacts search
therefore passes :func:`check` first. Limits (all per connector, counters persisted in the hub DB so they survive a
restart; refused calls are not counted):

* ``PER_TASK`` searches in one agent task (keyed by the task scope, else the chat session),
* ``PER_HOUR`` and ``PER_DAY`` searches overall,
* a pattern rule: at most ``SHORT_DISTINCT`` DISTINCT very short queries (``<= SHORT_LEN`` characters) inside
  ``SHORT_WINDOW_S`` seconds. Names are normally typed in full; a run of two-letter prefixes is enumeration.

Refusals are plain language and never mention internals. The query text is stored only as a short normalised key and
pruned after two days.
"""
from __future__ import annotations

import logging
import threading
import time

from hub import memory

log = logging.getLogger("iris.connectors.contacts_budget")

PER_TASK = 8
PER_HOUR = 30
PER_DAY = 100
SHORT_LEN = 3
SHORT_DISTINCT = 3
SHORT_WINDOW_S = 600.0
_KEEP_S = 2 * 86400.0
_lock = threading.Lock()
_ready: set[str] = set()


class ContactsBudgetExceeded(Exception):
    """The search budget refused this lookup. ``str(e)`` is the user-facing explanation."""


def _conn():
    conn = memory._connect()
    key = str(memory._db_path())
    if key not in _ready:
        conn.execute("CREATE TABLE IF NOT EXISTS contacts_budget (connector TEXT NOT NULL, ts REAL NOT NULL, "
                     "task_key TEXT NOT NULL, q TEXT NOT NULL)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_contacts_budget ON contacts_budget(connector, ts)")
        conn.commit()
        _ready.add(key)
    return conn


def _norm(query: str) -> str:
    return " ".join(str(query).casefold().split())[:100]


def current_task_key() -> str:
    """The running task (or, failing that, chat session) of the calling context; '' when unknown."""
    try:
        from hub.agent import risk
        scope = risk.current_scope()
        tid = getattr(scope, "task_id", None)
        if tid:
            return f"task:{tid}"
    except Exception as e:  # noqa: BLE001 - a lookup problem must not disable the other limits
        log.debug("task key lookup failed: %s", type(e).__name__)
    try:
        from hub import events
        sid = events.current_session.get()
        if sid:
            return f"session:{sid}"
    except Exception as e:  # noqa: BLE001
        log.debug("session key lookup failed: %s", type(e).__name__)
    return ""


def check(connector: str, query: str, *, task_key: str | None = None, now: float | None = None) -> None:
    """Record one contacts search or raise :class:`ContactsBudgetExceeded`. Fails CLOSED if the counters cannot be
    read (the lookup is refused rather than left unbounded)."""
    t = time.time() if now is None else now
    key = current_task_key() if task_key is None else task_key
    q = _norm(query)
    with _lock:
        try:
            with _conn() as conn:
                conn.execute("DELETE FROM contacts_budget WHERE ts < ?", (t - _KEEP_S,))
                n_hour = conn.execute("SELECT COUNT(*) FROM contacts_budget WHERE connector=? AND ts>=?",
                                      (connector, t - 3600.0)).fetchone()[0]
                n_day = conn.execute("SELECT COUNT(*) FROM contacts_budget WHERE connector=? AND ts>=?",
                                     (connector, t - 86400.0)).fetchone()[0]
                n_task = conn.execute("SELECT COUNT(*) FROM contacts_budget WHERE connector=? AND task_key=? "
                                      "AND ts>=?", (connector, key, t - 86400.0)).fetchone()[0] if key else 0
                short = {r[0] for r in conn.execute(
                    "SELECT DISTINCT q FROM contacts_budget WHERE connector=? AND ts>=? AND length(q)<=?",
                    (connector, t - SHORT_WINDOW_S, SHORT_LEN))}
                if key and n_task >= PER_TASK:
                    raise ContactsBudgetExceeded(
                        f"This request already looked up contacts {PER_TASK} times. IRIS stops there so it cannot "
                        "read out your whole address book. Ask again in a new request, naming the person.")
                if n_hour >= PER_HOUR:
                    raise ContactsBudgetExceeded(
                        f"Too many contact lookups in the last hour (limit {PER_HOUR}). Try again later.")
                if n_day >= PER_DAY:
                    raise ContactsBudgetExceeded(
                        f"Daily contact lookup limit reached ({PER_DAY}); it resets tomorrow.")
                if len(q) <= SHORT_LEN and q not in short and len(short) >= SHORT_DISTINCT:
                    raise ContactsBudgetExceeded(
                        "That looks like stepping through the address book with very short searches, which IRIS "
                        "does not do. Search for a person's name, email or phone number in full.")
                conn.execute("INSERT INTO contacts_budget (connector, ts, task_key, q) VALUES (?,?,?,?)",
                             (connector, t, key, q))
        except ContactsBudgetExceeded:
            raise
        except Exception as e:  # noqa: BLE001 - fail closed
            log.warning("contacts budget unavailable (%s); refusing the lookup", type(e).__name__)
            raise ContactsBudgetExceeded("Contact lookups are paused because their safety counter is unavailable. "
                                         "Try again shortly.") from None


def reset_for_tests() -> None:
    """Clear the counters (tests share one throwaway DB per session)."""
    with _lock:
        try:
            with _conn() as conn:
                conn.execute("DELETE FROM contacts_budget")
        except Exception as e:  # noqa: BLE001 - tests only
            log.debug("contacts budget reset failed: %s", type(e).__name__)
