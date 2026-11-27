"""Plan-then-approve (lane P, chunk P1): a frozen, exact-call pre-approval bound to ONE task.

    validate(goal, steps, ...)      model text -> a frozen plan (every call schema-checked, hashed, classified)
    create / card_block / approve   persist, build the card block, apply the owner's ticks + TTL
    match(task_id, tool, args, ...) at execution time: ``Hit`` | ``Deviation`` | ``None`` (None = ask as today)
    cancel / cancel_all / close_task / expire_due / note_declined

Safety argument (docs/security/*: gate invariants I0, I0h, I1, I2, I9, I15; threats T3, T5):
  * the plan NEVER widens. The call set is frozen when the model proposes; ``approve`` can only tick fewer rows;
    no function here adds a row afterwards. A call runs without a card only if its exact args hash (tool | device |
    canonical JSON, the same ``gate.args_hash_of`` the approvals use) equals a still-pending, ticked row of the
    active plan of THIS task, and the row is spent once (``BEGIN IMMEDIATE`` pending -> consumed).
  * I0: an always-confirm call is covered only by an ``approvals`` row that the owner's plan answer created and
    decided, one row per call, consumed once for the exact hash (``approvals.consume``). Outbound, spend,
    home_security, protected paths, shell/Python, process/power/lock tools, persistent-work tools, remote devices and
    connector writes are classified ``asks``: no row, the normal card shows when they run.
  * I1: no grant is involved. I2: strict (or unknown) taint suspends the plan; I9: low taint only honours ``pin=all``
    ``covered`` calls (their args were fixed before third-party text arrived); everything else re-asks.
  * owner-present only: ``validate`` is only reached for an attended, user-initiated task (``plan_tools``); ``match``
    refuses autonomous reason codes. A plan dies with its task, on cancel, kill switch, or at its TTL (15 min
    default, 60 max). Three deviations or a declined AC deviation suspend it (every later call asks as normal).
  * the model never supplies coverage, risk, ttl authority or approval: coverage is computed here from the gate.

Residual risk (accepted, for the auditor; cf. docs/security/w3-gate-hardening-2026-11-20.md):
  * a plan approves path STRINGS, exactly as ``approvals`` does: a junction or symlink swapped in under an approved path
    between approval and use is not detected here (the sandbox / protected-path checks run again at use via
    ``classify``, and a checkpoint, when lane C lands, makes the change reversible);
  * ``pin=all_but_content`` pre-approves the path of a NEW file, not what is written into it (``covered`` only: it never
    gets an approvals row and is re-asked under any taint);
  * approval fatigue: one card can list up to 100 calls; every call is shown in full or the plan is refused, and at most
    ``MAX_PLANS_PER_TASK`` plans can be proposed per task.

Tables ``plans`` / ``plan_calls`` are created lazily (and by ``init_tables`` for ``runtime.COMPONENTS``).
Time is ``hub.clock``. Nothing here touches the network or a model.
"""
from __future__ import annotations

import contextvars
import json
import logging
import os
import sqlite3
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Mapping

from hub import clock as hub_clock
from hub import memory
from hub.autonomy import approvals, audit, gate

log = logging.getLogger("iris.autonomy.plans")

MAX_STEPS = 12
MAX_CALLS_PER_STEP = 50
MAX_CALLS = 100
MAX_JSON_BYTES = 20_000
MAX_GOAL = 200
MAX_NOTE = 120
TTL_OPTIONS = (5, 15, 60)
DEFAULT_TTL_MIN = 15
MAX_DEVIATIONS = 3
MAX_PLANS_PER_TASK = 5               # a looping model cannot spam the owner with plan cards
CARD_LIMIT_SINGLE = 8000              # risk.CARD_SUMMARY_LIMIT (read lazily so a change there is honoured)
PINS = ("all", "all_but_content")
CONTENT_KEYS = ("content", "text", "body", "rows")
PIN_CONTENT_TOOLS = frozenset({"docs_write", "file_write"})

_PLAN_ID = __import__("re").compile(r"p_[0-9a-f]{12}")
COVERAGES = ("free", "covered", "approved_ac", "asks")
ACTIVE = ("approved", "running")

# Reversible file set that a plan may pre-approve through one approvals row per call (design D6).
PLAN_AC_TOOLS = frozenset({"file_move", "file_rename", "file_copy", "file_delete", "zip_create", "zip_extract",
                           "docs_write", "file_write"})
# A plan can never contain these (they would let a plan create plans, routines, skills or undo itself).
FORBIDDEN_TOOLS = frozenset({"plan_propose", "scene_run", "scene_draft_from_text", "ask_user", "goal_checkpoint",
                             "checkpoint_rollback"})
# Never pre-approved: persistent / autonomous work, shell, power, security. They ask when they run.
NEVER_COVERED = frozenset({
    "execute_command", "run_python", "process_stop", "power_action", "lock_screen", "schedule", "watch_add",
    "goal_control", "alarm_set", "alarm_cancel", "timer_cancel", "handoff_to", "http_request",
})
NEVER_COVERED_PREFIXES = ("mcp__", "home_", "automation", "trigger", "skill__", "scene_", "watch_", "goal_")
# Notes/args on the card are model text: bounded here, fenced by the UI.


