"""Plan gate (P01c): the runner's "show the plan, wait for approval, mint the plan grant" step.

Kept out of ``runner.py`` (hotspot H2) so the runner only needs a few lines. Nothing here executes a tool.

Flow (attended, user-initiated, setting ``plan_card_enabled`` on):
  1. the agent's first reply is a plan as JSON (``extract``); ``plan_card.parse_plan`` validates it against the registry and
     computes ``ac`` itself; a plan that tries to set permissions is refused;
  2. ``review`` sends ``{"type": "plan", "plan_id", "task_id", "goal", "steps": [...], "voice_line"}`` and waits for a
     ``plan_response`` frame (``resolve``, called by the websocket reader in ``hub/server.py``): approve | edit | cancel.
     No answer within ``PLAN_TIMEOUT_S`` = cancelled (honest outcome, nothing ran);
  3. approve mints ONE plan grant (``grants.create_plan``) covering only the ``covered`` steps, and only when nothing from
     outside is in the task's context (I1) and the answer came from a writer credential (I3). Always-confirm steps and any
     step outside the plan keep asking through the normal gate (``plan_hook`` consults the grant for attended tasks).

Safety properties, each with a test in ``tests/test_runner_plan.py``:
  * the answer must carry the plan_id of the plan currently shown, from the session the card was sent to;
  * approve / edit need a writer credential, cancel only needs the owning session;
  * edits are re-validated by ``plan_card.apply_edits`` (a tool can never change, steps can never be added);
  * under taint (web, file, voice, clipboard) no grant is minted: the plan is a contract for the model, every step asks.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Mapping

from hub.agent import plan_card
from hub.autonomy import gate, grants

log = logging.getLogger("iris.agent.plan_gate")

SETTING = "plan_card_enabled"
PLAN_TIMEOUT_S = 300.0
MAX_EDIT_ROUNDS = 5
MAX_RESPONSE_JSON = 8000
_SHOW_PLAN = re.compile(r"\b(?:show|let me see|what(?:'s| is)|give me)\s+(?:me\s+)?(?:the\s+|your\s+)?plan\b|\bplan first\b",
                        re.I)

# wire plan_id -> (future, owning session key)
_waiters: dict[str, tuple[asyncio.Future, str | None]] = {}


@dataclass
class Outcome:
    kind: str                      # approved | skipped | cancelled | timeout | invalid
    plan: plan_card.Plan | None = None
    contract: str = ""
    grant_id: str | None = None
    error: str = ""
    covered: int = 0


# ------------------------------------------------------------------------------------------------ detection
def enabled() -> bool:
    try:
        from hub import settings
        return bool(settings.get(SETTING))
    except Exception:  # noqa: BLE001 - settings unreadable: off
        return False


def eligible(ctx: Any) -> bool:
    """Attended, user-initiated chat turn with a live client to show the card to."""
    return (enabled() and getattr(ctx, "source", "user") == "user" and getattr(ctx, "initiator", "user") == "user"
            and bool(getattr(ctx, "attended", True)) and not getattr(ctx, "autonomous", False)
            and getattr(ctx, "sink", None) is not None)


def wants_plan(goal: str) -> bool:
    return bool(_SHOW_PLAN.search(goal or ""))


def extract(content: str | None) -> Mapping | None:
    """The plan object inside an assistant message: ``{"plan": {...}}`` or a bare ``{"goal", "steps"}``, optionally in a
    ```json fence. None when the text is not a plan (ordinary answers are left alone)."""
    text = (content or "").strip()
    if not text or "steps" not in text or len(text) > 60_000:
        return None
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text, flags=re.I)
    start = text.find("{")
    if start < 0:
        return None
    try:
        obj, _end = json.JSONDecoder().raw_decode(text[start:])
    except ValueError:
        return None
    if isinstance(obj, Mapping) and isinstance(obj.get("plan"), Mapping):
        obj = obj["plan"]
    if isinstance(obj, Mapping) and "steps" in obj and "goal" in obj:
        return obj
    return None


# ------------------------------------------------------------------------------------------------ answers
def resolve(wire_id: str, data: Mapping, *, by: str | None, writer: bool | None) -> bool:
    """Called by the websocket reader for a ``plan_response`` frame. False = ignored (unknown id, wrong session, no
    credential for an approve/edit, malformed). Fails closed."""
    entry = _waiters.get(wire_id) if isinstance(wire_id, str) else None
    if entry is None or not isinstance(data, Mapping):
        return False
    fut, owner = entry
    if fut.done() or (owner is not None and by != owner):
        return False
    action = data.get("action")
    if action not in ("approve", "edit", "cancel"):
        return False
    if action in ("approve", "edit") and writer is not True:
        return False                    # I3: only a human with a writer credential approves or reshapes a plan
    edits = data.get("edits")
    if action == "edit":
        try:
            if not isinstance(edits, Mapping) or len(json.dumps(edits, default=str)) > MAX_RESPONSE_JSON:
                return False
        except (TypeError, ValueError):
            return False
    _waiters.pop(wire_id, None)
    fut.set_result({"action": action, "edits": dict(edits) if action == "edit" else None})
    return True


def pending_count() -> int:
    return sum(1 for f, _o in _waiters.values() if not f.done())


# ------------------------------------------------------------------------------------------------ the review
def _card(task_id: str, wire_id: str, plan: plan_card.Plan, prev: list[dict], taint_level: str) -> dict:
    return {"type": "plan", "plan_id": wire_id, "task_id": task_id, "goal": plan.goal, "steps": prev,
            "voice_line": plan_card.voice_line(plan, prev), "tainted": taint_level != "none",
            "timeout_s": int(PLAN_TIMEOUT_S)}


async def review(raw: object, *, task_id: str, send: Callable[[dict], Awaitable[None]], owner: str | None,
                 taint_level: str, remaining_s: float, show_requested: bool = False,
                 tool_check: plan_card.ToolCheck | None = None, timeout_s: float | None = None) -> Outcome:
    """Validate, show, wait, and (on approval) mint the grant. Never raises (except CancelledError)."""
    try:
        plan = plan_card.parse_plan(raw, tool_check=tool_check)
    except plan_card.PlanError as e:
        return Outcome("invalid", error=str(e))
    except Exception as e:  # noqa: BLE001 - a registry hiccup is not a reason to crash the task
        log.warning("plan validation failed: %s", e)
        return Outcome("invalid", error="the plan could not be checked")
    gctx = gate.GateContext(attended=True, initiator="user", taint=taint_level)
    wait_s = PLAN_TIMEOUT_S if timeout_s is None else timeout_s
    for _round in range(MAX_EDIT_ROUNDS + 1):
        prev = plan_card.preview(plan, gctx)
        if not show_requested and all(p["status"] == plan_card.FREE for p in prev):
            return Outcome("skipped", plan)                     # nothing changes anything: no card
        wire_id = f"{task_id}:{plan.plan_id}"
        fut = asyncio.get_running_loop().create_future()
        _waiters[wire_id] = (fut, owner)
        try:
            await send(_card(task_id, wire_id, plan, prev, taint_level))
            try:
                answer = await asyncio.wait_for(fut, timeout=wait_s)
            except asyncio.TimeoutError:
                return Outcome("timeout", plan)
        finally:
            _waiters.pop(wire_id, None)
        action = answer["action"]
        if action == "cancel":
            return Outcome("cancelled", plan)
        if action == "edit":
            try:
                plan = plan_card.apply_edits(plan, answer["edits"], tool_check=tool_check)
            except plan_card.PlanError as e:
                await send({"type": "plan_error", "plan_id": wire_id, "task_id": task_id, "text": str(e)})
            continue                                            # show the (edited or unchanged) plan again
        return _approve(plan, gctx, task_id, remaining_s, taint_level)
    return Outcome("cancelled", plan, error="too many edits")


def _approve(plan: plan_card.Plan, gctx: gate.GateContext, task_id: str, remaining_s: float, taint_level: str) -> Outcome:
    steps = plan_card.to_grant_steps(plan, gctx)
    grant_id = None
    if steps and taint_level == "none":
        ttl = max(1.0, min(grants.PLAN_MAX_TTL_MINUTES, remaining_s / 60.0))
        try:
            g = grants.create_plan(task_id, steps, created_by="owner", ttl_minutes=ttl, taint="none",
                                   note=plan.goal[:200], provenance={"plan_id": plan.plan_id, "via": "plan_card"})
            grant_id = g["id"]
        except grants.GrantError as e:       # nothing is covered; every step simply asks as it would have
            log.info("plan grant not created: %s", e)
    return Outcome("approved", plan, contract=plan_card.contract_text(plan), grant_id=grant_id,
                   covered=len(steps) if grant_id else 0)


# ------------------------------------------------------------------------------------------------ prompt
PLAN_CARD_GUIDE = """## Plan card
If a task needs 3 or more steps and any step changes something (files, settings, apps, messages), or boss asks to see the plan, your FIRST reply must be ONLY this JSON (no tool call, no other text):
{"plan": {"goal": "<one sentence>", "steps": [{"tool": "<tool name>", "summary": "<what and why>", "scope_kind": "path_glob|argv_prefix|host|app_name|exact", "scope": {...}}]}}
scope by kind: path_glob {"pattern": "C:/Users/me/Documents/x/**"}; argv_prefix {"argv": ["git","status"], "cwd": "C:/work"}; host {"hosts": ["example.com"]}; app_name {"names": ["Notepad"]}; exact {"args": {...exact arguments}}.
boss approves or edits the plan. After approval make exactly those calls. Anything else you need is simply asked for. Do not use plan_propose. Never put permissions or approvals in the plan."""
