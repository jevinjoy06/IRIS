"""Forge bridge (F3-a): the parent-side adapter between the model-facing tool and the sandbox, and the ONE entry point
for running a forged tool: ``execute_forged_call``.

    result = await execute_forged_call("tidy_notes", {"text": "..."}, principal=Principal.iris(), ctx=CallerContext(...))

Nothing in product code reaches this module's execution path yet: no tool registration, no model tool, no REST route
(F4-a / F4-c add those). ``gate_reason`` is the only function called from product code (``risk._forge_gate``), and it
only reads.

``execute_forged_call`` checks, in order, and refuses with a structured, policy-free result when any check fails:
  entry switches (``forge.enabled()``, Labs, autonomy kill switch, per-tool breaker) -> principal and attendance
  (UD-F7: never unattended) -> the callable version (``Lifecycle.callable_version``: approved, intact, active hash)
  -> ``forge_max_tier`` (tier above the setting is refused) -> budgets -> argument schema -> the call card (unless the
  caller already showed it) -> hash re-verified against the stored bytes just before running (FG-I6: tamper
  suspends) -> one global concurrency slot -> a journal row for the call (``domain='forge'``) -> the sandbox with a
  ``Broker`` for the hops -> result validated against ``returns`` (a mismatch is a guard violation), sanitised,
  redacted, capped and marked untrusted ``private`` (FG-I7) -> usage, breaker, suspension, journal result.

Incidents (design 6.9): any guard violation (deny-list or undeclared hop, protocol violation, import refused, result
schema mismatch, tamper) suspends the tool, trips ``breaker`` key ``forge:<name>`` and counts toward pausing the whole
forge (two different tools within 24 h set ``forge_enabled`` False); three consecutive runtime failures and more
than three declined hop cards in a day trip the breaker and suspend as well.
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import re
import secrets
import threading
import time
from typing import Any

from hub.forge import FORGE_PREFIX
from hub.forge import lifecycle as lc
from hub.forge import manifest as mf
from hub.forge import sandbox_runner
from hub.forge.broker import Broker, CallerContext, Frame, PRINCIPAL_KINDS_ALLOWED, cap_json
from hub.forge.budgets import DECLINED_PER_DAY_TRIP, FAIL_STREAK_TRIP, Budgets

log = logging.getLogger("iris.forge")

MAX_CONCURRENT = 1                      # one forged call at a time per hub; the rest are refused ("busy")
MAX_ENTRY_ARGS_BYTES = 64 * 1024
MAX_RESULT_BYTES = 32 * 1024
MAX_TOTAL_RESULT_BYTES = 64 * 1024      # SA-F3 F-5: EVERY field returned to the model, together
CALL_APPROVAL_TTL_S = 300.0
_NAME = re.compile(r"^[a-z][a-z0-9_]{2,31}$")
_SAFE_TITLE = re.compile(r"[A-Za-z0-9][A-Za-z0-9 .,'()_-]{0,59}")
_SAFE_TOOL = re.compile(r"[a-z][a-z0-9_]{1,40}")

_lifecycle: lc.Lifecycle | None = None
_budgets: Budgets | None = None
_active = 0
_active_lock = threading.Lock()


# ------------------------------------------------------------------------------------------------ wiring seam
def configure(*, lifecycle: lc.Lifecycle | None = None, budgets: Budgets | None = None) -> None:
    """Wiring seam (F4): bind the hub's lifecycle and budgets. Tests pass them per call instead."""
    global _lifecycle, _budgets
    _lifecycle, _budgets = lifecycle, budgets


def _life(explicit: lc.Lifecycle | None) -> lc.Lifecycle | None:
    return explicit or _lifecycle


def _bud(explicit: Budgets | None, life: lc.Lifecycle) -> Budgets:
    if explicit is not None:
        return explicit
    if _budgets is not None and _budgets.store is life.store:
        return _budgets
    return Budgets(life.store)


# ------------------------------------------------------------------------------------------------ call approvals (F-2)
_APPROVAL_KEY = secrets.token_bytes(32)
_issued: dict[str, float] = {}
_issued_lock = threading.Lock()


