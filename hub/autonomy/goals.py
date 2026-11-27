"""Goal store and state machine (design section 4.1). Storage and rules only: the executor is C17.

Tables ``goals`` / ``goal_notes`` / ``goal_runs`` (``init_tables``, registered in ``runtime.COMPONENTS``).

Status machine (anything not listed raises ``IllegalTransition``)::

    proposed  -> active | cancelled
    active    -> waiting | paused | blocked | done | failed | cancelled
    waiting   -> active | paused | blocked | done | failed | cancelled      (wait_kind: time|event|approval|user)
    paused    -> active | cancelled
    blocked   -> active | paused | failed | cancelled
    done, failed, cancelled: terminal

Rules that carry the safety argument:
  * I3/T1: only a user-origin, user-initiated, untainted goal is created ``active``; a proposal, a trigger-made
    goal, an IRIS-initiated goal or any tainted goal starts ``proposed`` and needs ``accept`` (a human action).
  * I9: taint is sticky; it can be raised (none < low < strict) and never lowered, and every ``update`` ignores it.
  * Budgets (``max_episodes``, ``max_steps_total``, ``max_gpu_s``, ``max_wall_h``, ``max_episodes_per_day``,
    ``deadline``) are plain data here: ``budget_status`` says which are exhausted, the executor enforces them.
  * Leases (``claim_lease``/``renew_lease``/``release_lease``/``expired_leases``) so two executors never run one goal
    and a dead one is detectable after a restart.
  * Kill switch: pausing autonomy parks every ``active`` goal as ``paused`` (``paused_by='killswitch'``) and
    resuming restores exactly those; a goal the user paused stays paused.

Events: topic ``goals`` payload ``{"goal": {id, title, status, wait_kind, progress, next_run_at}}`` on every change.
Audit: every transition and creation is recorded (actor ``user``/``iris``/``system``). Time is ``hub.clock``.
REST: hub/autonomy/api_goals.py.
"""
from __future__ import annotations

import json
import math
import logging
import sqlite3
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Mapping

from hub import clock as hub_clock
from hub import events, memory
from hub.autonomy import audit, killswitch

log = logging.getLogger("iris.autonomy.goals")

STATUSES = frozenset({"proposed", "active", "waiting", "paused", "blocked", "done", "failed", "cancelled"})
TERMINAL = frozenset({"done", "failed", "cancelled"})
WAIT_KINDS = frozenset({"time", "event", "approval", "user"})
NOTE_KINDS = frozenset({"progress", "checkpoint", "question", "result", "error", "side_effect", "user", "plan", "verify"})
ORIGINS = frozenset({"user", "proposal", "trigger"})
INITIATORS = frozenset({"user", "iris"})
TAINTS = ("none", "low", "strict")

TRANSITIONS: dict[str, frozenset[str]] = {
    "proposed": frozenset({"active", "cancelled"}),
    "active": frozenset({"waiting", "paused", "blocked", "done", "failed", "cancelled"}),
    "waiting": frozenset({"active", "paused", "blocked", "done", "failed", "cancelled"}),
    "paused": frozenset({"active", "cancelled"}),
    "blocked": frozenset({"active", "paused", "failed", "cancelled"}),
    "done": frozenset(), "failed": frozenset(), "cancelled": frozenset(),
}

DEFAULT_BUDGET = {"max_episodes": 30, "max_steps_total": 300, "max_gpu_s": 1800, "max_wall_h": 24,
                  "max_episodes_per_day": 10, "deadline": None,
                  "max_tokens": 400000, "max_actions": 40, "max_episode_s": 900}
_BUDGET_INTS = {"max_episodes": (1, 1000), "max_steps_total": (1, 20000), "max_gpu_s": (1, 86400),
                "max_wall_h": (1, 24 * 90), "max_episodes_per_day": (1, 200),
                "max_tokens": (1, 100_000_000), "max_actions": (1, 10000), "max_episode_s": (10, 86400)}