class PlanError(ValueError):
    """A refused proposal. The message is safe to send back to the model (it never echoes args)."""


@dataclass(frozen=True)
class TaskCtx:
    """What the runner knows about the task a plan belongs to (set once per task by ``runner._run_task``)."""
    task_id: str
    attended: bool = True
    initiator: str = "user"
    autonomous: bool = False
    session_id: str | None = None
    origin_device: str | None = None
    voice: bool = False             # the request was spoken (forge tools refuse spoken turns)
    hits: list = field(default_factory=list, compare=False)    # (Hit, coerced args) per plan-covered call, in order


_task_ctx: contextvars.ContextVar = contextvars.ContextVar("iris_plan_task_ctx", default=None)


def set_task_context(ctx: TaskCtx | None):
    return _task_ctx.set(ctx)


def reset_task_context(token) -> None:
    try:
        _task_ctx.reset(token)
    except ValueError:      # token from another context
        _task_ctx.set(None)


def current_context() -> TaskCtx | None:
    return _task_ctx.get()


def present_here() -> bool:
    """True only for an attended, user-initiated, non-autonomous task. No context at all (REST, scheduler, tests
    that did not set one) is NOT present: a plan covers nothing there (fail closed, owner-present only)."""
    c = _task_ctx.get()
    return bool(c and c.attended and c.initiator == "user" and not c.autonomous)


@dataclass(frozen=True)
class Hit:
    plan_id: str
    call_id: str
    step: int
    idx: int
    coverage: str
    args_hash: str
    approval_id: str | None = None


@dataclass(frozen=True)
class Deviation:
    plan_id: str
    reason: str                       # 'not in plan' | 'skips step N' | 'plan suspended' ...
    nearest: dict | None = None       # {"call_id", "tool", "args"}: the closest plan call of the same tool
    suspended: bool = False