def _approval_mac(nonce: str, name: str, args: dict, principal: Any) -> str:
    try:
        digest = hashlib.sha256(json.dumps(args, sort_keys=True, default=str, ensure_ascii=True).encode()).hexdigest()
    except (TypeError, ValueError):
        digest = "unhashable"
    msg = "\x1f".join((nonce, str(name), digest, str(getattr(principal, "kind", "")), str(getattr(principal, "id", "")),
                       str(getattr(principal, "name", ""))))
    return hmac.new(_APPROVAL_KEY, msg.encode("utf-8"), hashlib.sha256).hexdigest()


def issue_call_approval(name: str, args: dict, principal: Any, *, ttl_s: float = CALL_APPROVAL_TTL_S) -> str:
    """Server-side proof that the human approved THIS call (tool, exact args, principal) on a card. Only the code that
    actually showed the card (the F4-a runner gate, a REST route with an on-screen confirmer) may mint one. The token is
    single use and short lived; a caller-supplied boolean is never believed."""
    nonce = secrets.token_hex(12)
    with _issued_lock:
        now = time.monotonic()
        for k in [k for k, exp in _issued.items() if exp < now]:
            _issued.pop(k, None)
        _issued[nonce] = now + float(ttl_s)
    return f"{nonce}.{_approval_mac(nonce, name, args, principal)}"


def _verify_call_approval(token: Any, name: str, args: dict, principal: Any) -> bool:
    """True once for a token minted for exactly this (name, args, principal); the token is consumed either way."""
    try:
        if not isinstance(token, str) or "." not in token:
            return False
        nonce, mac = token.split(".", 1)
        with _issued_lock:
            exp = _issued.pop(nonce, None)
        if exp is None or exp < time.monotonic():
            return False
        return hmac.compare_digest(mac, _approval_mac(nonce, name, args, principal))
    except Exception:  # noqa: BLE001 - cannot verify: not approved (the card is shown)
        return False


# ------------------------------------------------------------------------------------------------ tier helpers
def clamp_tier(tier: str, max_tier: str) -> str:
    """The lower of two tiers on the promotion ladder (an unknown tier clamps to ``draft``)."""
    a, b = lc.rank(tier), lc.rank(max_tier)
    if a < 0 or b < 0:
        return "draft"
    return tier if a <= b else max_tier


def _max_tier() -> str | None:
    try:
        from hub import settings
        v = settings.get("forge_max_tier")
        return v if isinstance(v, str) and lc.rank(v) >= 0 else None
    except Exception:  # noqa: BLE001
        return None


def _safe_title(title: Any) -> str:
    return title if isinstance(title, str) and _SAFE_TITLE.fullmatch(title) else "a tool I wrote"


# ------------------------------------------------------------------------------------------------ gate seam
def gate_reason(tool: str, args: dict) -> tuple[str, list[str]] | None:
    """``risk._forge_gate`` calls this for ``forge__*``: (reason, codes) naming the tier, or None for the default.
    Read only; never raises."""
    try:
        life = _lifecycle
        if life is None or not isinstance(tool, str) or not tool.startswith(FORGE_PREFIX):
            return None
        v = life.callable_version(tool[len(FORGE_PREFIX):])
        if v is None:
            return "this forged tool is not approved to run", ["forge:tier"]
        label = v.tier.replace("_", " ")
        codes = ["forge:tier"]
        why = f"{_safe_title(v.manifest.title)} is a tool IRIS wrote (tier: {label}); it asks before every call"
        return why, codes
    except Exception:  # noqa: BLE001
        return None


# ------------------------------------------------------------------------------------------------ result helpers
def refusal(reason: str, error: str, **extra: Any) -> dict:
    """What a caller gets when nothing ran: a code and a generic sentence, never policy detail."""
    return {"ok": False, "refused": True, "reason": reason, "error": error, **extra}