SPENT_KEYS = ("episodes", "steps", "gpu_s", "approvals", "tokens", "actions")
MAX_TITLE, MAX_SPEC, MAX_NOTE = 200, 4000, 2000
LEASE_TTL_S = 60

_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS goals (
        id TEXT PRIMARY KEY, title TEXT NOT NULL, spec TEXT NOT NULL DEFAULT '',
        status TEXT NOT NULL, wait_kind TEXT NOT NULL DEFAULT '', paused_by TEXT NOT NULL DEFAULT '',
        origin TEXT NOT NULL DEFAULT 'user', initiator TEXT NOT NULL DEFAULT 'user', taint TEXT NOT NULL DEFAULT 'none',
        provenance_json TEXT NOT NULL DEFAULT '{}', budget_json TEXT NOT NULL DEFAULT '{}',
        spent_json TEXT NOT NULL DEFAULT '{}', check_back_json TEXT NOT NULL DEFAULT '[]',
        next_run_at TEXT, lease_owner TEXT, lease_expires_at TEXT,
        created_at TEXT NOT NULL, updated_at TEXT NOT NULL, finished_at TEXT)""",
    "CREATE INDEX IF NOT EXISTS idx_goals_status ON goals(status, next_run_at)",
    """CREATE TABLE IF NOT EXISTS goal_notes (
        id INTEGER PRIMARY KEY AUTOINCREMENT, goal_id TEXT NOT NULL, ts TEXT NOT NULL, kind TEXT NOT NULL,
        text TEXT NOT NULL DEFAULT '', data_json TEXT NOT NULL DEFAULT '{}')""",
    "CREATE INDEX IF NOT EXISTS idx_goal_notes_goal ON goal_notes(goal_id, id)",
    """CREATE TABLE IF NOT EXISTS goal_runs (
        id INTEGER PRIMARY KEY AUTOINCREMENT, goal_id TEXT NOT NULL, task_id TEXT, started_at TEXT NOT NULL,
        ended_at TEXT, outcome TEXT NOT NULL DEFAULT '', stop_reason TEXT NOT NULL DEFAULT '',
        steps INTEGER NOT NULL DEFAULT 0, gpu_s REAL NOT NULL DEFAULT 0)""",
    "CREATE INDEX IF NOT EXISTS idx_goal_runs_goal ON goal_runs(goal_id, id)",
)


class GoalError(ValueError):
    pass


class IllegalTransition(GoalError):
    pass


class NotFound(GoalError):
    pass


# R06/R07 additive column migrations (table, column, decl); safe to re-run on an existing database.
_COLUMNS = (
    ("goals", "plan_json", "TEXT"), ("goals", "plan_step", "INTEGER"),
    ("goals", "attempt", "INTEGER DEFAULT 0"), ("goals", "replans", "INTEGER DEFAULT 0"),
    ("goals", "backoff_until", "TEXT"), ("goals", "last_checkpoint_hash", "TEXT"), ("goals", "escalated_at", "TEXT"),
    ("goal_runs", "tokens", "INTEGER DEFAULT 0"), ("goal_runs", "actions", "INTEGER DEFAULT 0"),
    ("goal_runs", "model", "TEXT"), ("goal_runs", "phase", "TEXT"),
)


def init_tables(conn: sqlite3.Connection) -> None:
    for stmt in _SCHEMA:
        conn.execute(stmt)
    for table, column, decl in _COLUMNS:
        memory._add_column(conn, table, column, decl)


def _ts(dt: datetime | None = None) -> str:
    return (dt or hub_clock.get().now()).isoformat(timespec="seconds")


def _conn() -> sqlite3.Connection:
    conn = memory._connect()
    init_tables(conn)
    return conn


# --------------------------------------------------------------------------------------- validation helpers

def normalize_budget(raw: "Mapping | None") -> dict:
    """Defaults + overrides; unknown keys, non-ints and out-of-range values raise GoalError."""
    out = dict(DEFAULT_BUDGET)
    for key, val in (raw or {}).items():
        if key == "deadline":
            if val is not None:
                try:
                    datetime.fromisoformat(str(val))
                except ValueError as e:
                    raise GoalError("budget.deadline must be an ISO timestamp") from e
            out[key] = val
        elif key in _BUDGET_INTS:
            lo, hi = _BUDGET_INTS[key]
            if isinstance(val, bool) or not isinstance(val, int) or not lo <= val <= hi:
                raise GoalError(f"budget.{key} must be an integer between {lo} and {hi}")
            out[key] = val
        else:
            raise GoalError(f"unknown budget key {key!r}")
    return out


def _text(value: Any, name: str, limit: int, *, required: bool = False) -> str:
    if not isinstance(value, str):
        raise GoalError(f"{name} must be a string")
    value = value.strip()
    if required and not value:
        raise GoalError(f"{name} is required")
    if len(value) > limit:
        raise GoalError(f"{name} must be at most {limit} characters")
    return value


def _row(r: sqlite3.Row) -> dict:
    d = {k: r[k] for k in r.keys()}
    for k in ("provenance_json", "budget_json", "spent_json", "check_back_json"):
        try:
            d[k[:-5]] = json.loads(d.pop(k) or "null")
        except json.JSONDecodeError:
            d[k[:-5]] = None
    return d


def _publish(goal: dict) -> None:
    progress = ""
    try:
        notes = list_notes(goal["id"], kind="progress", limit=1)
        progress = notes[-1]["text"] if notes else ""
    except Exception:  # noqa: BLE001 - an event is garnish; the state change already happened
        log.debug("progress lookup failed", exc_info=True)
    events.publish("goals", {"goal": {"id": goal["id"], "title": goal["title"], "status": goal["status"],
                                      "wait_kind": goal["wait_kind"], "progress": progress[:200],
                                      "next_run_at": goal["next_run_at"]}})


def _audit(actor: str, action: str, goal: dict, **detail: Any) -> None:
    try:
        audit.record(actor if actor in audit.ACTORS else "system", action, "goal", goal["id"],
                     initiator=goal["initiator"], taint=goal["taint"], detail={"title": goal["title"], **detail})
    except Exception:  # noqa: BLE001 - never lose the goal over a failed audit write, but say so loudly
        log.exception("audit write failed for goal %s", goal.get("id"))


# ------------------------------------------------------------------------------------------------ create/read

def create(title: str, spec: str = "", *, origin: str = "user", initiator: str = "user", taint: str = "none",
           provenance: "Mapping | None" = None, budget: "Mapping | None" = None, check_back: "list | None" = None,
           next_run_at: str | None = None, actor: str | None = None) -> dict:
    """Create a goal. ``active`` only for an untainted user-origin, user-initiated goal; otherwise ``proposed``."""
    if origin not in ORIGINS:
        raise GoalError(f"origin must be one of {sorted(ORIGINS)}")
    if initiator not in INITIATORS:
        raise GoalError(f"initiator must be one of {sorted(INITIATORS)}")
    if taint not in TAINTS:
        raise GoalError(f"taint must be one of {list(TAINTS)}")
    from hub.autonomy import taintscope
    taint = taintscope.worse(taint, taintscope.creator_level.get())      # W3 audit M3: inherit the creator's taint
    title = _text(title, "title", MAX_TITLE, required=True)
    spec = _text(spec or "", "spec", MAX_SPEC)
    if check_back is not None and (not isinstance(check_back, list) or len(check_back) > 20):
        raise GoalError("check_back must be a list of at most 20 entries")
    status = "active" if (origin == "user" and initiator == "user" and taint == "none") else "proposed"
    now = _ts()
    gid = uuid.uuid4().hex[:12]
    conn = _conn()
    try:
        conn.execute(
            "INSERT INTO goals (id, title, spec, status, origin, initiator, taint, provenance_json, budget_json, "
            "spent_json, check_back_json, next_run_at, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (gid, title, spec, status, origin, initiator, taint, json.dumps(dict(provenance or {})),
             json.dumps(normalize_budget(budget)), json.dumps({k: 0 for k in SPENT_KEYS}),
             json.dumps(check_back or []), next_run_at or (now if status == "active" else None), now, now))
        conn.commit()
    finally:
        conn.close()
    goal = get(gid)
    _audit(actor or ("user" if initiator == "user" else "iris"), "goal_create", goal, status=status, origin=origin)
    _publish(goal)
    return goal


def get(goal_id: str) -> dict:
    conn = _conn()
    try:
        r = conn.execute("SELECT * FROM goals WHERE id = ?", (goal_id,)).fetchone()
    finally:
        conn.close()
    if r is None:
        raise NotFound(f"no goal {goal_id!r}")
    return _row(r)


def list_goals(status: "str | None" = None, limit: int = 100) -> list[dict]:
    limit = max(1, min(int(limit), 500))
    conn = _conn()
    try:
        if status:
            if status not in STATUSES:
                raise GoalError(f"unknown status {status!r}")
            rows = conn.execute("SELECT * FROM goals WHERE status = ? ORDER BY created_at DESC, rowid DESC LIMIT ?",
                                (status, limit)).fetchall()
        else:
            rows = conn.execute("SELECT * FROM goals ORDER BY created_at DESC, rowid DESC LIMIT ?", (limit,)).fetchall()
    finally:
        conn.close()
    return [_row(r) for r in rows]


def due(now: datetime | None = None) -> list[dict]:
    """Active goals whose ``next_run_at`` has passed and which have no live lease, earliest first."""
    stamp = _ts(now)
    conn = _conn()
    try:
        rows = conn.execute(
            "SELECT * FROM goals WHERE status = 'active' AND next_run_at IS NOT NULL AND next_run_at <= ? "
            "AND (lease_owner IS NULL OR lease_expires_at IS NULL OR lease_expires_at <= ?) "
            "ORDER BY next_run_at, created_at", (stamp, stamp)).fetchall()
    finally:
        conn.close()
    return [_row(r) for r in rows]


# ----------------------------------------------------------------------------------------------- transitions

def transition(goal_id: str, to: str, *, wait_kind: str = "", actor: str = "system", reason: str = "",
               paused_by: str = "", next_run_at: "str | None" = None) -> dict:
    """Move a goal along the transition table. Raises IllegalTransition / NotFound. Atomic (BEGIN IMMEDIATE)."""
    if to not in STATUSES:
        raise GoalError(f"unknown status {to!r}")
    if to == "waiting":
        if wait_kind not in WAIT_KINDS:
            raise GoalError(f"waiting needs wait_kind in {sorted(WAIT_KINDS)}")
    elif wait_kind:
        raise GoalError("wait_kind only applies to status 'waiting'")
    conn = _conn()
    try:
        conn.execute("BEGIN IMMEDIATE")
        r = conn.execute("SELECT * FROM goals WHERE id = ?", (goal_id,)).fetchone()
        if r is None:
            conn.rollback()
            raise NotFound(f"no goal {goal_id!r}")
        cur = r["status"]
        if to not in TRANSITIONS.get(cur, frozenset()):
            conn.rollback()
            raise IllegalTransition(f"goal {goal_id}: {cur} -> {to} is not allowed")
        now = _ts()
        release = to in TERMINAL or to in ("paused", "blocked", "waiting")
        sets = {"status": to, "wait_kind": wait_kind, "updated_at": now,
                "paused_by": paused_by if to == "paused" else "",
                "finished_at": now if to in TERMINAL else None}
        if release:
            sets["lease_owner"] = None
            sets["lease_expires_at"] = None
        if next_run_at is not None:
            sets["next_run_at"] = next_run_at
        elif to == "active" and cur in ("proposed", "paused", "blocked", "waiting") and not r["next_run_at"]:
            sets["next_run_at"] = now
        elif to in TERMINAL:
            sets["next_run_at"] = None
        conn.execute(f"UPDATE goals SET {', '.join(f'{k} = ?' for k in sets)} WHERE id = ?", (*sets.values(), goal_id))
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    goal = get(goal_id)
    _audit(actor, "goal_transition", goal, **{"from": cur, "to": to, "reason": reason[:200], "wait_kind": wait_kind})
    if to in TERMINAL or to in ("paused", "blocked"):
        try:     # W3 audit L1: a card for a goal that is gone / stopped must not stay approvable
            from hub.autonomy import approvals
            approvals.supersede_goal(goal_id, f"goal_{to}")
        except Exception:  # noqa: BLE001 - never block the transition on housekeeping
            log.warning("could not supersede approvals of goal %s", goal_id, exc_info=True)
    _publish(goal)
    return goal


def accept(goal_id: str, *, actor: str = "user") -> dict:
    """A human accepts a proposed goal (the only way out of ``proposed``)."""
    return transition(goal_id, "active", actor=actor, reason="accepted")


def update(goal_id: str, *, title: "str | None" = None, spec: "str | None" = None, budget: "Mapping | None" = None,
           next_run_at: "str | None" = None, check_back: "list | None" = None, actor: str = "user") -> dict:
    """Edit the mutable fields of a non-terminal goal. Taint, origin, initiator and spent are not editable (I9)."""
    g = get(goal_id)
    if g["status"] in TERMINAL:
        raise IllegalTransition(f"goal {goal_id} is {g['status']}; it cannot be edited")
    sets: dict[str, Any] = {}
    if title is not None:
        sets["title"] = _text(title, "title", MAX_TITLE, required=True)
    if spec is not None:
        sets["spec"] = _text(spec, "spec", MAX_SPEC)
    if budget is not None:
        sets["budget_json"] = json.dumps(normalize_budget({**(g["budget"] or {}), **budget}))
    if next_run_at is not None:
        parsed = datetime.fromisoformat(next_run_at)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        sets["next_run_at"] = _ts(parsed.astimezone(timezone.utc))     # W3 audit L5: due() compares UTC strings
    if check_back is not None:
        if not isinstance(check_back, list) or len(check_back) > 20:
            raise GoalError("check_back must be a list of at most 20 entries")
        sets["check_back_json"] = json.dumps(check_back)
    if not sets:
        return g
    sets["updated_at"] = _ts()
    conn = _conn()
    try:
        conn.execute(f"UPDATE goals SET {', '.join(f'{k} = ?' for k in sets)} WHERE id = ?", (*sets.values(), goal_id))
        conn.commit()
    finally:
        conn.close()
    goal = get(goal_id)
    _audit(actor, "goal_update", goal, fields=sorted(k for k in sets if k != "updated_at"))
    _publish(goal)
    return goal


def clear_taint(goal_id: str, *, actor: str) -> dict:
    """The ONLY way taint goes down: an attended owner action (REST, writer credential). Never called by the executor,
    agent tools or triggers. Audited."""
    g = get(goal_id)
    conn = _conn()
    try:
        conn.execute("UPDATE goals SET taint = 'none', updated_at = ? WHERE id = ?", (_ts(), goal_id))
        conn.commit()
    finally:
        conn.close()
    _audit(actor, "goal_taint_clear", g, **{"from": g["taint"]})
    return get(goal_id)


def raise_taint(goal_id: str, taint: str) -> dict:
    """Taint only ever goes up (none < low < strict)."""
    if taint not in TAINTS:
        raise GoalError(f"taint must be one of {list(TAINTS)}")
    g = get(goal_id)
    if TAINTS.index(taint) <= TAINTS.index(g["taint"]):
        return g
    conn = _conn()
    try:      # one atomic UPDATE: a concurrent writer can never lower strict to low
        conn.execute("UPDATE goals SET taint = ?, updated_at = ? WHERE id = ? AND "
                     "(CASE taint WHEN 'none' THEN 0 WHEN 'low' THEN 1 ELSE 2 END) < ?",
                     (taint, _ts(), goal_id, TAINTS.index(taint)))
        conn.commit()
    finally:
        conn.close()
    return get(goal_id)


# ----------------------------------------------------------------------------------------------- budgets

def spend(goal_id: str, *, episodes: int = 0, steps: int = 0, gpu_s: float = 0.0, approvals: int = 0,
          tokens: int = 0, actions: int = 0) -> dict:
    """Add to ``spent``. Negative amounts are refused (spent never goes down)."""
    inc = {"episodes": episodes, "steps": steps, "gpu_s": gpu_s, "approvals": approvals,
           "tokens": tokens, "actions": actions}
    for k, v in inc.items():
        if isinstance(v, bool) or not isinstance(v, (int, float)):
            raise GoalError(f"spend amount {k!r} must be a number")
        if k == "gpu_s":
            if not math.isfinite(v) or v < 0:
                raise GoalError("spend amount 'gpu_s' must be a finite non-negative number")
        elif not isinstance(v, int) or v < 0:
            raise GoalError(f"spend amount {k!r} must be a non-negative integer")
    conn = _conn()
    try:
        conn.execute("BEGIN IMMEDIATE")
        r = conn.execute("SELECT spent_json FROM goals WHERE id = ?", (goal_id,)).fetchone()
        if r is None:
            conn.rollback()
            raise NotFound(f"no goal {goal_id!r}")
        spent = json.loads(r["spent_json"] or "{}")
        for k in SPENT_KEYS:
            spent[k] = round(float(spent.get(k, 0)) + inc[k], 3) if k == "gpu_s" else int(spent.get(k, 0)) + int(inc[k])
        conn.execute("UPDATE goals SET spent_json = ?, updated_at = ? WHERE id = ?", (json.dumps(spent), _ts(), goal_id))
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    return get(goal_id)


def budget_status(goal: dict, now: datetime | None = None, episodes_today: int = 0) -> dict:
    """``{exhausted: [keys], remaining: {...}}``. ``episodes_today`` comes from ``goal_runs`` (see ``episodes_today``)."""
    b = {**DEFAULT_BUDGET, **(goal.get("budget") or {})}  # goals stored before R06 lack the newer keys
    s = goal.get("spent") or {}
    now = now or hub_clock.get().now()
    rem = {"episodes": b["max_episodes"] - s.get("episodes", 0), "steps": b["max_steps_total"] - s.get("steps", 0),
           "gpu_s": b["max_gpu_s"] - s.get("gpu_s", 0), "episodes_today": b["max_episodes_per_day"] - episodes_today,
           "tokens": b["max_tokens"] - s.get("tokens", 0), "actions": b["max_actions"] - s.get("actions", 0)}
    exhausted = [k for k, v in {"max_episodes": rem["episodes"], "max_steps_total": rem["steps"],
                                "max_gpu_s": rem["gpu_s"], "max_episodes_per_day": rem["episodes_today"],
                                "max_tokens": rem["tokens"], "max_actions": rem["actions"]}.items()
                 if v <= 0]
    try:
        created = datetime.fromisoformat(goal["created_at"])
        if now >= created + timedelta(hours=b["max_wall_h"]):
            exhausted.append("max_wall_h")
        if b.get("deadline") and now >= datetime.fromisoformat(str(b["deadline"])).astimezone(now.tzinfo):
            exhausted.append("deadline")
    except (KeyError, ValueError, TypeError):
        exhausted.append("max_wall_h")  # cannot tell: fail closed
    return {"exhausted": exhausted, "remaining": rem}


def episodes_today(goal_id: str, now: datetime | None = None) -> int:
    now = now or hub_clock.get().now()
    day = now.astimezone().date().isoformat() if now.tzinfo else now.date().isoformat()
    conn = _conn()
    try:
        r = conn.execute("SELECT COUNT(*) AS n FROM goal_runs WHERE goal_id = ? AND substr(started_at, 1, 10) = ?",
                         (goal_id, day)).fetchone()
    finally:
        conn.close()
    return int(r["n"])


# ------------------------------------------------------------------------------------------------ leases

def claim_lease(goal_id: str, owner: str, ttl_s: int = LEASE_TTL_S) -> bool:
    """Take the lease if it is free, expired or already ours. Only ``active`` goals can be leased."""
    now = hub_clock.get().now()
    conn = _conn()
    try:
        conn.execute("BEGIN IMMEDIATE")
        r = conn.execute("SELECT status, lease_owner, lease_expires_at FROM goals WHERE id = ?", (goal_id,)).fetchone()
        if r is None or r["status"] != "active":
            conn.rollback()
            return False
        if r["lease_owner"] and r["lease_owner"] != owner and r["lease_expires_at"] and r["lease_expires_at"] > _ts(now):
            conn.rollback()
            return False
        conn.execute("UPDATE goals SET lease_owner = ?, lease_expires_at = ? WHERE id = ?",
                     (owner, _ts(now + timedelta(seconds=ttl_s)), goal_id))
        conn.commit()
        return True
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def renew_lease(goal_id: str, owner: str, ttl_s: int = LEASE_TTL_S) -> bool:
    """Extend a lease we still hold (and that has not been taken over). False means: stop, you lost it."""
    now = hub_clock.get().now()
    conn = _conn()
    try:
        cur = conn.execute(
            "UPDATE goals SET lease_expires_at = ? WHERE id = ? AND lease_owner = ? AND status = 'active'",
            (_ts(now + timedelta(seconds=ttl_s)), goal_id, owner))
        conn.commit()
        return cur.rowcount == 1
    finally:
        conn.close()


def release_lease(goal_id: str, owner: str) -> None:
    conn = _conn()
    try:
        conn.execute("UPDATE goals SET lease_owner = NULL, lease_expires_at = NULL WHERE id = ? AND lease_owner = ?",
                     (goal_id, owner))
        conn.commit()
    finally:
        conn.close()


def expired_leases(now: datetime | None = None) -> list[dict]:
    """Goals still marked as leased whose lease ran out (the executor died or the hub restarted mid-episode)."""
    stamp = _ts(now)
    conn = _conn()
    try:
        rows = conn.execute("SELECT * FROM goals WHERE lease_owner IS NOT NULL AND lease_expires_at <= ? "
                            "AND status = 'active'", (stamp,)).fetchall()
    finally:
        conn.close()
    return [_row(r) for r in rows]


# ----------------------------------------------------------------------------------------- notes and runs

def add_note(goal_id: str, kind: str, text: str, data: "Mapping | None" = None) -> dict:
    if kind not in NOTE_KINDS:
        raise GoalError(f"note kind must be one of {sorted(NOTE_KINDS)}")
    text = _text(text, "text", MAX_NOTE)
    get(goal_id)  # NotFound
    conn = _conn()
    try:
        cur = conn.execute("INSERT INTO goal_notes (goal_id, ts, kind, text, data_json) VALUES (?,?,?,?,?)",
                           (goal_id, _ts(), kind, text, json.dumps(audit._clip(dict(data or {})))))
        conn.commit()
        nid = cur.lastrowid
        r = conn.execute("SELECT * FROM goal_notes WHERE id = ?", (nid,)).fetchone()
    finally:
        conn.close()
    return _note(r)


def _note(r: sqlite3.Row) -> dict:
    d = {k: r[k] for k in r.keys()}
    try:
        d["data"] = json.loads(d.pop("data_json") or "{}")
    except json.JSONDecodeError:
        d["data"] = {}
    return d


def list_notes(goal_id: str, kind: "str | None" = None, limit: int = 50) -> list[dict]:
    """Oldest first among the newest ``limit`` notes."""
    limit = max(1, min(int(limit), 500))
    conn = _conn()
    try:
        if kind:
            rows = conn.execute("SELECT * FROM goal_notes WHERE goal_id = ? AND kind = ? ORDER BY id DESC LIMIT ?",
                                (goal_id, kind, limit)).fetchall()
        else:
            rows = conn.execute("SELECT * FROM goal_notes WHERE goal_id = ? ORDER BY id DESC LIMIT ?",
                                (goal_id, limit)).fetchall()
    finally:
        conn.close()
    return [_note(r) for r in reversed(rows)]


def start_run(goal_id: str, task_id: str | None = None) -> int:
    get(goal_id)
    conn = _conn()
    try:
        cur = conn.execute("INSERT INTO goal_runs (goal_id, task_id, started_at) VALUES (?,?,?)",
                           (goal_id, task_id, _ts()))
        conn.commit()
        return int(cur.lastrowid)
    finally:
        conn.close()


def finish_run(run_id: int, outcome: str, stop_reason: str = "", steps: int = 0, gpu_s: float = 0.0,
               tokens: int = 0, actions: int = 0, model: str = "", phase: str = "") -> None:
    conn = _conn()
    try:
        conn.execute("UPDATE goal_runs SET ended_at = ?, outcome = ?, stop_reason = ?, steps = ?, gpu_s = ?, "
                     "tokens = ?, actions = ?, model = ?, phase = ? WHERE id = ?",
                     (_ts(), outcome[:40], stop_reason[:40], int(steps), float(gpu_s), int(tokens), int(actions),
                      model[:80] or None, phase[:20] or None, run_id))
        conn.commit()
    finally:
        conn.close()


def list_runs(goal_id: str, limit: int = 50) -> list[dict]:
    conn = _conn()
    try:
        rows = conn.execute("SELECT * FROM goal_runs WHERE goal_id = ? ORDER BY id DESC LIMIT ?",
                            (goal_id, max(1, min(int(limit), 500)))).fetchall()
    finally:
        conn.close()
    return [{k: r[k] for k in r.keys()} for r in reversed(rows)]


# --------------------------------------------------------------------------------------------- kill switch

def pause_for_killswitch() -> list[str]:
    """Park every active goal as paused by the kill switch. Returns the ids."""
    ids = []
    for g in list_goals("active", limit=500):
        try:
            transition(g["id"], "paused", actor="system", reason="autonomy paused", paused_by="killswitch")
            ids.append(g["id"])
        except GoalError:
            log.exception("could not pause goal %s", g["id"])
    return ids


def resume_after_killswitch() -> list[str]:
    ids = []
    for g in list_goals("paused", limit=500):
        if g["paused_by"] != "killswitch":
            continue
        try:
            transition(g["id"], "active", actor="system", reason="autonomy resumed")
            ids.append(g["id"])
        except GoalError:
            log.exception("could not resume goal %s", g["id"])
    return ids


def _start(rt: Any) -> None:
    rt._goals_cbs = (killswitch.on_pause(pause_for_killswitch), killswitch.on_resume(resume_after_killswitch))
    if killswitch.is_paused():  # a hub started while paused must not run goals either
        pause_for_killswitch()


def _stop(rt: Any) -> None:
    for fn in getattr(rt, "_goals_cbs", ()):
        killswitch.remove_callback(fn)
    rt._goals_cbs = ()


COMPONENT = {"name": "goals", "init_tables": init_tables, "start": _start, "stop": _stop}
