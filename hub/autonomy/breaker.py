"""Loop breaker (autonomy v2, R13, design 5.10): stops runaway unattended behaviour. Deterministic, no model.

    K1 repeat          same (tool, device, args_hash) run unattended > 3x/h across tasks      -> key DENY 6 h
    K2 oscillation     A, inverse(A), A within 30 min (journal inverse match)                -> both keys DENY 6 h
    K3 no progress     3 consecutive episodes, identical checkpoint hash, nothing new         -> goal ``blocked``
    K4 trigger storm   rule hits its cap two days running, or its action re-fires itself      -> rule ``tripped``
    K5 declined re-ask the same approval fingerprint denied twice                             -> no re-ask for 24 h
    K6 retry storm     > 20 executor retries in an hour                                       -> executor pauses 30 min

``install()`` registers ``check`` as the gate's ``breaker`` provider (read on every call, invariant I10). The provider
NEVER affects a user-attended call (it returns ``None`` first, and gate step 1b ignores attended users as well); a
provider that raises makes the gate DENY an unattended call (fail closed). Deny reasons are fixed strings: no tool
arguments (which can carry hostile text) are ever echoed. State lives in table ``breaker``; K1/K2 are derived from the
side-effect journal, so they hold across a restart. Time is ``hub.clock``.
"""
from __future__ import annotations

import json
import logging
import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Any

from hub import clock as hub_clock
from hub import memory
from hub.autonomy import approvals, audit, gate

log = logging.getLogger("iris.autonomy.breaker")

K1_LIMIT = 3                   # a 4th identical unattended run inside the window is refused
K1_WINDOW_S = 3600
K2_WINDOW_S = 1800
TRIP_S = 6 * 3600              # K1 / K2 deny duration
K3_EPISODES = 3
K4_DAYS = 2
K4_TRIP_S = 48 * 3600
K5_DENIALS = 2
K5_HOURS = 24
K6_LIMIT = 20
K6_WINDOW_S = 3600
K6_PAUSE_S = 1800

REASONS = {
    "k1": "loop breaker: this exact action already ran several times this hour",
    "k2": "loop breaker: this action and its undo keep alternating",
    "k5": "loop breaker: you declined this twice; not asking again for 24 hours",
}

_SCHEMA = ("""CREATE TABLE IF NOT EXISTS breaker (key TEXT PRIMARY KEY, kind TEXT NOT NULL,
    count INTEGER NOT NULL DEFAULT 0, window_start TEXT, tripped_until TEXT, last_reason TEXT)""",)


def init_tables(conn: sqlite3.Connection) -> None:
    for stmt in _SCHEMA:
        conn.execute(stmt)


def _now() -> datetime:
    return hub_clock.get().now().astimezone(timezone.utc)