def _event(text: str, *, ok: bool | None, data: dict) -> None:
    try:
        from hub import events
        events.emit_activity("thought", text, tool=FORGE_PREFIX + str(data.get("name", "")), ok=ok,
                             data={"forge": data}, publish_event=False)
    except Exception:  # noqa: BLE001 - observability only
        log.debug("forge activity event failed", exc_info=True)


# ------------------------------------------------------------------------------------------------ schema check
_JSON_TYPES = {"string": str, "boolean": bool}


def _scalar_ok(spec: dict, v: Any) -> bool:
    t = spec.get("type")
    if t == "string":
        if not isinstance(v, str) or len(v) > int(spec.get("maxLength", 2000)):
            return False
        return "enum" not in spec or v in spec["enum"]
    if t == "boolean":
        return isinstance(v, bool)
    if t in ("integer", "number"):
        if isinstance(v, bool) or not isinstance(v, (int, float)) or v != v or abs(v) == float("inf"):
            return False
        if t == "integer" and isinstance(v, float) and not v.is_integer():
            return False
        return ("minimum" not in spec or v >= spec["minimum"]) and ("maximum" not in spec or v <= spec["maximum"])
    return False


def schema_error(schema: dict, value: Any) -> str | None:
    """Check ``value`` against a manifest schema (type object, scalar / array properties). None when it fits."""
    if not isinstance(value, dict):
        return "must be an object"
    props = schema.get("properties", {})
    for k in value:
        if k not in props:
            return f"unexpected field {str(k)[:30]!r}"
    for r in schema.get("required", []):
        if r not in value:
            return f"missing field {r!r}"
    for k, v in value.items():
        spec = props[k]
        if spec.get("type") == "array":
            if not isinstance(v, list) or len(v) > int(spec.get("maxItems", 50)):
                return f"field {k!r} must be a short list"
            if not all(_scalar_ok(spec.get("items", {}), x) for x in v):
                return f"field {k!r} has a bad item"
        elif not _scalar_ok(spec, v):
            return f"field {k!r} is not valid"
    return None


# ------------------------------------------------------------------------------------------------ incidents
def _suspend(life: lc.Lifecycle, name: str, hash_: str, why: str) -> None:
    try:
        life.transition(name, hash_, "suspended", principal=lc.Principal.system(), reason=why[:200])
    except lc.LifecycleError:
        log.debug("forge tool %s already not suspendable (%s)", name, why)
    except Exception:  # noqa: BLE001
        log.warning("could not suspend forge tool %s", name, exc_info=True)


def _trip(name: str, reason: str) -> None:
    try:
        from hub.autonomy import breaker
        breaker.trip(f"forge:{name}", "forge", breaker.TRIP_S, reason, tool=FORGE_PREFIX + name)
    except Exception:  # noqa: BLE001
        log.warning("could not trip the forge breaker for %s", name, exc_info=True)


def _breaker_tripped(name: str) -> bool:
    try:
        from hub.autonomy import breaker
        return bool(breaker._is_tripped(f"forge:{name}"))       # no public query exists; read-only use of the helper
    except Exception:  # noqa: BLE001 - cannot tell: treat as tripped (fail closed)
        return True


def _pause_forge(name: str) -> None:
    """Two violations by different tools within 24 h pause the whole forge (design 6.9)."""
    try:
        from hub import settings
        from hub.autonomy import audit
        settings.update({"forge_enabled": False})
        audit.record("system", "forge_paused", "forge", name, detail={"why": "two violations within 24h"})
    except Exception:  # noqa: BLE001
        log.error("could not pause the forge after repeated violations", exc_info=True)


def _violation(life: lc.Lifecycle, bud: Budgets, name: str, hash_: str, code: str, *, count: bool = True) -> None:
    _suspend(life, name, hash_, f"guard violation: {code}")
    _trip(name, f"forged tool violated a guard: {code}")
    bud.incident(name, hash_, "violation" if count else code, {"code": code})
    if count and bud.note_violation(name):
        _pause_forge(name)
    _event(f"A tool IRIS wrote ({name}) was suspended: {code}", ok=False, data={"name": name, "incident": code})


