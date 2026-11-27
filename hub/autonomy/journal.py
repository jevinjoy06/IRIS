"""Side-effect journal (autonomy v2, R04, design 5.3): the idempotency, crash-recovery and undo backbone.

    await journal.dispatch(call, ctx, fn)   intent (committed) -> fn() -> result; returns fn's value
    journal.begin(call, ctx) / finish(id, ok, summary)    the same two halves, for callers that dispatch themselves
    journal.startup_sweep()                 intent rows with no result -> ``unknown`` (I12); attended ones never block

Status machine (every change also writes an ``audit_log`` row)::

    intent --ok--> done --undo--> undone | undo_failed        intent --err--> failed
       +--crash/cancel--> unknown --owner says--> done | failed

Rules that carry the safety argument:
  * I4: ``audit.intent`` and the ``side_effects`` row are both committed BEFORE ``fn`` runs; if either write fails the
    call is not dispatched. (``audit`` owns its own connection, so the pair is two commits, not one transaction: a crash
    between them leaves an orphan audit intent, which ``startup_sweep`` turns into an ``unknown`` row. Never a
    dispatched call without both rows.)
  * I12: a ``intent``/``unknown`` row for the same goal + tool + args hash blocks re-dispatch (``Unresolved``) until the
    owner resolves it; an unattended initiator is therefore never able to run a possibly-done call twice.
  * T15: calls in the always-confirm set (risk destructive/outbound/spend, domain home_security) are irreversible: no
    inverse is stored and ``undo_until`` stays NULL, whatever the tool's adapter returns.
  * I9: taint on the row is whatever the ctx carried (sticky by construction: callers pass the task/goal taint).

Reconciliation with ``hub/agent/journal.py`` (R3-05 foreground journal, ``fg_journal`` table in ``fg_journal.db``): that
one dedupes a *replayed model turn* (key turn_id + tool + args, returns the recorded result, success-only, 24 h).
This one records *every* attended or unattended execution (intent/done/failed/unknown) in the hub DB for explain, undo
and the digests. They compose: the runner asks the fg journal first (replay -> recorded result, never reaches here),
then calls ``dispatch`` here. Neither imports the other; hash functions differ on purpose (fg: args only per turn; here
``risk.fingerprint``, the approval identity).

Inverse adapter: ``ctx["inverse"]`` is ``callable(call) -> {"pre_state": ..., "inverse": {tool, args}} | None``,
captured BEFORE the intent row is written. REST/UI for undo is R16; this module only stores and transitions.
Time is ``hub.clock``; the table is created by ``init_tables`` (``runtime.COMPONENTS``) and lazily.
"""
from __future__ import annotations

import asyncio
import inspect
import json
import logging
import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Mapping

from hub import clock as hub_clock
from hub import memory
from hub.autonomy import approvals, audit, budgets, gate

log = logging.getLogger("iris.autonomy.journal")

STATUSES = frozenset({"intent", "done", "failed", "unknown", "undone", "undo_failed"})
UNRESOLVED = ("intent", "unknown")
ALWAYS_CONFIRM_RISKS = frozenset({"destructive", "outbound", "spend"})
HOME_SECURITY = "home_security"
AUDIT_ACTION = "side_effect"      # audit rows are intent:side_effect / result:side_effect
DEFAULT_UNDO_MIN = 10
MAX_SUMMARY = 500

