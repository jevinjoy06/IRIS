"""Approvals (autonomy v2, R04, design 5.2): the human yes that an ``AC`` call needs, bound to the exact call.

    request(...)  -> row        a ``pending`` approval for ONE frozen call (args hash computed here, never supplied)
    decide(id, approve, by)     pending -> approved | denied        (a human action; REST/WS admin only)
    consume(id, tool, args)     approved -> consumed, ONCE, inside the exec window, only for the same args hash
    supersede / expire_due / startup_sweep

State machine (anything else is refused; every change also writes an ``audit_log`` row)::

    pending --approve--> approved --consume<=window--> consumed
       |                    \\--window passes----------> expired
       +--deny--> denied      +--TTL--> expired      +--goal cancelled / args or taint changed--> superseded

Safety argument (I0, I0h, I3, I9; threats T3, T5):
  * the hash is ``gate.args_hash_of`` (tool | device | canonical JSON of the exact args; no folding); ``consume`` recomputes it from the args about to run and a
    mismatch marks the row ``superseded`` (the caller asks again);
  * consume is a single ``BEGIN IMMEDIATE`` transaction: two racing consumers cannot both win (no double consume);
  * ``home_security`` is never ``park`` and is only consumable with ``attended=True`` (I0h);
  * taint on a row is sticky; if the context's taint rose since the ask, consume supersedes instead of running (I9).
Settings (R06 adds them; defaults here match the design): ``approval_exec_window_s`` 120, ``approval_park_h`` 12.
Time is ``hub.clock``. Table ``approvals`` is created by ``init_tables`` (``runtime.COMPONENTS``) and lazily.
"""
from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

from hub import clock as hub_clock
from hub import memory
from hub.autonomy import audit

log = logging.getLogger("iris.autonomy.approvals")

MODES = frozenset({"live", "park"})
STATUSES = frozenset({"pending", "approved", "denied", "expired", "consumed", "superseded"})
TAINTS = ("none", "low", "strict")
LIVE_TTL_S = 90
DEFAULT_EXEC_WINDOW_S = 120
DEFAULT_PARK_H = 12
HOME_SECURITY = "home_security"
MAX_TEXT = 500
MAX_PLAN_EXEC_WINDOW_S = 3600      # a plan-owned approval may stay consumable up to the plan's own life (60 min max)