# ------------------------------------------------------------------------------------------------ journal helpers
def _record_call_approval(name: str, args: dict, ctx: CallerContext, summary: str) -> str | None:
    try:
        from hub.autonomy import approvals
        tool = FORGE_PREFIX + name
        row = approvals.request(mode="live", tool=tool, args=args, device=ctx.device, risk="outbound", summary=summary,
                                taint="strict", goal_id=ctx.goal_id, task_id=ctx.task_id)
        approvals.decide(row["id"], True, "user")
        approvals.consume(row["id"], tool=tool, args=args, device=ctx.device, attended=True, taint="strict")
        return str(row["id"])
    except Exception:  # noqa: BLE001
        log.warning("could not record the forged call approval", exc_info=True)
        return None


def _refund(bud: Budgets, name: str) -> None:
    try:
        bud.release(name)
    except Exception:  # noqa: BLE001
        log.warning("could not refund a reserved forge call", exc_info=True)


def undo_coverage(parent_id: int) -> dict:
    """Honest undo coverage of one forged call: ``none_needed`` (it changed nothing), ``covered`` (every change that
    ran has its own registered inverse, so undo works hop by hop) or ``not_covered``."""
    from hub.autonomy import journal
    kids = journal.children(parent_id)
    writes = [k for k in kids if k["status"] in ("done", "undone", "undo_failed", "unknown", "intent")
              and not _is_read(k)]
    reversible = [k for k in writes if k.get("inverse") is not None
                  and not journal.always_confirm(k.get("risk"), k.get("domain"))]
    if not writes:
        state = "none_needed"
    elif len(reversible) == len(writes):
        state = "covered"
    else:
        state = "not_covered"
    return {"state": state, "changes": len(writes), "reversible": len(reversible), "hops": len(kids)}


def _is_read(row: dict) -> bool:
    try:
        from hub.agent import risk as rg
        return row.get("risk") in (None, "none") and bool(rg.is_read_only(str(row.get("tool"))))
    except Exception:  # noqa: BLE001 - cannot tell: counts as a change (stricter)
        return False


def explain_call(parent_id: int, *, title: str | None = None) -> str:
    """Plain-language account of one forged call from the journal (never model text; names must match strict
    patterns; arguments and results are never echoed)."""
    from hub.autonomy import journal
    try:
        p = journal.get(parent_id)
    except journal.JournalError:
        return "I have no record of that tool run."
    kids = journal.children(parent_id)
    name = _safe_title(title) if title else "a tool I wrote"
    steps = []
    for k in kids:
        tool = k["tool"] if isinstance(k.get("tool"), str) and _SAFE_TOOL.fullmatch(k["tool"]) else "a step"
        summ = str(k.get("result_summary") or "")
        if summ.startswith("dry run"):
            steps.append(f"{tool} (practice run, nothing changed)")
        elif summ.startswith("refused"):
            steps.append(f"{tool} (refused)")
        elif k["status"] == "done":
            steps.append(f"{tool} (done)")
        elif k["status"] == "undone":
            steps.append(f"{tool} (done, later undone)")
        else:
            steps.append(f"{tool} ({k['status']})")
    cov = undo_coverage(parent_id)
    head = f"I used {name}, a tool I wrote. "
    body = (f"It made {len(kids)} step{'s' if len(kids) != 1 else ''}: " + ", ".join(steps) + ". ") if kids else \
        "It made no steps of its own. "
    undo = {"none_needed": "Nothing it did needs undoing.",
            "covered": "Each change it made can be undone one step at a time.",
            "not_covered": "Undo does not cover this run as a whole; at least one of its changes cannot be undone."}[cov["state"]]
    state = "" if p["status"] == "done" else f" The run ended as {p['status']}."
    return head + body + undo + state


# ------------------------------------------------------------------------------------------------ the entry point
def _acquire() -> bool:
    global _active
    with _active_lock:
        if _active >= MAX_CONCURRENT:
            return False
        _active += 1
        return True


def _release() -> None:
    global _active
    with _active_lock:
        _active = max(0, _active - 1)