def _ts(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds")


def _conn() -> sqlite3.Connection:
    conn = memory._connect()
    init_tables(conn)
    return conn


def _get(key: str) -> dict | None:
    conn = _conn()
    try:
        r = conn.execute("SELECT * FROM breaker WHERE key=?", (key,)).fetchone()
    finally:
        conn.close()
    return dict(r) if r else None


def _put(key: str, kind: str, *, count: int, window_start: str | None, tripped_until: str | None,
         reason: str | None) -> None:
    conn = _conn()
    try:
        conn.execute("INSERT INTO breaker (key, kind, count, window_start, tripped_until, last_reason) VALUES (?,?,?,?,?,?) "
                     "ON CONFLICT(key) DO UPDATE SET count=excluded.count, window_start=excluded.window_start, "
                     "tripped_until=excluded.tripped_until, last_reason=excluded.last_reason",
                     (key, kind, count, window_start, tripped_until, reason))
        conn.commit()
    finally:
        conn.close()


def _is_tripped(key: str) -> bool:
    row = _get(key)
    return bool(row and row["tripped_until"] and row["tripped_until"] > _ts(_now()))


def _announce(kind: str, key: str, reason: str, **extra: Any) -> None:
    """Audit row + event so the UI/digest can show a line or a card. Never raises."""
    try:
        audit.record("system", "breaker_trip", "breaker", key, detail={"kind": kind, "reason": reason, **extra})
    except Exception:  # noqa: BLE001
        log.exception("breaker audit write failed for %s", key)
    try:
        from hub import events
        events.publish("autonomy", {"breaker": {"kind": kind, "key": key, "reason": reason, **extra}})
    except Exception:  # noqa: BLE001 - observers never break the breaker
        log.debug("breaker event publish failed", exc_info=True)


def trip(key: str, kind: str, seconds: float, reason: str, **extra: Any) -> None:
    prev = _get(key) or {}
    until = _ts(_now() + timedelta(seconds=seconds))
    _put(key, kind, count=prev.get("count") or 0, window_start=prev.get("window_start"), tripped_until=until,
         reason=reason)
    _announce(kind, key, reason, until=until, **extra)


def trips(since: str | None = None) -> list[dict]:
    """Rows currently or recently tripped (for digests and the panel)."""
    conn = _conn()
    try:
        rows = conn.execute("SELECT * FROM breaker WHERE tripped_until IS NOT NULL ORDER BY tripped_until DESC").fetchall()
    finally:
        conn.close()
    return [dict(r) for r in rows if not since or (r["tripped_until"] or "") >= since]


# ------------------------------------------------------------------------------------------ journal-derived K1 / K2

def _recent_unattended(seconds: int) -> list[dict]:
    from hub.autonomy import journal
    since = _ts(_now() - timedelta(seconds=seconds))
    conn = journal._conn()
    try:
        rows = conn.execute("SELECT id, tool, device, args_hash, inverse_json, started_at FROM side_effects "
                            "WHERE initiator != 'user' AND started_at >= ? ORDER BY id", (since,)).fetchall()
    finally:
        conn.close()
    return [dict(r) for r in rows]


def _inverse_hash(row: dict) -> str | None:
    try:
        inv = json.loads(row["inverse_json"]) if row.get("inverse_json") else None
    except json.JSONDecodeError:
        return None
    if not isinstance(inv, dict) or not isinstance(inv.get("tool"), str):
        return None
    args = inv.get("args") if isinstance(inv.get("args"), dict) else {}
    return gate.args_hash_of(inv["tool"], args, row.get("device"))


def _oscillation(h: str) -> set[str] | None:
    """Hashes of an A / inverse(A) / A pattern the candidate ``h`` would extend, within the K2 window."""
    rows = _recent_unattended(K2_WINDOW_S)
    for i, a in enumerate(rows):
        if a["args_hash"] != h:
            continue
        for b in rows[i + 1:]:
            if b["args_hash"] == h:
                continue
            if _inverse_hash(a) == b["args_hash"] or _inverse_hash(b) == a["args_hash"]:
                return {a["args_hash"], b["args_hash"]}
    return None


def check(call: Any, ctx: Any) -> str | None:
    """The gate's ``breaker`` provider: a deny reason when this unattended call is blocked, else ``None``."""
    if getattr(ctx, "user_attended", False):
        return None
    h = getattr(call, "args_hash", "") or gate.args_hash_of(call.tool, getattr(call, "args", None), call.device)
    for kind in ("k1", "k2"):
        if _is_tripped(f"{kind}:{h}"):
            return REASONS[kind]
    if reask_blocked(call.tool, dict(getattr(call, "args", None) or {}), call.device):
        return REASONS["k5"]
    from hub.autonomy import journal
    since = _ts(_now() - timedelta(seconds=K1_WINDOW_S))
    conn = journal._conn()
    try:
        n = conn.execute("SELECT COUNT(*) FROM side_effects WHERE initiator != 'user' AND args_hash=? AND started_at>=?",
                         (h, since)).fetchone()[0]
    finally:
        conn.close()
    if n >= K1_LIMIT:
        trip(f"k1:{h}", "K1", TRIP_S, REASONS["k1"], tool=call.tool, runs=n)
        return REASONS["k1"]
    pair = _oscillation(h)
    if pair:
        for ph in pair:
            trip(f"k2:{ph}", "K2", TRIP_S, REASONS["k2"], tool=call.tool)
        return REASONS["k2"]
    return None


# ----------------------------------------------------------------------------------------------- K3 no progress

def note_episode(goal_id: str, checkpoint_hash: str, progressed: bool = False) -> bool:
    """Record one finished goal episode. True when K3 trips: 3 consecutive episodes with an identical checkpoint hash
    and no new journal row / note. The goal is moved to ``blocked`` (the executor escalates)."""
    key = f"k3:{goal_id}"
    row = _get(key) or {}
    same = (not progressed) and row.get("last_reason") == checkpoint_hash
    count = (row.get("count") or 0) + 1 if same else (0 if progressed else 1)
    tripped = count >= K3_EPISODES
    _put(key, "K3", count=0 if tripped else count, window_start=None, tripped_until=None,
         reason=None if tripped else checkpoint_hash)
    if tripped:
        _announce("K3", key, "no progress in 3 episodes", goal_id=goal_id)
        try:
            from hub.autonomy import goals
            goals.transition(goal_id, "blocked", actor="system", reason="loop breaker K3: no progress in 3 episodes")
        except Exception:  # noqa: BLE001 - terminal/missing goal: the announcement stands
            log.warning("could not block goal %s after K3", goal_id, exc_info=True)
    return tripped


# --------------------------------------------------------------------------------------------- K4 trigger storm

def note_rule_cap(rule_id: str, day: str) -> bool:
    """A rule hit its daily cap on ``day`` (ISO date). True when that is the second day running (K4)."""
    key = f"k4:{rule_id}"
    row = _get(key) or {}
    last = row.get("window_start")
    if last == day:
        return _is_tripped(key)
    consecutive = False
    if last:
        try:
            consecutive = datetime.fromisoformat(day).date() - datetime.fromisoformat(last).date() == timedelta(days=1)
        except ValueError:
            consecutive = False
    count = (row.get("count") or 0) + 1 if consecutive else 1
    _put(key, "K4", count=count, window_start=day, tripped_until=row.get("tripped_until"), reason=row.get("last_reason"))
    if count >= K4_DAYS:
        trip(key, "K4", K4_TRIP_S, "rule hit its daily cap two days running", rule_id=rule_id)
        return True
    return False


def note_rule_refire(rule_id: str) -> bool:
    """A rule's own action re-fired the rule: trip immediately."""
    trip(f"k4:{rule_id}", "K4", K4_TRIP_S, "rule action re-fires the rule", rule_id=rule_id)
    return True


def rule_tripped(rule_id: str) -> bool:
    return _is_tripped(f"k4:{rule_id}")


# ---------------------------------------------------------------------------------------- K5 declined re-ask

def reask_blocked(tool: str, args: dict, device: str | None = None) -> bool:
    """True when this exact approval fingerprint was denied >= twice in the last 24 h (do not ask again)."""
    since = _ts(_now() - timedelta(hours=K5_HOURS))
    conn = memory._connect()
    try:
        approvals.init_tables(conn)
        n = conn.execute("SELECT COUNT(*) FROM approvals WHERE status='denied' AND args_hash=? AND decided_at>=?",
                         (approvals.args_hash(tool, args, device), since)).fetchone()[0]
    finally:
        conn.close()
    return n >= K5_DENIALS


# ------------------------------------------------------------------------------------------ K6 retry storm

def note_retry() -> bool:
    """One executor retry. True when this one tripped K6 (> 20 in an hour): the executor pauses 30 min + a card."""
    key = "k6:global"
    now = _now()
    row = _get(key) or {}
    start = row.get("window_start")
    if not start or start < _ts(now - timedelta(seconds=K6_WINDOW_S)):
        count, start = 1, _ts(now)
    else:
        count = (row.get("count") or 0) + 1
    until = row.get("tripped_until")
    tripped = count > K6_LIMIT and not (until and until > _ts(now))
    if tripped:
        until = _ts(now + timedelta(seconds=K6_PAUSE_S))
        count, start = 0, None
    _put(key, "K6", count=count, window_start=start, tripped_until=until, reason=row.get("last_reason"))
    if tripped:
        _announce("K6", key, "more than 20 executor retries in an hour", until=until)
    return tripped


def executor_paused() -> bool:
    return _is_tripped("k6:global")


# ------------------------------------------------------------------------------------------------ install

def install() -> None:
    gate.register_provider("breaker", check)


def uninstall() -> None:
    if gate._providers.get("breaker") is check:
        gate.register_provider("breaker", None)


def _start(_rt: Any = None) -> None:
    install()


def _stop(_rt: Any = None) -> None:
    uninstall()


COMPONENT = {"name": "breaker", "init_tables": init_tables, "start": _start, "stop": _stop}