_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS plans (id TEXT PRIMARY KEY, task_id TEXT NOT NULL, session_id TEXT,
        origin_device TEXT, goal TEXT NOT NULL,
        status TEXT NOT NULL CHECK (status IN ('proposed','approved','running','done','declined','cancelled',
            'expired','suspended','superseded','closed')),
        taint_at_propose TEXT NOT NULL, taint_at_approval TEXT, plan_hash TEXT NOT NULL,
        created_at TEXT NOT NULL, decided_at TEXT, decided_by TEXT, ttl_s INTEGER, expires_at TEXT,
        deviations INTEGER NOT NULL DEFAULT 0, request_id TEXT)""",
    "CREATE INDEX IF NOT EXISTS idx_plans_task ON plans(task_id, status)",
    """CREATE TABLE IF NOT EXISTS plan_calls (id INTEGER PRIMARY KEY AUTOINCREMENT, plan_id TEXT NOT NULL,
        step INTEGER NOT NULL, call_idx INTEGER NOT NULL, tool TEXT NOT NULL, device TEXT, args_json TEXT NOT NULL,
        pin TEXT NOT NULL DEFAULT 'all', args_hash TEXT NOT NULL,
        coverage TEXT NOT NULL CHECK (coverage IN ('free','covered','approved_ac','asks')),
        note TEXT, approval_id TEXT,
        status TEXT NOT NULL CHECK (status IN ('pending','unticked','consumed','skipped','superseded')),
        consumed_at TEXT, UNIQUE (plan_id, step, call_idx))""",
)


def init_tables(conn: sqlite3.Connection) -> None:
    for stmt in _SCHEMA:
        conn.execute(stmt)


def _start(_rt: Any = None) -> None:
    """A restart ends every live plan: its task is gone (a plan is bound to a task id), so it must not linger as
    'approved' (with consumable approvals rows) until its TTL."""
    cancel_all("restart")


COMPONENT = {"name": "plans", "init_tables": init_tables, "start": _start}


# --------------------------------------------------------------------------------------------------- helpers

def _now() -> datetime:
    return hub_clock.get().now().astimezone(timezone.utc)


def _ts(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds")


def _conn() -> sqlite3.Connection:
    conn = memory._connect()
    init_tables(conn)
    return conn


def _emit(kind: str, plan_id: str, **fields: Any) -> None:
    """Live client event on the ``autonomy`` bus topic (``type`` = plan_proposed / plan_decided / plan_step /
    plan_closed). Ids, counts and states only: never the goal, args or paths. Observability: never raises."""
    try:
        from hub import events
        events.publish("autonomy", {"type": kind, "plan_id": plan_id, **fields})
    except Exception:  # noqa: BLE001
        log.debug("plan event publish failed", exc_info=True)


def _audit(action: str, plan_id: str, actor: str = "iris", taint: str = "", **detail: Any) -> None:
    """Audit row (ids and counts only, never args or goal text). A failure is logged; callers on a *grant* path
    (approve) use ``_audit_strict`` instead so a plan is never active without its audit row."""
    try:
        audit.record(actor, action, "plan", plan_id, initiator="user" if actor == "user" else "iris",
                     taint=taint, detail=detail)
    except Exception:  # noqa: BLE001
        log.exception("audit write failed for plan %s (%s)", plan_id, action)


def _plain(text: str) -> str:
    """Model text for the card: control / format characters (newlines, bidi overrides, zero-width) become spaces so a
    goal or note cannot fake extra lines, badges or reorder text on the plain-text fallback card."""
    import unicodedata
    return " ".join("".join(" " if unicodedata.category(ch) in ("Cc", "Cf", "Zl", "Zp") else ch
                            for ch in text).split())


def parse_ttl_min(value: Any) -> int:
    """Fail closed: only the literal ints 5 / 15 / 60 are honoured; anything else is the default."""
    if isinstance(value, bool) or not isinstance(value, int) or value not in TTL_OPTIONS:
        return DEFAULT_TTL_MIN
    return value


def call_id(step: int, idx: int) -> str:
    return f"{step}.{idx}"


def pinned_args(args: Mapping, pin: str) -> dict:
    """The projection a hash is taken over: all args, or all but the content-ish keys (pin=all_but_content)."""
    out = dict(args)
    if pin == "all_but_content":
        for k in CONTENT_KEYS:
            out.pop(k, None)
    return out


def call_hash(tool: str, args: Mapping, device: str | None, pin: str = "all") -> str:
    return gate.args_hash_of(tool, pinned_args(args, pin), device)


def _card_limit() -> int:
    try:
        from hub.agent import risk
        return int(risk.CARD_SUMMARY_LIMIT)
    except Exception:  # noqa: BLE001
        return CARD_LIMIT_SINGLE


def _card_text(tool: str, args: dict) -> str:
    from hub.tools import registry
    return registry._card_text(tool, args, "")


# ----------------------------------------------------------------------------------------------- classification

def _never_covered(tool: str) -> bool:
    return tool in NEVER_COVERED or tool.startswith(NEVER_COVERED_PREFIXES)


def classify(tool: str, args: Mapping, device: str | None = None, *, taint: str = "none", pin: str = "all") -> str:
    """Exactly one of ``free | covered | approved_ac | asks`` for this call in this context. Fails closed
    (anything unexpected is ``asks``). Never trusts the model for risk, domain or coverage."""
    try:
        a = dict(args)
        if _never_covered(tool) or tool in FORBIDDEN_TOOLS or "risk" in a:
            return "asks"
        if device or a.get("target_device"):              # remote devices always ask (the card names the device then)
            return "asks"
        from hub.scenes import store as scene_store
        if tool not in scene_store.known_tools():          # a tool the registry does not know is never pre-approved
            return "asks"
        call = gate.build_call(tool, a, device)
        if call.domain == "home_security" or call.runtime_paths:
            return "asks"
        if call.risk in ("outbound", "spend"):
            return "asks"
        protected = (gate.touches_protected(a) or gate.touches_protected_parent(tool, a) or gate.touches_hub_origin(a))
        if protected or gate.uses_network_client(tool, a):
            return "asks"
        low = taint == "low"        # (low taint: only pin=all calls may be covered; see below)
        if call.risk == "none":
            if call.always_confirm:                       # AC for a reason we do not list: not pre-approvable
                return "asks"
            if call.read_only or call.free_under_low:
                from hub.agent import risk as risk_mod
                if tool not in risk_mod.GATED_BY_DESIGN:
                    return "free"
            if low and pin != "all":
                return "asks"
            return "covered"
        if call.risk == "destructive" and tool in PLAN_AC_TOOLS and device in (None, ""):
            if pin != "all":                              # a content-pinned write is never an approvals row
                return "asks"
            return "approved_ac"
        return "asks"
    except Exception:  # noqa: BLE001 - cannot classify: ask
        log.debug("plan classify failed for %s", tool, exc_info=True)
        return "asks"


# -------------------------------------------------------------------------------------------------- validation

def validate(goal: Any, steps: Any, ttl_min: Any = None, *, taint: str = "none",
             known: frozenset[str] | None = None) -> dict:
    """Model text -> a frozen plan dict ``{goal, ttl_min, taint, steps:[{step, tool, note, calls:[...]}], plan_hash}``
    or ``PlanError``. Every call is schema-validated by the registry (coerced args are what get hashed, so the hash
    equals the args the runner will really dispatch)."""
    if taint not in ("none", "low"):
        raise PlanError("I can't pre-approve while email or calendar content is in this task; I'll ask step by step")
    if not isinstance(goal, str) or not goal.strip():
        raise PlanError("goal is required (one sentence)")
    if len(goal) > MAX_GOAL:
        raise PlanError(f"goal is too long (max {MAX_GOAL} characters)")
    if not isinstance(steps, list) or not steps:
        raise PlanError("a plan needs at least one step")
    if len(steps) > MAX_STEPS:
        raise PlanError(f"a plan can have at most {MAX_STEPS} steps")
    try:
        if len(json.dumps(steps, default=str)) > MAX_JSON_BYTES:
            raise PlanError("the plan is too large (20 KB limit); split it into two plans")
    except (TypeError, ValueError) as e:
        raise PlanError("the steps are not valid JSON") from e
    from hub.scenes import store as scene_store
    from hub.tools import registry
    known = scene_store.known_tools() if known is None else known
    limit = _card_limit()
    total_calls, total_card = 0, 0
    out_steps: list[dict] = []
    for si, st in enumerate(steps, 1):
        if not isinstance(st, dict) or set(st) - {"tool", "note", "calls"}:
            raise PlanError(f"step {si}: each step is {{tool, note, calls}}")
        tool = st.get("tool")
        if not isinstance(tool, str) or tool not in known:
            raise PlanError(f"step {si}: unknown tool {str(tool)[:40]!r}")
        if tool in FORBIDDEN_TOOLS or tool.startswith(("skill__", "scene_")):
            raise PlanError(f"step {si}: {tool} cannot be part of a plan")
        note = st.get("note", "")
        if note is not None and (not isinstance(note, str) or len(note) > MAX_NOTE):
            raise PlanError(f"step {si}: note must be text of at most {MAX_NOTE} characters")
        calls = st.get("calls")
        if not isinstance(calls, list) or not calls:
            raise PlanError(f"step {si}: calls must be a non-empty list")
        if len(calls) > MAX_CALLS_PER_STEP:
            raise PlanError(f"step {si}: at most {MAX_CALLS_PER_STEP} calls per step")
        out_calls: list[dict] = []
        for ci, c in enumerate(calls):
            where = f"step {si} call {ci}"
            if not isinstance(c, dict) or set(c) - {"args", "device", "pin"} or not isinstance(c.get("args"), dict):
                raise PlanError(f"{where}: each call is {{args, device?, pin?}}")
            args = c["args"]
            if "risk" in args:
                raise PlanError(f"{where}: do not set 'risk'; the safety gate decides what needs confirming")
            pin = c.get("pin", "all")
            if pin not in PINS:
                raise PlanError(f"{where}: pin must be 'all' or 'all_but_content'")
            device = c.get("device") or None
            if device is not None and (not isinstance(device, str) or len(device) > 64):
                raise PlanError(f"{where}: bad device")
            args, err = registry.validate_args(tool, dict(args))
            if err:
                raise PlanError(f"{where}: {err}")
            if pin == "all_but_content":
                _check_pin_content(tool, args, where)
            if "risk" in args:
                raise PlanError(f"{where}: do not set 'risk'")
            text = _card_text(tool, args)
            if len(text) > limit:
                raise PlanError(f"{where} is too large to show in full on the card; split it")
            total_card += len(text)
            total_calls += 1
            cov = classify(tool, args, device, taint=taint, pin=pin)
            out_calls.append({"idx": ci, "args": args, "device": device, "pin": pin, "coverage": cov,
                              "args_hash": call_hash(tool, args, device, pin), "summary": text})
        out_steps.append({"step": si, "tool": tool, "note": _plain(note or ""), "calls": out_calls})
    if total_calls > MAX_CALLS:
        raise PlanError(f"a plan can have at most {MAX_CALLS} calls in total")
    if total_card > 2 * limit:
        raise PlanError("the plan is too large to show in full on one card; split it into two plans")
    plan_hash = _plan_hash(out_steps)
    return {"goal": _plain(goal), "ttl_min": parse_ttl_min(ttl_min), "taint": taint, "steps": out_steps,
            "plan_hash": plan_hash}


def _check_pin_content(tool: str, args: dict, where: str) -> None:
    if tool not in PIN_CONTENT_TOOLS:
        raise PlanError(f"{where}: pin all_but_content is only for docs_write and file_write")
    path = args.get("path")
    if not isinstance(path, str) or not path.strip():
        raise PlanError(f"{where}: a path is required")
    try:
        from hub.tools import file_system
        target = file_system._safe_path(path)      # the sandbox check (stays in one place); raises outside it
    except Exception:  # noqa: BLE001
        target = None
    if target is None:
        raise PlanError(f"{where}: pin all_but_content needs a path inside the allowed folders")
    if os.path.exists(str(target)):
        raise PlanError(f"{where}: pin all_but_content is only for a NEW file (that path already exists)")


def _plan_hash(steps: list[dict]) -> str:
    import hashlib
    body = [[s["step"], s["tool"], [[c["idx"], c["args_hash"], c["pin"], c["device"]] for c in s["calls"]]]
            for s in steps]
    return hashlib.sha256(json.dumps(body, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


# ------------------------------------------------------------------------------------------------- persistence

def _plan_row(r: sqlite3.Row | None) -> dict | None:
    return dict(r) if r is not None else None


def _call_row(r: sqlite3.Row) -> dict:
    d = dict(r)
    try:
        d["args"] = json.loads(d.pop("args_json") or "{}")
    except json.JSONDecodeError:
        d["args"] = {}
    d["call_id"] = call_id(d["step"], d["call_idx"])
    return d


def create(plan: dict, *, task_id: str, session_id: str | None = None, origin_device: str | None = None,
           request_id: str | None = None) -> str:
    """Persist a validated plan as ``proposed``. One active plan per task: an earlier proposed/approved plan of the
    same task is superseded (and its approvals) first."""
    if not isinstance(task_id, str) or not task_id:
        raise PlanError("a plan is bound to a task")
    if not isinstance(plan, dict) or plan.get("taint") not in ("none", "low"):
        raise PlanError("invalid plan")
    if count_for_task(task_id) >= MAX_PLANS_PER_TASK:
        raise PlanError("too many plans proposed in this task; I'll ask step by step")
    for old in list_for_task(task_id, ("proposed", "approved", "running")):
        _finish(old["id"], "superseded", "superseded")
    pid = "p_" + uuid.uuid4().hex[:12]
    now = _now()
    conn = _conn()
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("INSERT INTO plans (id, task_id, session_id, origin_device, goal, status, taint_at_propose, "
                     "plan_hash, created_at, request_id) VALUES (?,?,?,?,?,'proposed',?,?,?,?)",
                     (pid, task_id, session_id, origin_device, plan["goal"], plan["taint"], plan["plan_hash"],
                      _ts(now), request_id))
        for s in plan["steps"]:
            for c in s["calls"]:
                conn.execute(
                    "INSERT INTO plan_calls (plan_id, step, call_idx, tool, device, args_json, pin, args_hash, "
                    "coverage, note, status) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                    (pid, s["step"], c["idx"], s["tool"], c["device"], json.dumps(c["args"], sort_keys=True,
                                                                                   default=str),
                     c["pin"], c["args_hash"], c["coverage"], s["note"] or None,
                     "pending" if c["coverage"] in ("covered", "approved_ac") else "skipped"))
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    _audit("plan:propose", pid, taint=plan["taint"], steps=len(plan["steps"]),
           calls=sum(len(s["calls"]) for s in plan["steps"]))
    _emit("plan_proposed", pid, task_id=task_id, steps=len(plan["steps"]))
    return pid


def get(plan_id: str) -> dict | None:
    conn = _conn()
    try:
        p = _plan_row(conn.execute("SELECT * FROM plans WHERE id=?", (plan_id,)).fetchone())
        if p is None:
            return None
        p["calls"] = [_call_row(r) for r in conn.execute(
            "SELECT * FROM plan_calls WHERE plan_id=? ORDER BY step, call_idx", (plan_id,)).fetchall()]
        return p
    finally:
        conn.close()


def count_for_task(task_id: str) -> int:
    conn = _conn()
    try:
        return int(conn.execute("SELECT COUNT(*) FROM plans WHERE task_id=?", (task_id,)).fetchone()[0])
    finally:
        conn.close()


def list_for_task(task_id: str, statuses: tuple[str, ...] = ACTIVE) -> list[dict]:
    q = ",".join("?" for _ in statuses)
    conn = _conn()
    try:
        return [dict(r) for r in conn.execute(
            f"SELECT * FROM plans WHERE task_id=? AND status IN ({q}) ORDER BY created_at", (task_id, *statuses))]
    finally:
        conn.close()


def list_plans(scope: str = "recent", limit: int = 50) -> list[dict]:
    limit = max(1, min(int(limit), 200))
    conn = _conn()
    try:
        if scope == "active":
            rows = conn.execute("SELECT * FROM plans WHERE status IN ('approved','running') "
                                "ORDER BY created_at DESC LIMIT ?", (limit,))
        else:
            rows = conn.execute("SELECT * FROM plans ORDER BY created_at DESC, rowid DESC LIMIT ?", (limit,))
        return [dict(r) for r in rows.fetchall()]
    finally:
        conn.close()


def card_block(plan_id: str) -> dict:
    """The ``plan`` block of the ``confirm_required`` (kind=plan) card. Args are shown in full (``detail``);
    ``summary`` is the first line. Coverage badges come from the hub, never from the model."""
    p = get(plan_id)
    if p is None:
        raise PlanError("unknown plan")
    steps: dict[int, dict] = {}
    for c in p["calls"]:
        text = _card_text(c["tool"], c["args"])
        s = steps.setdefault(c["step"], {"step": c["step"], "tool": c["tool"], "note": c["note"] or "", "calls": []})
        s["calls"].append({"id": c["call_id"], "summary": text.splitlines()[0][:200] if text else c["tool"],
                           "detail": text, "coverage": c["coverage"], "pin": c["pin"]})
    return {"plan_id": plan_id, "goal": p["goal"], "ttl_options": list(TTL_OPTIONS), "default_ttl": DEFAULT_TTL_MIN,
            "taint": p["taint_at_propose"], "steps": [steps[k] for k in sorted(steps)]}


def parse_rows(rows: Any, plan: dict) -> set[str] | None:
    """Ticked call ids from the owner's answer: only ids that exist and carry a tick box (covered/approved_ac);
    ``None`` (a plain approve with no per-row answer) means every tick box. Only ever narrows."""
    boxes = {c["call_id"] for c in plan["calls"] if c["coverage"] in ("covered", "approved_ac")}
    if not isinstance(rows, list):
        return boxes
    return {r for r in rows if isinstance(r, str) and r in boxes}


def approve(plan_id: str, *, rows: Any = None, ttl_min: Any = None, decided_by: str,
            taint_now: str = "none") -> dict:
    """Apply the owner's yes: tick/untick rows, start the TTL, and create + decide one ``approvals`` row per ticked
    ``approved_ac`` call. Call ONLY from the human answer path (confirm_response / writer REST). Strict taint now,
    an expired or already-decided plan are refused. Returns ``{"approved": [...], "asks_at_time": [...],
    "expires_in_s": n}``. If an approvals row cannot be made for a call, that call is left unticked (it asks)."""
    if not isinstance(decided_by, str) or not decided_by.strip():
        raise PlanError("decided_by is required")
    p = get(plan_id)
    if p is None:
        raise PlanError("unknown plan")
    if p["status"] != "proposed":
        raise PlanError(f"plan is {p['status']}, not proposed")
    if taint_now not in ("none", "low"):
        _finish(plan_id, "declined", "declined", actor="user")
        raise PlanError("can't pre-approve while email or calendar content is in this task")
    ttl_s = parse_ttl_min(ttl_min) * 60
    ticked = parse_rows(rows, p)
    now = _now()
    expires = now + timedelta(seconds=ttl_s)
    made: dict[str, str] = {}
    for c in p["calls"]:
        if c["call_id"] in ticked and c["coverage"] == "approved_ac":
            try:
                if c["pin"] != "all":
                    raise ValueError("content-pinned writes are not pre-approved by an approvals row")
                row = approvals.request(mode="live", tool=c["tool"], args=c["args"], device=c["device"],
                                        risk="destructive", summary=f"plan {plan_id} step {c['step']}",
                                        taint=taint_now, task_id=p["task_id"], plan_id=plan_id,
                                        exec_deadline_s=ttl_s, ttl_s=60)
                row = approvals.decide(row["id"], True, f"plan:{plan_id}"[:120])
                made[c["call_id"]] = row["id"]
            except Exception:  # noqa: BLE001 - no approvals row => the call just asks
                log.warning("plan %s: no approval row for call %s; it will ask", plan_id, c["call_id"])
    conn = _conn()
    try:
        conn.execute("BEGIN IMMEDIATE")
        cur = conn.execute("UPDATE plans SET status='approved', decided_at=?, decided_by=?, ttl_s=?, expires_at=?, "
                           "taint_at_approval=? WHERE id=? AND status='proposed'",
                           (_ts(now), decided_by[:120], ttl_s, _ts(expires), taint_now, plan_id))
        if cur.rowcount != 1:
            conn.rollback()
            raise PlanError("plan was already decided")
        for c in p["calls"]:
            if c["coverage"] not in ("covered", "approved_ac"):
                continue
            if c["call_id"] not in ticked or (c["coverage"] == "approved_ac" and c["call_id"] not in made):
                conn.execute("UPDATE plan_calls SET status='unticked' WHERE id=?", (c["id"],))
            elif c["call_id"] in made:
                conn.execute("UPDATE plan_calls SET approval_id=? WHERE id=?", (made[c["call_id"]], c["id"]))
        conn.commit()
    except PlanError:
        approvals.supersede_plan(plan_id, "plan_not_approved")
        raise
    except Exception:
        conn.rollback()
        approvals.supersede_plan(plan_id, "plan_not_approved")
        raise
    finally:
        conn.close()
    _audit("plan:approve", plan_id, actor="user", taint=taint_now, ticked=len(ticked), ttl_s=ttl_s,
           approvals=len(made))
    _emit("plan_decided", plan_id, status="approved", expires_in_s=ttl_s)
    fresh = get(plan_id) or p
    return {"plan_id": plan_id, "expires_in_s": ttl_s,
            "approved": _approved_view(fresh), "asks_at_time": [c["call_id"] for c in fresh["calls"]
                                                                if c["coverage"] == "asks"]}


def _approved_view(p: dict) -> list[dict]:
    by: dict[int, list[int]] = {}
    for c in p["calls"]:
        if c["status"] == "pending":
            by.setdefault(c["step"], []).append(c["call_idx"])
    return [{"step": k, "calls": v} for k, v in sorted(by.items())]


def decline(plan_id: str, *, stepwise: bool = False) -> bool:
    return _finish(plan_id, "declined", "plan:decline", actor="user", only_from=("proposed",),
                   detail={"stepwise": stepwise})


# ----------------------------------------------------------------------------------------------- lifecycle

def _finish(plan_id: str, status: str, reason: str, *, actor: str = "iris", only_from: tuple[str, ...] | None = None,
            detail: dict | None = None) -> bool:
    """Move a plan to a terminal-ish status; supersede its remaining pending rows AND its approvals rows in one
    go, BEFORE anything can consume them (cancel is ordered: rows first, then approvals)."""
    froms = only_from or ("proposed", "approved", "running")
    q = ",".join("?" for _ in froms)
    conn = _conn()
    try:
        conn.execute("BEGIN IMMEDIATE")
        cur = conn.execute(f"UPDATE plans SET status=? WHERE id=? AND status IN ({q})", (status, plan_id, *froms))
        changed = cur.rowcount == 1
        if changed:
            conn.execute("UPDATE plan_calls SET status='superseded' WHERE plan_id=? AND status='pending'", (plan_id,))
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    if changed:
        try:
            approvals.supersede_plan(plan_id, f"plan_{status}")
        except Exception:  # noqa: BLE001 - rows are already superseded; an approvals row cannot be matched anyway
            log.exception("supersede_plan failed for %s", plan_id)
        action = reason if reason.startswith("plan:") else "plan:" + {
            "cancelled": "cancel", "expired": "expire", "closed": "close", "suspended": "suspend",
            "superseded": "supersede", "declined": "decline"}.get(status, status)
        _audit(action, plan_id, actor=actor, **(detail or {}))
        _emit("plan_decided" if status == "declined" else "plan_closed", plan_id, status=status)
    return changed


def cancel(plan_id: str, reason: str = "cancelled") -> bool:
    return _finish(plan_id, "cancelled", "plan:cancel", detail={"reason": str(reason)[:60]})


def cancel_all(reason: str = "paused") -> int:
    """Kill switch / shutdown: every live plan stops now."""
    conn = _conn()
    try:
        ids = [r["id"] for r in conn.execute(
            "SELECT id FROM plans WHERE status IN ('proposed','approved','running')").fetchall()]
    finally:
        conn.close()
    return sum(1 for i in ids if cancel(i, reason))


def close_task(task_id: str) -> int:
    """The task ended (runner ``finally``): its plan dies with it."""
    return sum(1 for p in list_for_task(task_id, ("proposed", "approved", "running"))
               if _finish(p["id"], "closed", "plan:close"))


def suspend(plan_id: str, reason: str) -> bool:
    return _finish(plan_id, "suspended", "plan:suspend", detail={"reason": str(reason)[:60]})


def expire_due(now: datetime | None = None) -> int:
    ts = _ts(now or _now())
    conn = _conn()
    try:
        ids = [r["id"] for r in conn.execute(
            "SELECT id FROM plans WHERE status IN ('approved','running') AND expires_at IS NOT NULL AND expires_at <= ?",
            (ts,)).fetchall()]
    finally:
        conn.close()
    return sum(1 for i in ids if _finish(i, "expired", "plan:expire"))


def explain_info(plan_id: Any, approval_id: Any = None) -> dict | None:
    """What ``explain`` may say about a plan-covered call: the approval time, step number and step count. Never the
    goal text (model text). None when the id is malformed or unknown."""
    if not isinstance(plan_id, str) or not _PLAN_ID.fullmatch(plan_id):
        return None
    p = get(plan_id)
    if p is None:
        return None
    step = next((c["step"] for c in p["calls"] if approval_id and c.get("approval_id") == approval_id), None)
    return {"plan_id": plan_id, "decided_at": p.get("decided_at"), "step": step,
            "of": max((c["step"] for c in p["calls"]), default=0)}


def note_declined(plan_id: str, tool: str) -> None:
    """The owner DECLINED a deviation card: an always-confirm-class tool pauses the plan (design 2.4 rule 7)."""
    if tool in PLAN_AC_TOOLS:
        suspend(plan_id, "declined_deviation")


# ------------------------------------------------------------------------------------------------------ match

def _count_deviation(plan_id: str) -> bool:
    """Increment the counter; True when this deviation suspended the plan."""
    conn = _conn()
    try:
        conn.execute("UPDATE plans SET deviations = deviations + 1 WHERE id=?", (plan_id,))
        conn.commit()
        n = conn.execute("SELECT deviations FROM plans WHERE id=?", (plan_id,)).fetchone()["deviations"]
    finally:
        conn.close()
    if n >= MAX_DEVIATIONS:
        suspend(plan_id, "three_deviations")
        return True
    return False


def _nearest(calls: list[dict], tool: str) -> dict | None:
    for c in calls:
        if c["tool"] == tool and c["status"] == "pending":
            return {"call_id": c["call_id"], "tool": c["tool"], "args": c["args"]}
    return None


def match(task_id: str | None, tool: str, args: Mapping | None, device: str | None = None, *,
          risk_class: str = "none", taint_level: str = "none", codes: tuple[str, ...] | list[str] = (),
          attended: bool | None = None) -> "Hit | Deviation | None":
    """Does the active plan of ``task_id`` cover THIS exact call? Called only where a card would otherwise show.

    ``None`` means "no plan applies": ask as today (no plan, expired, wrong taint, autonomous, outbound/spend, a call
    that is listed as ``asks``, or a covered row that can no longer be honoured). ``Hit`` means the call is on the
    owner's frozen list: the row is spent (and, for an always-confirm call, its approval consumed) before this returns.
    ``attended`` defaults to ``present_here()`` (the task context the runner sets); no context = not present = None.
    ``Deviation`` means the call is NOT covered: show the normal card with the plan context; it is counted.
    Never raises: any internal error is ``None`` (ask)."""
    try:
        return _match(task_id, tool, args, device, risk_class, taint_level, tuple(codes), attended)
    except Exception:  # noqa: BLE001 - a plan bug must never auto-approve
        log.exception("plan match failed; asking as normal")
        return None


def _match(task_id, tool, args, device, risk_class, taint_level, codes, attended):
    if not task_id or not isinstance(tool, str) or not isinstance(args, Mapping):
        return None
    if attended is None:
        attended = present_here()
    if not attended or "autonomous" in codes or risk_class in ("outbound", "spend"):
        return None                                       # owner-present only; never outbound/spend
    plans = list_for_task(task_id)
    if not plans:
        return None
    plan = plans[-1]
    now = _now()
    if not plan["expires_at"] or plan["expires_at"] <= _ts(now):
        _finish(plan["id"], "expired", "plan:expire")
        return None
    pid = plan["id"]
    if taint_level not in ("none", "low"):                # strict or unknown: I2, the plan is suspended for good
        suspend(pid, "strict_taint")
        return None
    full = get(pid)
    if full is None:
        return None
    calls = full["calls"]
    # rows listed as 'asks' / 'free' are known to the plan: the normal card shows, and it is not a deviation
    plain_hash = {c["pin"]: call_hash(tool, args, device, c["pin"]) for c in calls}
    for c in calls:
        if c["coverage"] in ("asks", "free") and c["tool"] == tool and c["args_hash"] == plain_hash[c["pin"]]:
            return None
    pending = [c for c in calls if c["status"] == "pending"]
    hits = [c for c in pending if c["tool"] == tool and c["args_hash"] == plain_hash[c["pin"]]]
    if not hits:
        suspended = _count_deviation(pid)
        _audit("plan:deviation", pid, reason="not_in_plan", n=plan["deviations"] + 1)
        _emit("plan_step", pid, state="off_plan", suspended=suspended)
        return Deviation(pid, "not in plan", _nearest(calls, tool), suspended)
    cur_step = min(c["step"] for c in pending)
    in_step = [c for c in hits if c["step"] == cur_step]
    if not in_step:
        later = min(hits, key=lambda c: c["step"])
        suspended = _count_deviation(pid)
        _audit("plan:deviation", pid, reason="skips_step", n=plan["deviations"] + 1)
        _emit("plan_step", pid, step=later["step"], call_id=later["call_id"], state="off_plan", suspended=suspended)
        return Deviation(pid, f"skips step {cur_step}", {"call_id": later["call_id"], "tool": later["tool"],
                                                         "args": later["args"]}, suspended)
    row = in_step[0]
    # re-check at use (classification can change: a path became protected, a setting moved)
    now_cov = classify(tool, args, device, taint=taint_level, pin=row["pin"])
    if row["coverage"] == "covered":
        if now_cov not in ("covered", "free") or (taint_level == "low" and row["pin"] != "all"):
            return None
    else:  # approved_ac
        if now_cov != "approved_ac" or taint_level != "none" or row["pin"] != "all" or not row["approval_id"]:
            return None                                   # taint rose (I9) or the call became protected: ask again
    if not _spend(row, plan_taint=taint_level, args=args, device=device, tool=tool):
        return None
    _audit("plan:use", pid, actor="iris", taint=taint_level, step=row["step"], call=row["call_idx"],
           args_hash=row["args_hash"][:16])
    _emit("plan_step", pid, step=row["step"], call_id=row["call_id"], state="running")
    return Hit(pid, row["call_id"], row["step"], row["call_idx"], row["coverage"], row["args_hash"],
               row["approval_id"] if row["coverage"] == "approved_ac" else None)


def _spend(row: dict, *, plan_taint: str, args: Mapping, device: str | None, tool: str) -> bool:
    """Atomically spend one plan row (pending -> consumed); for an AC call also consume its approvals row.
    The plan row is claimed FIRST (so two racing identical calls cannot both pass), and un-claimed if the approval
    cannot be consumed."""
    conn = _conn()
    try:
        conn.execute("BEGIN IMMEDIATE")
        cur = conn.execute("UPDATE plan_calls SET status='consumed', consumed_at=? WHERE id=? AND status='pending'",
                           (_ts(_now()), row["id"]))
        if cur.rowcount != 1:
            conn.rollback()
            return False
        conn.execute("UPDATE plans SET status='running' WHERE id=? AND status='approved'", (row["plan_id"],))
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    if row["coverage"] == "approved_ac":
        try:
            approvals.consume(row["approval_id"], tool=tool, args=dict(args), device=device, attended=True,
                              taint=plan_taint)
        except Exception as e:  # noqa: BLE001 - refused/unavailable: the call asks; the row is spent for good
            log.info("plan approval not consumable (%s); the call will ask", getattr(e, "reason", type(e).__name__))
            return False
    return True