def _entry_block(name: Any) -> dict | None:
    from hub import forge
    if not isinstance(name, str) or not _NAME.fullmatch(name):
        return refusal("bad_name", "that is not a forged tool name")
    try:
        from hub import labs            # importing it installs the Labs + setting + kill provider behind forge.enabled()
        if not forge.enabled():
            return refusal("forge_disabled", "the Tool Forge is switched off")
        if labs.refusal(FORGE_PREFIX + name):
            return refusal("forge_disabled", "the Tool Forge is switched off")
        from hub.autonomy import killswitch
        if killswitch.is_paused():
            return refusal("paused", "IRIS is paused")
    except Exception:  # noqa: BLE001 - cannot tell: refuse
        log.warning("forge entry switch check failed (refusing)", exc_info=True)
        return refusal("forge_disabled", "the Tool Forge is switched off")
    if _breaker_tripped(name):
        return refusal("breaker", "this tool is paused after repeated problems")
    return None


async def execute_forged_call(name: str, args: dict, *, principal: lc.Principal, ctx: CallerContext,
                              lifecycle: lc.Lifecycle | None = None, budgets: Budgets | None = None,
                              dry_run: bool = False, version_hash: str | None = None) -> dict:
    """Run forged tool ``name`` for ``principal`` in ``ctx``. Never raises (except ``CancelledError``).

    ``dry_run=True`` (or a quarantined tool, which is only ever run this way, with ``version_hash`` naming it) runs
    read-only hops for real and records the write hops without executing them. The result is a dict:
    ``{"ok", "result", "untrusted": True, "untrusted_source": "private", "hops", "journal_id", "effects", "explain",
    "dry_run", "truncated"}`` on success, ``{"ok": False, "refused": True, "reason", "error"}`` when nothing ran, and
    ``{"ok": False, "status", "error", ...}`` when it ran and failed.
    """
    try:
        return await _execute(name, args, principal, ctx, lifecycle, budgets, dry_run, version_hash)
    except asyncio.CancelledError:
        raise
    except Exception:  # noqa: BLE001 - a bug here must never become an effect or a stack trace for the model
        log.error("execute_forged_call failed internally", exc_info=True)
        return refusal("internal_error", "the tool could not be run")


async def _execute(name: Any, args: Any, principal: Any, ctx: Any, lifecycle: Any, budgets: Any, dry_run: bool,
                   version_hash: str | None) -> dict:
    block = _entry_block(name)
    if block:
        return block
    life = _life(lifecycle)
    if life is None:
        return refusal("not_configured", "the Tool Forge is not set up")
    if not isinstance(principal, lc.Principal) or principal.kind not in PRINCIPAL_KINDS_ALLOWED:
        return refusal("principal", "this caller may not run forged tools")
    if not isinstance(ctx, CallerContext) or not ctx.attended:
        return refusal("unattended", "forged tools do not run unattended")      # UD-F7 / FG-I14
    if not isinstance(args, dict):
        return refusal("bad_args", "the arguments must be an object")
    try:
        if len(json.dumps(args, default=str)) > MAX_ENTRY_ARGS_BYTES:
            return refusal("bad_args", "the arguments are too large")
    except (TypeError, ValueError):
        return refusal("bad_args", "the arguments must be plain data")
    bud = _bud(budgets, life)
    # F-2: the caller's "already approved" flag is only believed with a server-issued token for THIS call
    shown_already = bool(ctx.call_approved) and _verify_call_approval(getattr(ctx, "approval_token", None), name, args,
                                                                      principal)
    # ---- the version that may run
    v = None
    if version_hash is not None:
        cand = life.store.get_version(version_hash)
        if cand is not None and cand.name == name and cand.integrity_ok and cand.tier == "quarantined":
            v, dry_run = cand, True                                # a quarantined tool only ever runs as a dry run
    if v is None:
        v = life.callable_version(name)
    if v is None:
        return refusal("not_available", "that tool is not approved to run")
    m = v.manifest
    mx = _max_tier()
    if mx is None or lc.rank(v.tier) > lc.rank(mx):
        return refusal("tier", "that tool is above what this hub currently allows")
    if v.tier == "quarantined":
        dry_run = True
    why = schema_error(m.args_schema, args)
    if why:
        return refusal("bad_args", f"the arguments do not fit this tool: {why}")
    r = bud.reserve(name, m.limits)           # F-6: atomic check-and-count BEFORE the card wait; refunded below if unused
    if not r.ok:
        return refusal("budget", "that tool has used its allowance for today", budget=r.reason)
    started = [False]
    try:
        return await _execute_reserved(name, args, principal, ctx, life, bud, v, m, dry_run, shown_already, started)
    finally:
        if not started[0]:
            _refund(bud, name)