_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS approvals (id TEXT PRIMARY KEY,
        mode TEXT NOT NULL CHECK (mode IN ('live','park')),
        status TEXT NOT NULL CHECK (status IN ('pending','approved','denied','expired','consumed','superseded')),
        tool TEXT NOT NULL, device TEXT, args_json TEXT NOT NULL, args_hash TEXT NOT NULL, risk TEXT, domain TEXT,
        summary TEXT, preview_json TEXT NOT NULL DEFAULT '{}', taint TEXT NOT NULL DEFAULT 'none',
        provenance_json TEXT NOT NULL DEFAULT '{}', goal_id TEXT, task_id TEXT, rule_id TEXT,
        requested_at TEXT NOT NULL, expires_at TEXT NOT NULL, decided_at TEXT, decided_by TEXT,
        exec_deadline TEXT, consumed_at TEXT, audit_seq INTEGER)""",
    "CREATE INDEX IF NOT EXISTS idx_approvals_status ON approvals(status, expires_at)",
    "CREATE INDEX IF NOT EXISTS idx_approvals_goal ON approvals(goal_id, status)",
)


class ApprovalError(Exception):
    """Base class."""


class NotFound(ApprovalError):
    pass


class IllegalState(ApprovalError):
    """The approval is not in a state that allows the move (also: decide on a row that is no longer pending)."""


class Refused(ApprovalError):
    """consume()/decide() refused; ``reason`` is machine-readable. The caller must not run the call."""

    def __init__(self, reason: str, detail: str = "") -> None:
        super().__init__(f"{reason}: {detail}" if detail else reason)
        self.reason = reason


def init_tables(conn: sqlite3.Connection) -> None:
    for stmt in _SCHEMA:
        conn.execute(stmt)


def _start(_rt: Any = None) -> None:
    startup_sweep()


COMPONENT = {"name": "approvals", "init_tables": init_tables, "start": _start}


# --------------------------------------------------------------------------------------------------- helpers

def _now() -> datetime:
    return hub_clock.get().now().astimezone(timezone.utc)


def _ts(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds")


def _conn() -> sqlite3.Connection:
    conn = memory._connect()
    init_tables(conn)
    return conn


def _setting(key: str, default: Any) -> Any:
    try:
        from hub import settings
        return settings.get(key)
    except Exception:  # noqa: BLE001 - R06 adds the keys; until then (or on a bad store) the design default holds
        return default


def exec_window_s() -> int:
    v = _setting("approval_exec_window_s", DEFAULT_EXEC_WINDOW_S)
    return v if isinstance(v, int) and not isinstance(v, bool) and v > 0 else DEFAULT_EXEC_WINDOW_S


def park_ttl_s() -> float:
    v = _setting("approval_park_h", DEFAULT_PARK_H)
    return (v if isinstance(v, (int, float)) and not isinstance(v, bool) and v > 0 else DEFAULT_PARK_H) * 3600


def taint_rank(taint: Any) -> int:
    """none 0 < low 1 < strict 2; anything unknown counts as strict (fail closed)."""
    return TAINTS.index(taint) if taint in TAINTS else 2


def args_hash(tool: str, args: Any, device: str | None = None) -> str:
    """The frozen-call identity: ``gate.args_hash_of`` (sha256 of the canonical JSON of the EXACT args, no
    whitespace folding, no dropped keys). ``risk.fingerprint`` stays a per-task dedupe key only."""
    from hub.autonomy import gate
    return gate.args_hash_of(tool, args if isinstance(args, dict) else {}, device)


def derive_domain(tool: str, args: Any = None, risk_hint: str | None = None) -> str:
    """The domain of a call, derived from the tool itself (a caller-supplied domain is never trusted).
    ``home_*`` tools and security-looking names are ``home_security`` whatever the caller says."""
    from hub.autonomy import domains
    a = args if isinstance(args, dict) else {}
    try:
        from hub.agent import risk
        level = risk.assess(tool, a)[0]
    except Exception:  # noqa: BLE001 - cannot assess: fall back to the caller's hint, else the strictest class
        level = risk_hint if risk_hint in domains.RISKY_DOMAINS else "destructive"
    if level == "none" and risk_hint in domains.RISKY_DOMAINS:
        level = risk_hint            # the caller may only make the ask stricter
    if tool.startswith("home_") or domains.looks_like_home_security(tool):
        return HOME_SECURITY
    return domains.domain_of(tool, a, level)


def _clip(text: Any) -> str:
    return str(text if text is not None else "")[:MAX_TEXT]


def _row(r: sqlite3.Row | None) -> dict | None:
    if r is None:
        return None
    out = dict(r)
    for key in ("args_json", "preview_json", "provenance_json"):
        try:
            out[key[:-5]] = json.loads(out.pop(key) or "{}")
        except json.JSONDecodeError:
            out[key[:-5]] = {}
    return out


def _audit(actor: str, action: str, row: dict, **detail: Any) -> int:
    return audit.record(actor, action, "approval", row["id"], initiator="user" if actor == "user" else "iris",
                        taint=row.get("taint") or "", detail={
                            "tool": row.get("tool"), "mode": row.get("mode"), "args_hash": row.get("args_hash"),
                            "goal_id": row.get("goal_id"), **detail})


def _audit_safely(actor: str, action: str, row: dict, **detail: Any) -> None:
    """Audit for sweeps/expiry: a failure is logged loudly, the (conservative) state change stands."""
    try:
        _audit(actor, action, row, **detail)
    except Exception:  # noqa: BLE001
        log.exception("audit write failed for approval %s (%s)", row.get("id"), action)


# --------------------------------------------------------------------------------------------- waiters (live)

_waiters: dict[str, list[asyncio.Future]] = {}


def _notify(approval_id: str, status: str) -> None:
    for fut in _waiters.pop(approval_id, []):
        try:
            fut.get_loop().call_soon_threadsafe(lambda f=fut: f.done() or f.set_result(status))
        except RuntimeError:  # loop already closed
            log.debug("approval waiter loop closed for %s", approval_id)


async def await_decision(approval_id: str, timeout_s: float | None = None) -> str:
    """Live mode: wait for the human. Returns the final status; a timeout marks the row ``expired`` (= deny)."""
    row = get(approval_id)
    if row["status"] != "pending":
        return row["status"]
    fut: asyncio.Future = asyncio.get_running_loop().create_future()
    _waiters.setdefault(approval_id, []).append(fut)
    try:
        return await asyncio.wait_for(fut, timeout_s if timeout_s is not None else LIVE_TTL_S)
    except asyncio.TimeoutError:
        expire(approval_id)
        return get(approval_id)["status"]
    finally:
        waiting = _waiters.get(approval_id)
        if waiting and fut in waiting:
            waiting.remove(fut)


# ------------------------------------------------------------------------------------------------- operations

def request(*, mode: str, tool: str, args: dict, device: str | None = None, risk: str | None = None,
            domain: str | None = None, summary: str = "", preview: dict | None = None, taint: str = "none",
            provenance: dict | None = None, goal_id: str | None = None, task_id: str | None = None,
            rule_id: str | None = None, ttl_s: float | None = None, exec_deadline_s: int | None = None,
            plan_id: str | None = None) -> dict:
    """Create (or return the identical still-pending) approval for one frozen call.

    A pending/approved row of the same goal+tool+device with a DIFFERENT hash is ``superseded`` (the ask changed).
    ``home_security`` + ``park`` raises ``ValueError`` (I0h: unattended requests become a nudge, never a parked ask).
    ``plan_id`` / ``exec_deadline_s`` (plan-then-approve): the row belongs to a plan, is ``live`` only, never
    ``home_security``, and its exec window after ``decide`` is ``exec_deadline_s`` (1..3600) instead of the default.
    Both are stored in ``provenance_json`` by THIS function; a caller-supplied provenance cannot set them.
    """
    if mode not in MODES:
        raise ValueError(f"mode must be one of {sorted(MODES)}")
    if not isinstance(tool, str) or not tool.strip():
        raise ValueError("tool is required")
    if not isinstance(args, dict):
        raise ValueError("args must be an object")
    domain = derive_domain(tool, args, risk)          # never trust the caller's domain (I0h)
    if mode == "park" and domain == HOME_SECURITY:
        raise ValueError("home_security approvals are never parked (attended confirm only)")
    prov = {k: v for k, v in (provenance or {}).items() if k not in ("plan_id", "exec_deadline_s")}
    if plan_id is not None or exec_deadline_s is not None:
        if mode != "live":
            raise ValueError("plan approvals are live only")
        if domain == HOME_SECURITY:
            raise ValueError("home_security is never covered by a plan")
        if (not isinstance(exec_deadline_s, int) or isinstance(exec_deadline_s, bool)
                or not 0 < exec_deadline_s <= MAX_PLAN_EXEC_WINDOW_S):
            raise ValueError(f"exec_deadline_s must be 1..{MAX_PLAN_EXEC_WINDOW_S}")
        if not isinstance(plan_id, str) or not plan_id.strip() or len(plan_id) > 64:
            raise ValueError("plan_id is required with exec_deadline_s")
        prov["plan_id"], prov["exec_deadline_s"] = plan_id, exec_deadline_s
    taint = taint if taint in TAINTS else "strict"
    digest = args_hash(tool, args, device)
    now = _now()
    ttl = ttl_s if ttl_s is not None else (LIVE_TTL_S if mode == "live" else park_ttl_s())
    if ttl <= 0:
        raise ValueError("ttl_s must be positive")
    args_json = json.dumps(args, sort_keys=True, default=str)
    superseded: list[dict] = []
    conn = _conn()
    try:
        conn.execute("BEGIN IMMEDIATE")
        if goal_id:
            same = conn.execute("SELECT * FROM approvals WHERE goal_id=? AND tool=? AND IFNULL(device,'')=? "
                                "AND status IN ('pending','approved')", (goal_id, tool, device or "")).fetchall()
            for r in same:
                if r["args_hash"] == digest and r["status"] == "pending" and r["mode"] == mode:
                    conn.rollback()
                    return _row(r)  # type: ignore[return-value]
                if r["args_hash"] != digest:
                    conn.execute("UPDATE approvals SET status='superseded' WHERE id=?", (r["id"],))
                    superseded.append(_row(r))  # type: ignore[arg-type]
        aid = uuid.uuid4().hex
        conn.execute(
            "INSERT INTO approvals (id, mode, status, tool, device, args_json, args_hash, risk, domain, summary, "
            "preview_json, taint, provenance_json, goal_id, task_id, rule_id, requested_at, expires_at) "
            "VALUES (?,?,'pending',?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (aid, mode, tool, device, args_json, digest, risk, domain, _clip(summary),
             json.dumps(preview or {}, default=str), taint, json.dumps(prov, default=str), goal_id,
             task_id, rule_id, _ts(now), _ts(now + timedelta(seconds=ttl))))
        if goal_id and taint != "none":   # same transaction: a goal is never less tainted than its parked ask (I9)
            try:
                conn.execute("UPDATE goals SET taint=?, updated_at=? WHERE id=? AND "
                             "(CASE taint WHEN 'none' THEN 0 WHEN 'low' THEN 1 ELSE 2 END) < ?",
                             (taint, _ts(now), goal_id, TAINTS.index(taint)))
            except sqlite3.OperationalError:      # no goals table (component used standalone): nothing to raise
                pass
        conn.commit()
        row = _row(conn.execute("SELECT * FROM approvals WHERE id=?", (aid,)).fetchone())
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    assert row is not None
    for old in superseded:
        _audit_safely("iris", "approval_superseded", old, reason="args_changed", replaced_by=row["id"])
        _notify(old["id"], "superseded")
    seq = _audit("iris", "approval_requested", row, risk=risk, domain=domain)
    conn = _conn()
    try:
        conn.execute("UPDATE approvals SET audit_seq=? WHERE id=?", (seq, row["id"]))
        conn.commit()
    finally:
        conn.close()
    row["audit_seq"] = seq
    return row


def get(approval_id: str) -> dict:
    conn = _conn()
    try:
        row = _row(conn.execute("SELECT * FROM approvals WHERE id=?", (approval_id,)).fetchone())
    finally:
        conn.close()
    if row is None:
        raise NotFound(f"approval {approval_id} not found")
    return row


def list_approvals(status: str | None = None, limit: int = 100) -> list[dict]:
    if status is not None and status not in STATUSES:
        raise ValueError(f"status must be one of {sorted(STATUSES)}")
    limit = max(1, min(int(limit), 500))
    conn = _conn()
    try:
        if status:
            rows = conn.execute("SELECT * FROM approvals WHERE status=? ORDER BY requested_at DESC, rowid DESC LIMIT ?",
                                (status, limit))
        else:
            rows = conn.execute("SELECT * FROM approvals ORDER BY requested_at DESC, rowid DESC LIMIT ?", (limit,))
        return [_row(r) for r in rows.fetchall()]  # type: ignore[misc]
    finally:
        conn.close()


def denied_for_goal(goal_id: str) -> list[dict]:
    """EVERY approval the owner declined for this goal (no row limit: a global LIMIT would let 500 newer declines elsewhere
    push this goal's decline out of view and let it finish ``done``; review 2026-11-20, S2)."""
    conn = _conn()
    try:
        rows = conn.execute("SELECT * FROM approvals WHERE status='denied' AND goal_id=? ORDER BY rowid", (goal_id,))
        return [_row(r) for r in rows.fetchall()]  # type: ignore[misc]
    finally:
        conn.close()


def decide(approval_id: str, approve: bool, by: str) -> dict:
    """A human answer. ``approve`` must be literally ``True`` to approve (anything else denies: fail closed).

    Raises ``NotFound`` / ``IllegalState`` (already decided, superseded, consumed ...) / ``Refused('expired')``.
    Approving sets ``exec_deadline = now + approval_exec_window_s``.
    """
    if not isinstance(by, str) or not by.strip():
        raise ValueError("decided_by is required")
    approve = approve is True
    now = _now()
    conn = _conn()
    expired_row = None
    try:
        conn.execute("BEGIN IMMEDIATE")
        r = conn.execute("SELECT * FROM approvals WHERE id=?", (approval_id,)).fetchone()
        if r is None:
            conn.rollback()
            raise NotFound(f"approval {approval_id} not found")
        if r["status"] != "pending":
            conn.rollback()
            raise IllegalState(f"approval is {r['status']}, not pending")
        if r["expires_at"] <= _ts(now):
            conn.execute("UPDATE approvals SET status='expired' WHERE id=?", (approval_id,))
            expired_row = _row(r)
        elif approve:
            window = exec_window_s()
            try:        # plan-owned rows carry their own (longer, capped) window; set only by request()
                own = json.loads(r["provenance_json"] or "{}").get("exec_deadline_s")
                if isinstance(own, int) and not isinstance(own, bool) and 0 < own <= MAX_PLAN_EXEC_WINDOW_S:
                    window = own
            except (json.JSONDecodeError, AttributeError):
                pass
            conn.execute("UPDATE approvals SET status='approved', decided_at=?, decided_by=?, exec_deadline=? "
                         "WHERE id=? AND status='pending'",
                         (_ts(now), by[:120], _ts(now + timedelta(seconds=window)), approval_id))
        else:
            conn.execute("UPDATE approvals SET status='denied', decided_at=?, decided_by=? "
                         "WHERE id=? AND status='pending'", (_ts(now), by[:120], approval_id))
        conn.commit()
    except ApprovalError:
        raise
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    if expired_row is not None:
        _audit_safely("system", "approval_expired", expired_row, reason="ttl")
        _notify(approval_id, "expired")
        raise Refused("expired", "the approval request timed out before it was answered")
    row = get(approval_id)
    _audit("user", "approval_" + row["status"], row, decided_by=by[:120])
    _notify(approval_id, row["status"])
    return row


def consume(approval_id: str, *, tool: str, args: dict, device: str | None = None, attended: bool = False,
            taint: str = "none") -> dict:
    """Spend an approval for the call about to run. Returns the ``consumed`` row or raises ``Refused(reason)``.

    Reasons: ``not_found`` ``not_approved`` ``already_consumed`` ``expired`` (past the exec window; the row becomes
    ``expired``) ``args_changed`` / ``tool_changed`` / ``taint_raised`` (row becomes ``superseded``; ask again)
    ``not_attended`` (home_security without ``attended``; row untouched).
    """
    now = _now()
    taint = taint if taint in TAINTS else "strict"
    outcome: tuple[str, str] | None = None  # (reason, new status or '')
    conn = _conn()
    try:
        conn.execute("BEGIN IMMEDIATE")
        r = conn.execute("SELECT * FROM approvals WHERE id=?", (approval_id,)).fetchone()
        if r is None:
            conn.rollback()
            raise Refused("not_found", approval_id)
        status = r["status"]
        if status == "consumed":
            outcome = ("already_consumed", "")
        elif status != "approved":
            outcome = ("not_approved", "")
        elif (r["domain"] == HOME_SECURITY or derive_domain(tool, args) == HOME_SECURITY) and not attended:
            outcome = ("not_attended", "")
        elif not r["exec_deadline"] or r["exec_deadline"] < _ts(now):
            outcome = ("expired", "expired")
        elif r["tool"] != tool or (r["device"] or "") != (device or ""):
            outcome = ("tool_changed", "superseded")
        elif r["args_hash"] != args_hash(tool, args, device):
            outcome = ("args_changed", "superseded")
        elif taint_rank(taint) > taint_rank(r["taint"]):
            outcome = ("taint_raised", "superseded")
        if outcome is None:
            conn.execute("UPDATE approvals SET status='consumed', consumed_at=? WHERE id=? AND status='approved'",
                         (_ts(now), approval_id))
        elif outcome[1]:
            conn.execute("UPDATE approvals SET status=? WHERE id=? AND status='approved'", (outcome[1], approval_id))
        conn.commit()
        base = _row(r)
    except ApprovalError:
        raise
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    assert base is not None
    if outcome is not None:
        if outcome[1]:
            _audit_safely("system", "approval_" + outcome[1], base, reason=outcome[0])
            _notify(approval_id, outcome[1])
        raise Refused(outcome[0], base["status"])
    row = get(approval_id)
    _audit("iris", "approval_consumed", row)  # raises -> the caller must not dispatch (fail closed)
    return row


def expire(approval_id: str) -> bool:
    """Force-expire a pending row (live-mode timeout = deny). Returns True if it changed."""
    conn = _conn()
    try:
        cur = conn.execute("UPDATE approvals SET status='expired' WHERE id=? AND status='pending'", (approval_id,))
        conn.commit()
        changed = cur.rowcount == 1
    finally:
        conn.close()
    if changed:
        _audit_safely("system", "approval_expired", get(approval_id), reason="timeout")
        _notify(approval_id, "expired")
    return changed


def supersede(approval_id: str, reason: str = "superseded") -> bool:
    """pending/approved -> superseded (e.g. the owning goal was cancelled)."""
    conn = _conn()
    try:
        cur = conn.execute("UPDATE approvals SET status='superseded' WHERE id=? AND status IN ('pending','approved')",
                           (approval_id,))
        conn.commit()
        changed = cur.rowcount == 1
    finally:
        conn.close()
    if changed:
        _audit_safely("system", "approval_superseded", get(approval_id), reason=reason)
        _notify(approval_id, "superseded")
    return changed


def supersede_goal(goal_id: str, reason: str = "goal_cancelled") -> int:
    conn = _conn()
    try:
        ids = [r["id"] for r in conn.execute("SELECT id FROM approvals WHERE goal_id=? AND status IN "
                                             "('pending','approved')", (goal_id,)).fetchall()]
    finally:
        conn.close()
    return sum(1 for i in ids if supersede(i, reason))


def supersede_plan(plan_id: str, reason: str = "plan_closed") -> int:
    """Supersede every still-live (pending/approved) approval owned by ``plan_id`` (cancel / pause / task end)."""
    conn = _conn()
    try:
        ids = [r["id"] for r in conn.execute(
            "SELECT id FROM approvals WHERE status IN ('pending','approved') AND "
            "json_extract(provenance_json,'$.plan_id')=?", (plan_id,)).fetchall()]
    finally:
        conn.close()
    return sum(1 for i in ids if supersede(i, reason))


def expire_due(now: datetime | None = None) -> dict[str, int]:
    """pending past ``expires_at`` -> expired; approved past ``exec_deadline`` -> expired."""
    ts = _ts(now or _now())
    out = {"pending": 0, "approved": 0}
    conn = _conn()
    try:
        conn.execute("BEGIN IMMEDIATE")
        rows = conn.execute("SELECT * FROM approvals WHERE (status='pending' AND expires_at <= ?) OR "
                            "(status='approved' AND (exec_deadline IS NULL OR exec_deadline < ?))", (ts, ts)).fetchall()
        for r in rows:
            conn.execute("UPDATE approvals SET status='expired' WHERE id=?", (r["id"],))
            out[r["status"]] += 1
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    for r in rows:
        _audit_safely("system", "approval_expired", _row(r) or {"id": r["id"]},
                      reason="ttl" if r["status"] == "pending" else "exec_window_passed")
        _notify(r["id"], "expired")
    return out


def startup_sweep() -> dict[str, int]:
    """After a restart: pending past TTL -> expired, approved past the exec window -> expired. Never auto-approves.

    (Journal ``intent -> unknown`` is ``journal.startup_sweep``; both are component ``start`` hooks.)
    """
    out = expire_due()
    if out["pending"] or out["approved"]:
        log.info("approvals startup sweep expired %s", out)
    return out


def recently_denied(tool: str, args: dict, device: str | None = None, hours: float = 24) -> bool:
    """True if this exact call was denied within ``hours`` (the breaker's K5 'no re-ask' input)."""
    since = _ts(_now() - timedelta(hours=hours))
    conn = _conn()
    try:
        r = conn.execute("SELECT 1 FROM approvals WHERE status='denied' AND args_hash=? AND decided_at >= ? LIMIT 1",
                         (args_hash(tool, args, device), since)).fetchone()
    finally:
        conn.close()
    return r is not None