_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS side_effects (id INTEGER PRIMARY KEY AUTOINCREMENT, intent_seq INTEGER NOT NULL,
        result_seq INTEGER, initiator TEXT NOT NULL, goal_id TEXT, run_id INTEGER, task_id TEXT, rule_id TEXT,
        approval_id TEXT, tool TEXT NOT NULL, device TEXT, domain TEXT, risk TEXT, args_hash TEXT NOT NULL,
        args_json TEXT NOT NULL, taint TEXT NOT NULL DEFAULT 'none',
        status TEXT NOT NULL CHECK (status IN ('intent','done','failed','unknown','undone','undo_failed')),
        started_at TEXT NOT NULL, ended_at TEXT, result_summary TEXT, pre_state_json TEXT, inverse_json TEXT,
        undo_until TEXT, undone_at TEXT, undo_seq INTEGER)""",
    "CREATE INDEX IF NOT EXISTS idx_se_status ON side_effects(status)",
    "CREATE INDEX IF NOT EXISTS idx_se_goal ON side_effects(goal_id, id)",
)


class JournalError(Exception):
    pass


class Unresolved(JournalError):
    """A previous attempt of this exact call has no result (intent/unknown): ask the owner, do not re-run."""

    def __init__(self, row_id: int, status: str) -> None:
        super().__init__(f"side effect #{row_id} is {status}; the owner must resolve it before this call runs again")
        self.row_id, self.status = row_id, status


class IllegalState(JournalError):
    pass


class ApprovalRequired(JournalError):
    """An always-confirm call was dispatched without a matching consumed approval (I0): nothing ran."""


# plan-then-approve / checkpoint link (nullable); ``parent`` (Tool Forge, F3-a) links a hop's row to the forged call's row.
_ADDITIVE_COLUMNS = (("plan_id", "TEXT"), ("checkpoint_id", "TEXT"), ("parent", "INTEGER"))


def init_tables(conn: sqlite3.Connection) -> None:
    for stmt in _SCHEMA:
        conn.execute(stmt)
    have = {r[1] for r in conn.execute("PRAGMA table_info(side_effects)").fetchall()}
    for col, typ in _ADDITIVE_COLUMNS:
        if col not in have:
            try:
                conn.execute(f"ALTER TABLE side_effects ADD COLUMN {col} {typ}")
            except sqlite3.OperationalError:     # another connection added it first
                log.debug("side_effects.%s already present", col)
    try:
        conn.execute("CREATE INDEX IF NOT EXISTS idx_se_parent ON side_effects(parent)")
    except sqlite3.OperationalError:
        log.debug("side_effects parent index not created", exc_info=True)


def _start(_rt: Any = None) -> None:
    startup_sweep()


COMPONENT = {"name": "journal", "init_tables": init_tables, "start": _start}


def _now() -> datetime:
    return hub_clock.get().now().astimezone(timezone.utc)


def _ts(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds")


def _conn() -> sqlite3.Connection:
    conn = memory._connect()
    init_tables(conn)
    return conn


def _row(r: sqlite3.Row | None) -> dict | None:
    if r is None:
        return None
    out = dict(r)
    for key in ("args_json", "pre_state_json", "inverse_json"):
        raw = out.pop(key)
        try:
            out[key[:-5]] = json.loads(raw) if raw else None
        except json.JSONDecodeError:
            out[key[:-5]] = None
    return out


def _g(obj: Mapping | Any, key: str, default: Any = None) -> Any:
    return obj.get(key, default) if isinstance(obj, Mapping) else getattr(obj, key, default)


def always_confirm(risk: str | None, domain: str | None, flag: bool = False) -> bool:
    return bool(flag) or risk in ALWAYS_CONFIRM_RISKS or domain == HOME_SECURITY


def _classify(call: Mapping | Any, tool: str, args: dict, device: Any, risk: Any, domain: Any) -> tuple[bool, Any, Any]:
    """Re-derive AC membership from the call itself (never from caller-supplied risk/domain alone): risk,
    domain, protected paths and the home-security name rule. Fails closed. Returns (ac, risk, domain)."""
    ac = always_confirm(risk, domain, bool(_g(call, "always_confirm", False)))
    try:
        derived = gate.build_call(tool, args, device)
        ac = ac or gate.is_always_confirm(derived)
        if derived.domain == HOME_SECURITY:
            domain = HOME_SECURITY
        if risk in (None, "none") and derived.risk != "none":
            risk = derived.risk
    except Exception:  # noqa: BLE001 - cannot classify: treat as always-confirm
        ac = True
    return ac, risk, domain


def _require_approval(ctx: Mapping | Any, tool: str, args: dict, device: Any, attended: bool, domain: Any) -> None:
    """I0: an always-confirm call runs only on a consumed approval of THIS tool and these exact args, consumed inside
    the exec window and not already used by another journal row; home_security also needs a live attendant (I0h)."""
    aid = _g(ctx, "approval_id")
    if not aid:
        raise ApprovalRequired(f"{tool}: an always-confirm call needs a consumed approval")
    try:
        row = approvals.get(str(aid))
    except approvals.ApprovalError as e:
        raise ApprovalRequired(f"{tool}: approval {aid} not found") from e
    why = None
    if row["status"] != "consumed":
        why = f"approval is {row['status']}, not consumed"
    elif row["tool"] != tool or (row["device"] or "") != (device or ""):
        why = "approval is for a different tool"
    elif row["args_hash"] != gate.args_hash_of(tool, args, device):
        why = "approval is for different args"
    elif not row["consumed_at"] or row["consumed_at"] < _ts(_now() - timedelta(seconds=approvals.exec_window_s())):
        why = "approval was consumed too long ago"
    elif domain == HOME_SECURITY and not attended:
        why = "home_security needs you present"
    else:
        conn = _conn()
        try:
            used = conn.execute("SELECT id FROM side_effects WHERE approval_id=? LIMIT 1", (str(aid),)).fetchone()
        finally:
            conn.close()
        if used is not None:
            why = "approval already used"
    if why:
        raise ApprovalRequired(f"{tool}: {why}")


def _undo_minutes() -> float:
    try:
        from hub import settings
        v = settings.get("undo_window_min")
        if isinstance(v, (int, float)) and not isinstance(v, bool) and v > 0:
            return v
    except Exception:  # noqa: BLE001 - R06 adds the key; the design default holds until then
        pass
    return DEFAULT_UNDO_MIN


def _audit_safely(actor: str, action: str, row_id: int, **detail: Any) -> None:
    try:
        audit.record(actor, action, "side_effect", row_id, detail=detail)
    except Exception:  # noqa: BLE001
        log.exception("audit write failed for side effect %s (%s)", row_id, action)


# ----------------------------------------------------------------------------------------------------- write path

def _opt_id(v: Any) -> str | None:
    """A plan / checkpoint id for the journal row: a short plain string or None (never model text)."""
    return v[:64] if isinstance(v, str) and v and len(v) <= 64 else None


def _opt_parent(v: Any) -> int | None:
    """The journal id of the forged call a hop belongs to, or None (never a bool, never negative)."""
    return v if isinstance(v, int) and not isinstance(v, bool) and v > 0 else None


def begin(call: Mapping | Any, ctx: Mapping | Any) -> int:
    """Capture the pre-state, commit the audit intent and the ``intent`` row; return the journal id.

    ``call``: tool, args, device, domain, risk.  ``ctx``: initiator ('user'|'iris'), attended, goal_id, run_id,
    task_id, rule_id, approval_id, taint, inverse. Raises ``Unresolved`` (unattended re-dispatch of an unresolved
    call), or whatever the audit/DB write raises; in every failure case nothing may be dispatched.
    """
    tool = str(_g(call, "tool") or "")
    args = _g(call, "args") or {}
    if not tool:
        raise ValueError("call.tool is required")
    if not isinstance(args, dict):
        raise ValueError("call.args must be an object")
    device, domain, risk = _g(call, "device"), _g(call, "domain"), _g(call, "risk")
    initiator = str(_g(ctx, "initiator") or "iris")
    attended = bool(_g(ctx, "attended", initiator == "user"))
    goal_id, taint = _g(ctx, "goal_id"), _g(ctx, "taint") or "none"
    digest = approvals.args_hash(tool, args, device)
    ac, risk, domain = _classify(call, tool, args, device, risk, domain)
    if ac:
        _require_approval(ctx, tool, args, device, attended, domain)

    key = next(((col, v) for col, v in (("goal_id", goal_id), ("rule_id", _g(ctx, "rule_id")),
                                        ("task_id", _g(ctx, "task_id"))) if v), None)
    if key and not attended:
        conn = _conn()
        try:
            r = conn.execute(f"SELECT id, status FROM side_effects WHERE {key[0]}=? AND tool=? AND args_hash=? AND "
                             "status IN ('intent','unknown') ORDER BY id DESC LIMIT 1", (key[1], tool, digest)).fetchone()
        finally:
            conn.close()
        if r is not None:
            raise Unresolved(r["id"], r["status"])

    pre_state, inverse = None, None
    adapter = _g(ctx, "inverse")
    if adapter is not None and not ac:
        try:
            captured = adapter(call)
            if isinstance(captured, Mapping):
                pre_state, inverse = captured.get("pre_state"), captured.get("inverse")
        except Exception:  # noqa: BLE001 - no inverse means "not undoable", never "not run"
            log.exception("inverse adapter failed for %s; the call is journalled as not undoable", tool)

    now = _now()
    try:
        from hub.autonomy import lane
        lane.note_side_effect()
        budgets.charge_action()
    except Exception:  # noqa: BLE001 - bookkeeping only; never block the journal
        log.debug("lane side-effect note failed", exc_info=True)
    intent_seq = audit.intent(AUDIT_ACTION, "tool", tool, initiator=initiator, taint=taint, detail={
        "args_hash": digest, "goal_id": goal_id, "approval_id": _g(ctx, "approval_id"), "risk": risk, "domain": domain})
    conn = _conn()
    try:
        cur = conn.execute(
            "INSERT INTO side_effects (intent_seq, initiator, goal_id, run_id, task_id, rule_id, approval_id, tool, "
            "device, domain, risk, args_hash, args_json, taint, status, started_at, pre_state_json, inverse_json, "
            "plan_id, checkpoint_id, parent) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,'intent',?,?,?,?,?,?)",
            (intent_seq, initiator, goal_id, _g(ctx, "run_id"), _g(ctx, "task_id"), _g(ctx, "rule_id"),
             _g(ctx, "approval_id"), tool, device, domain, risk, digest, json.dumps(args, sort_keys=True, default=str),
             taint, _ts(now), json.dumps(pre_state, default=str) if pre_state is not None else None,
             json.dumps(inverse, default=str) if inverse is not None else None,
             _opt_id(_g(ctx, "plan_id")), _opt_id(_g(ctx, "checkpoint_id")), _opt_parent(_g(ctx, "parent"))))
        if goal_id and taint in ("low", "strict"):   # same transaction: the goal is never less tainted than its effect
            try:
                conn.execute("UPDATE goals SET taint=?, updated_at=? WHERE id=? AND "
                             "(CASE taint WHEN 'none' THEN 0 WHEN 'low' THEN 1 ELSE 2 END) < ?",
                             (taint, _ts(now), goal_id, ("none", "low", "strict").index(taint)))
            except sqlite3.OperationalError:      # no goals table (component used standalone): nothing to raise
                pass
        conn.commit()
        return int(cur.lastrowid)
    finally:
        conn.close()


def record_skipped(call: Mapping | Any, ctx: Mapping | Any, note: str) -> int:
    """Journal a call that was REFUSED or only SIMULATED (nothing was dispatched): a ``failed`` row whose summary starts
    with ``note`` (e.g. ``refused: ...`` / ``dry run: ...``). It needs no approval because it never ran, stores no
    inverse and never touches budgets or the lane. Used by the Tool Forge broker for denied and dry-run hops."""
    tool = str(_g(call, "tool") or "")
    args = _g(call, "args") or {}
    if not tool or not isinstance(args, dict):
        raise ValueError("call.tool and call.args are required")
    initiator = str(_g(ctx, "initiator") or "iris")
    taint = _g(ctx, "taint") or "none"
    digest = approvals.args_hash(tool, args, _g(call, "device"))
    now = _now()
    intent_seq = audit.intent(AUDIT_ACTION, "tool", tool, initiator=initiator, taint=taint, detail={
        "args_hash": digest, "goal_id": _g(ctx, "goal_id"), "risk": _g(call, "risk"), "domain": _g(call, "domain"),
        "skipped": True})
    result_seq = audit.result(intent_seq, False, detail={"summary": str(note)[:MAX_SUMMARY]})
    conn = _conn()
    try:
        cur = conn.execute(
            "INSERT INTO side_effects (intent_seq, result_seq, initiator, goal_id, run_id, task_id, rule_id, tool, device, "
            "domain, risk, args_hash, args_json, taint, status, started_at, ended_at, result_summary, parent) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,'failed',?,?,?,?)",
            (intent_seq, result_seq, initiator, _g(ctx, "goal_id"), _g(ctx, "run_id"), _g(ctx, "task_id"),
             _g(ctx, "rule_id"), tool, _g(call, "device"), _g(call, "domain"), _g(call, "risk"), digest,
             json.dumps(args, sort_keys=True, default=str), taint, _ts(now), _ts(now), str(note)[:MAX_SUMMARY],
             _opt_parent(_g(ctx, "parent"))))
        conn.commit()
        return int(cur.lastrowid)
    finally:
        conn.close()


def children(parent_id: int) -> list[dict]:
    """The hop rows of one forged call, oldest first."""
    pid = _opt_parent(parent_id)
    if pid is None:
        return []
    conn = _conn()
    try:
        return [_row(r) for r in conn.execute(  # type: ignore[misc]
            "SELECT * FROM side_effects WHERE parent=? ORDER BY id LIMIT 500", (pid,)).fetchall()]
    finally:
        conn.close()


def finish(row_id: int, ok: bool, summary: str = "") -> dict:
    """Write the audit result and move ``intent -> done|failed``. A row the sweep already made ``unknown`` can only be
    settled by ``resolve_unknown`` (the owner), so a late finish raises ``IllegalState``."""
    row = get(row_id)
    if row["status"] != "intent":
        raise IllegalState(f"side effect #{row_id} is {row['status']}, not intent")
    result_seq = audit.result(row["intent_seq"], ok, detail={"summary": str(summary)[:MAX_SUMMARY]})
    now = _now()
    undo_until = None
    if ok and row["inverse"] is not None and not always_confirm(row["risk"], row["domain"]):
        win = row["inverse"].get("window_min") if isinstance(row["inverse"], dict) else None   # R16: file ops keep 24 h
        minutes = win if isinstance(win, (int, float)) and not isinstance(win, bool) and 0 < win <= 1440 else _undo_minutes()
        undo_until = _ts(now + timedelta(minutes=minutes))
    conn = _conn()
    try:
        cur = conn.execute("UPDATE side_effects SET status=?, result_seq=?, ended_at=?, result_summary=?, undo_until=? "
                           "WHERE id=? AND status='intent'",
                           ("done" if ok else "failed", result_seq, _ts(now), str(summary)[:MAX_SUMMARY], undo_until, row_id))
        conn.commit()
        if cur.rowcount != 1:
            raise IllegalState(f"side effect #{row_id} changed under us")
    finally:
        conn.close()
    return get(row_id)


async def dispatch(call: Mapping | Any, ctx: Mapping | Any, fn: Callable[[], Any]) -> Any:
    """Journal around ``fn`` (sync or async). Returns ``fn()``'s value; re-raises its error after marking ``failed``.
    A cancellation mid-flight marks ``unknown`` (the effect may have happened) and re-raises."""
    row_id = begin(call, ctx)
    try:
        value = fn()
        if inspect.isawaitable(value):
            value = await value
    except asyncio.CancelledError:
        mark_unknown(row_id, "cancelled while in flight")
        raise
    except Exception as e:
        try:
            finish(row_id, False, f"{type(e).__name__}: {e}")
        except JournalError:
            log.exception("could not record failure of side effect %s", row_id)
        raise
    summary = value if isinstance(value, str) else json.dumps(value, default=str) if value is not None else "ok"
    finish(row_id, True, summary)
    return value


# ----------------------------------------------------------------------------------------------- unknown / sweep

def mark_unknown(row_id: int, reason: str) -> bool:
    conn = _conn()
    try:
        cur = conn.execute("UPDATE side_effects SET status='unknown', ended_at=?, result_summary=? "
                           "WHERE id=? AND status='intent'", (_ts(_now()), reason[:MAX_SUMMARY], row_id))
        conn.commit()
        changed = cur.rowcount == 1
    finally:
        conn.close()
    if changed:
        _audit_safely("system", "side_effect_unknown", row_id, reason=reason)
        _publish(get(row_id))
    return changed


def _publish(row: dict) -> None:
    """Tell the UI. An unknown attended row is only a card (never blocks); unattended ones block the goal."""
    try:
        from hub import events
        events.publish("side_effects", {"side_effect": {
            "id": row["id"], "tool": row["tool"], "status": row["status"], "goal_id": row["goal_id"],
            "initiator": row["initiator"], "blocking": row["initiator"] != "user" and bool(row["goal_id"])}})
    except Exception:  # noqa: BLE001 - observers never break the journal
        log.exception("side_effects event publish failed")


def startup_sweep() -> dict[str, int]:
    """Crash recovery (I12): ``intent`` rows -> ``unknown``; orphan audit intents (crash between the audit write and
    the row insert) get a synthetic ``unknown`` row so the owner sees them too."""
    now = _ts(_now())
    conn = _conn()
    try:
        conn.execute("BEGIN IMMEDIATE")
        ids = [r["id"] for r in conn.execute("SELECT id FROM side_effects WHERE status='intent'").fetchall()]
        conn.execute("UPDATE side_effects SET status='unknown', ended_at=?, result_summary='hub restarted before the "
                     "result was recorded' WHERE status='intent'", (now,))
        known = {r["intent_seq"] for r in conn.execute("SELECT intent_seq FROM side_effects").fetchall()}
        conn.commit()
    finally:
        conn.close()
    orphans = 0
    try:
        pending = [p for p in audit.pending_intents() if p["action"] == "intent:" + AUDIT_ACTION and p["seq"] not in known]
    except Exception:  # noqa: BLE001
        log.exception("could not read pending audit intents during the journal sweep")
        pending = []
    for p in pending:
        conn = _conn()
        try:
            cur = conn.execute(
                "INSERT INTO side_effects (intent_seq, initiator, tool, args_hash, args_json, taint, status, started_at, "
                "ended_at, result_summary, goal_id) VALUES (?,?,?,?,'{}',?, 'unknown', ?, ?, 'orphan audit intent "
                "(crash before the journal row)', ?)",
                (p["seq"], p["initiator"] or "iris", p["object_id"] or "?", str(p["detail"].get("args_hash") or ""),
                 p["taint"] or "none", p["ts"], now, p["detail"].get("goal_id")))
            conn.commit()
            ids.append(int(cur.lastrowid))
            orphans += 1
        finally:
            conn.close()
    for i in ids:
        _audit_safely("system", "side_effect_unknown", i, reason="startup_sweep")
        _publish(get(i))
    if ids:
        log.warning("journal sweep: %d side effect(s) marked unknown (%d orphan)", len(ids), orphans)
    return {"unknown": len(ids), "orphans": orphans}


def resolve_unknown(row_id: int, outcome: str, by: str) -> dict:
    """The owner says what happened to an ``unknown`` effect: ``done`` or ``failed`` (human action; admin at the API)."""
    if outcome not in ("done", "failed"):
        raise ValueError("outcome must be 'done' or 'failed'")
    if not isinstance(by, str) or not by.strip():
        raise ValueError("resolved_by is required")
    conn = _conn()
    try:
        cur = conn.execute("UPDATE side_effects SET status=?, ended_at=? WHERE id=? AND status='unknown'",
                           (outcome, _ts(_now()), row_id))
        conn.commit()
        if cur.rowcount != 1:
            raise IllegalState(f"side effect #{row_id} is not unknown")
    finally:
        conn.close()
    _audit_safely("user", "side_effect_resolved", row_id, outcome=outcome, by=by[:120])
    return get(row_id)


# -------------------------------------------------------------------------------------------------- read / undo

def get(row_id: int) -> dict:
    conn = _conn()
    try:
        row = _row(conn.execute("SELECT * FROM side_effects WHERE id=?", (row_id,)).fetchone())
    finally:
        conn.close()
    if row is None:
        raise JournalError(f"side effect #{row_id} not found")
    return row


def list_effects(goal_id: str | None = None, status: str | None = None, limit: int = 100) -> list[dict]:
    if status is not None and status not in STATUSES:
        raise ValueError(f"status must be one of {sorted(STATUSES)}")
    where, params = [], []
    if goal_id:
        where.append("goal_id=?")
        params.append(goal_id)
    if status:
        where.append("status=?")
        params.append(status)
    sql = "SELECT * FROM side_effects" + (" WHERE " + " AND ".join(where) if where else "") + " ORDER BY id DESC LIMIT ?"
    conn = _conn()
    try:
        return [_row(r) for r in conn.execute(sql, (*params, max(1, min(int(limit), 500)))).fetchall()]  # type: ignore[misc]
    finally:
        conn.close()


def blocking_unknown(goal_id: str) -> list[dict]:
    """Unresolved effects that must stop an unattended goal (attended 'user' rows only ever produce a card)."""
    return [r for r in list_effects(goal_id=goal_id, limit=500)
            if r["status"] in UNRESOLVED and r["initiator"] != "user"]


def undoable(row_id: int, now: datetime | None = None) -> bool:
    """done, inverse stored, inside the undo window, and not an always-confirm call (T15)."""
    r = get(row_id)
    return (r["status"] == "done" and r["inverse"] is not None and bool(r["undo_until"])
            and r["undo_until"] >= _ts(now or _now()) and not always_confirm(r["risk"], r["domain"]))


def record_undo(row_id: int, ok: bool, detail: str = "") -> dict:
    """``done -> undone | undo_failed`` (R16 runs the inverse through the gate as an attended call, then calls this)."""
    if not undoable(row_id):
        raise IllegalState(f"side effect #{row_id} is not undoable (not done, no inverse, window passed, or AC)")
    seq = audit.record("user", "side_effect_undo" if ok else "side_effect_undo_failed", "side_effect", row_id,
                       detail={"detail": detail[:MAX_SUMMARY]})
    conn = _conn()
    try:
        cur = conn.execute("UPDATE side_effects SET status=?, undone_at=?, undo_seq=? WHERE id=? AND status='done'",
                           ("undone" if ok else "undo_failed", _ts(_now()), seq, row_id))
        conn.commit()
        if cur.rowcount != 1:
            raise IllegalState(f"side effect #{row_id} changed under us")
    finally:
        conn.close()
    return get(row_id)