async def _execute_reserved(name: str, args: dict, principal: Any, ctx: CallerContext, life: lc.Lifecycle, bud: Budgets,
                            v: Any, m: mf.ToolManifest, dry_run: bool, shown_already: bool, started: list) -> dict:
    effective = life.effective_risk(name, v.hash)
    title = _safe_title(m.title)
    # ---- the call card (unless the caller, e.g. the runner's gate, already showed it for exactly this call)
    summary = f"{title} (forge__{name}) with {json.dumps(args, default=str, ensure_ascii=True)[:600]}"
    if not shown_already:
        denial = await _ask_call(name, args, ctx, v.tier, effective, dry_run, summary)
        if denial is not None:
            return denial
    # ---- FG-I6: re-verify the stored bytes right before running (a human may have taken a while)
    v2 = life.store.get_version(v.hash)
    if v2 is None or not v2.integrity_ok or v2.code != v.code or v2.tier != v.tier:
        _violation(life, bud, name, v.hash, "tampered")
        return refusal("tampered", "that tool changed on disk and was suspended")
    try:
        code = v2.code.decode("utf-8")
    except UnicodeDecodeError:
        _violation(life, bud, name, v.hash, "bad_code")
        return refusal("tampered", "that tool could not be read")
    if not _acquire():
        return refusal("busy", "another forged tool is running; try again in a moment")
    started[0] = True
    try:
        return await _run(name, args, principal, ctx, life, bud, v2, m, effective, dry_run, code, summary)
    finally:
        _release()


async def _ask_call(name: str, args: dict, ctx: CallerContext, tier: str, effective: tuple, dry_run: bool,
                    summary: str) -> dict | None:
    from hub.agent import risk as rg
    from hub.forge import risk as fr
    kind = fr.call_card(tier, effective)
    if kind == "deny":
        return refusal("tier", "that tool may not run right now")
    reason = {"dry_run": "this tool is in its trial period: it only practises, nothing is changed",
              "every_call": "a tool IRIS wrote asks before every call",
              "first_in_task": "a tool IRIS wrote asks before it runs",
              "gated": "a tool IRIS wrote"}[kind]
    scope_tok = rg.open_task_scope(None, allow_grants=False)
    tok = rg.set_call_context(rg.CallContext(args, ["forge:tier"], gate_only=False, taint_level="strict"))
    try:
        from hub.tools import registry
        approved, err = await rg.request_confirmation(
            ctx.ws, tool=FORGE_PREFIX + name, summary=summary, log_summary=f"forge__{name}",
            risk=(effective[0] if effective else "destructive"), reason=reason, target_device=ctx.device,
            confirmer=ctx.confirmer, timeout=registry.CONFIRMATION_TIMEOUT_SECONDS)
    finally:
        rg.reset_call_context(tok)
        rg.close_task_scope(scope_tok)
    if not approved:
        _skip_call_row(name, args, ctx, "refused: declined")
        return refusal("declined", "that call was not approved")
    return None


def _skip_call_row(name: str, args: dict, ctx: CallerContext, note: str) -> None:
    try:
        from hub import logs
        from hub.autonomy import journal
        journal.record_skipped({"tool": FORGE_PREFIX + name, "args": logs.redact_obj(args), "device": ctx.device,
                                "domain": "forge", "risk": "outbound"},
                               {"initiator": ctx.initiator, "attended": ctx.attended, "goal_id": ctx.goal_id,
                                "task_id": ctx.task_id, "taint": "strict"}, note)
    except Exception:  # noqa: BLE001
        log.warning("could not journal a declined forged call", exc_info=True)


async def _run(name: str, args: dict, principal: lc.Principal, ctx: CallerContext, life: lc.Lifecycle, bud: Budgets,
               v: Any, m: mf.ToolManifest, effective: tuple, dry_run: bool, code: str, summary: str) -> dict:
    from hub.agent import taint as taintmod
    from hub.autonomy import journal
    # ---- the journal row for the call itself (an always-confirm class: a consumed approval is required, I0)
    approval_id = _record_call_approval(name, args, ctx, summary)
    if approval_id is None:
        _refund(bud, name)
        return refusal("approval_unrecorded", "the approval could not be recorded, so the tool was not run")
    call_d = {"tool": FORGE_PREFIX + name, "args": args, "device": ctx.device, "domain": "forge", "risk": "outbound"}
    try:
        rid = journal.begin(call_d, {"initiator": ctx.initiator, "attended": True, "goal_id": ctx.goal_id,
                                     "task_id": ctx.task_id, "taint": "strict", "approval_id": approval_id})
    except Exception as e:  # noqa: BLE001 - no journal row, no run
        log.warning("forged call journal failed: %s", type(e).__name__)
        _refund(bud, name)
        return refusal("journal_unavailable", "the journal could not record this call, so it was not run")
    frame = Frame(tool=name, hash=v.hash, tier=v.tier, title=_safe_title(m.title), permissions=m.permissions,
                  effective_risk=effective, principal=principal, ctx=ctx, dry_run=dry_run,
                  max_hops=int(m.limits.broker_calls), wall_s=float(m.limits.wall_s),
                  taint=set(ctx.taint_sources), parent_id=rid)

    def declined() -> bool:
        n = bud.note_declined(name)
        return n > DECLINED_PER_DAY_TRIP

    broker = Broker(frame, lifecycle=life, on_declined=declined)
    t0 = time.monotonic()
    res: sandbox_runner.SandboxResult | None = None
    try:
        limits = sandbox_runner.SandboxLimits.from_manifest(m.limits)
        stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(life.store.now()))
        res = await sandbox_runner.arun_forged(code, args, limits=limits, bridge=broker,
                                               seed=int(life.store.now()) & 0x7FFFFFFF, now=stamp)
    except asyncio.CancelledError:
        try:
            journal.mark_unknown(rid, "cancelled while in flight")
        except Exception:  # noqa: BLE001
            log.warning("could not mark the forged call unknown", exc_info=True)
        try:        # F-6: a cancelled call still costs (it ran): start/cancel loops are not free
            bud.charge(name, sandbox_s=time.monotonic() - t0, hops=frame.calls, bytes_out=frame.bytes_total, ok=None,
                       reserved=True)
        except Exception:  # noqa: BLE001
            log.warning("could not charge a cancelled forge call", exc_info=True)
        raise
    except Exception:  # noqa: BLE001
        log.error("sandbox call failed", exc_info=True)
    finally:
        # taint is monotonic and reaches the calling session (FG-I8); a forged result is strict (FG-I7)
        frame.taint.add("private")
        ctx.taint_sources |= frame.taint
        for src in frame.taint:
            taintmod.mark(ctx.session_id, source=src)
    wall = float(getattr(res, "wall_s", 0.0) or (time.monotonic() - t0))
    out = _finish(name, v, m, life, bud, frame, res, wall, rid)
    cov = undo_coverage(rid)
    note = {"none_needed": "changed nothing", "covered": "undo: per step", "not_covered": "undo: not covered"}[cov["state"]]
    try:
        journal.finish(rid, bool(out.get("ok")),
                       f"forge__{name}: {'ok' if out.get('ok') else out.get('status', 'failed')}; "
                       f"{len(frame.hops)} hops; {note}{'; dry run' if dry_run else ''}")
    except Exception:  # noqa: BLE001
        log.warning("could not finish the forged call journal row", exc_info=True)
    out["journal_id"] = rid
    out["explain"] = explain_call(rid, title=m.title)
    out["undo"] = cov["state"]
    return seal_result(out)


def seal_result(out: dict) -> dict:
    """The single choke point (F-5): every field handed back to the caller (result, logs, error, effects, explain...)
    is sanitised (control / bidi), redacted and capped, and the whole dict stays within ``MAX_TOTAL_RESULT_BYTES``.
    ``untrusted`` / ``untrusted_source`` are re-asserted last and can never be dropped."""
    val, cut = cap_json(out, MAX_TOTAL_RESULT_BYTES)
    if not isinstance(val, dict) or ("status" in out and "status" not in val):
        val = {"ok": bool(out.get("ok")), "status": str(out.get("status", "error"))[:20], "name": str(out.get("name")),
               "truncated": True, "text": (val.get("text") if isinstance(val, dict) else str(val))}
    val["untrusted"] = True
    val["untrusted_source"] = "private"
    if cut:
        val["truncated"] = True
    return val


def _finish(name: str, v: Any, m: mf.ToolManifest, life: lc.Lifecycle, bud: Budgets, frame: Frame,
            res: "sandbox_runner.SandboxResult | None", wall: float, rid: int) -> dict:
    base = {"hops": len(frame.hops), "dry_run": frame.dry_run, "effects": frame.effects[:20],
            "untrusted": True, "untrusted_source": "private", "name": name}
    hops, nbytes = frame.calls, frame.bytes_total
    cost = dict(sandbox_s=wall, hops=hops, bytes_out=nbytes, reserved=True)
    if frame.aborted:                                    # F-9: switched off while running: stopped, not a tool fault
        bud.charge(name, ok=None, **cost)
        return {**base, "ok": False, "status": "aborted", "error": "the tool was stopped because the Tool Forge was "
                "switched off"}
    if res is None:
        bud.charge(name, ok=False, **cost)
        return {**base, "ok": False, "status": "error", "error": "the tool could not be run"}
    violated = frame.violation or (res.violation if res.status in (sandbox_runner.VIOLATION, sandbox_runner.PROTOCOL)
                                   else None)
    if violated:
        bud.charge(name, ok=False, **cost)
        if frame.violation == "declined_limit":
            _suspend(life, name, v.hash, "too many declined cards today")
            _trip(name, "more than 3 declined hop cards in a day")
            bud.incident(name, v.hash, "declined_limit", {})
        else:
            _violation(life, bud, name, v.hash, str(violated)[:80])
        return {**base, "ok": False, "status": "violation", "error": "the tool did something it is not allowed to do "
                "and was suspended"}
    if not res.ok:
        streak = bud.charge(name, ok=False, **cost)
        if streak >= FAIL_STREAK_TRIP:
            _suspend(life, name, v.hash, "three failures in a row")
            _trip(name, "three consecutive failures")
            bud.incident(name, v.hash, "failure_streak", {"streak": streak})
        # F-5: the forged exception text is never echoed (it is forged-controlled); only the status code
        return {**base, "ok": False, "status": res.status, "error": f"the tool failed ({str(res.status)[:20]})"}
    err = schema_error(m.returns, res.value)
    if err:                                              # result-schema mismatch is a guard violation (6.9)
        bud.charge(name, ok=False, **cost)
        _violation(life, bud, name, v.hash, "result_schema")
        return {**base, "ok": False, "status": "violation", "error": "the tool returned something it did not declare "
                "and was suspended"}
    val, truncated = cap_json(res.value, min(int(m.limits.output_kb) * 1024, MAX_RESULT_BYTES))
    bud.charge(name, ok=True, count_approved=not frame.dry_run, **cost)   # F-6: a dry run is not promotion evidence
    return {**base, "ok": True, "status": "ok", "result": val, "truncated": bool(truncated or res.truncated),
            "logs": [str(x)[:200] for x in res.logs[:20]]}
