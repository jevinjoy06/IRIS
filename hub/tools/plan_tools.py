"""``plan_propose``: propose the exact calls of a multi-step task; the owner approves ONCE on one card.

WIRED in integ/batch-6 (registry branch, risk rows, plan_hook.consult, pending_confirmations extras, server.py). Original integration patch:

  1. hub/tools/registry.py: append ``plan_tools.TOOL_DEFINITIONS`` to ``TOOL_DEFINITIONS`` and add, next to the
     ``scene_run`` branch of ``_async_dispatch``::

         elif tool_name == "plan_propose":     # shows its own plan card; needs the live ws
             from hub.tools import plan_tools
             result = await plan_tools.run_with_context(tool_input, ws, origin_device_id, confirmer)

     and in ``_summarize``: ``if tool_name == "plan_propose": return plan_tools.summarize(tool_input)``.
  2. hub/agent/risk.py (policy rows + hook):
       * ``GATED_BY_DESIGN |= {"plan_propose"}`` and ``_STATIC_ASSESS["plan_propose"] = lambda a: None`` (its only
         effect is to show a card; it is NOT in TRUSTED_INTERNAL_TOOLS because its args are model text),
       * a ``TAINT_POLICY["plan_propose"] = "gated"`` row (same value the other GATED_BY_DESIGN tools use),
       * the ``plan_hook.consult`` call in ``_request_confirmation`` described in hub/autonomy/plan_hook.py.
  3. hub/autonomy/domains.py: ``plan_propose`` -> domain ``automation``; hub/connectors/egress.py: class ``local``;
     ``extra.py`` FAMILIES-APPEND row; regenerate docs/TOOLS.md with scripts/tools_doc.py.
  4. hub/pending_confirmations.py: ``resolve(..., ttl_min=None)`` stores ``{"ttl_min": parse, "stepwise": scope ==
     "stepwise"}`` (fail closed: only literal 5/15/60; ``stepwise`` only when ``scope == "stepwise"``), plus
     ``take_extras(request_id)``; hub/server.py ``confirm_response`` passes ``ttl_min=data.get("ttl_min")``.
     ``_NEVER_APPROVE_VIA`` (voice) already applies to every request id, including plan cards.
  Until step 4 lands the card still works: a plain approve ticks every box with the default 15 min TTL.

Safety (see hub/autonomy/plans.py): attended, user-initiated tasks only; strict taint refused; the call set is frozen
at proposal and the owner can only tick fewer rows; always-ask classes get no row; the generic card is replaced by the
plan card (what the card shows is what is frozen; a card too large to show is refused at validation).
"""
from __future__ import annotations

import asyncio
import json
import logging
import uuid

from hub import pending_confirmations
from hub.autonomy import plans, taintscope

log = logging.getLogger("iris.tools.plan")

TOOL_DEFINITIONS = [
    {"type": "function", "function": {
        "name": "plan_propose",
        "description": "Before a task with 3 or more side-effecting calls, propose the exact calls as a plan. The user "
                       "approves once; ticked calls then run without asking again. Anything not on the plan, or out of "
                       "order, still asks. Only for tasks the user is present for.",
        "parameters": {"type": "object", "required": ["goal", "steps"], "properties": {
            "goal": {"type": "string", "description": "One sentence: what the plan achieves (max 200 chars)"},
            "steps": {"type": "array", "items": {"type": "object", "required": ["tool", "calls"], "properties": {
                "tool": {"type": "string"},
                "note": {"type": "string", "description": "why this step (max 120 chars)"},
                "calls": {"type": "array", "items": {"type": "object", "required": ["args"], "properties": {
                    "args": {"type": "object", "description": "the exact arguments that will be used"},
                    "device": {"type": "string"},
                    "pin": {"type": "string", "enum": ["all", "all_but_content"],
                            "description": "all_but_content: only for docs_write / file_write to a NEW file, "
                                           "when the text is written later"}}}}}}},
            "ttl_min": {"type": "integer", "enum": [5, 15, 60]}}}}},
]
PLAN_TOOL_NAMES = frozenset(d["function"]["name"] for d in TOOL_DEFINITIONS)
REFUSE_UNATTENDED = "plans need you present; this task will ask step by step or park"
ANSWER_TIMEOUT_S = pending_confirmations.EXTENDED_DEADLINE_S


def summarize(args: dict) -> str:
    """Card text for the generic fallback: the goal and every call in full (what is shown is what is frozen)."""
    try:
        plan = plans.validate(args.get("goal"), args.get("steps"), args.get("ttl_min"), taint="none")
    except plans.PlanError as e:
        return f"propose a plan (invalid: {e})"
    lines = [f"plan: {plan['goal']}"]
    for s in plan["steps"]:
        lines.append(f"step {s['step']}: {s['tool']}" + (f" - {s['note']}" if s["note"] else ""))
        lines.extend(f"  {s['step']}.{c['idx']} [{c['coverage']}] {c['summary']}" for c in s["calls"])
    return "\n".join(lines)


def _fallback_text(block: dict) -> str:
    """The ``command`` text an older client shows for ``kind: plan`` (it ignores the structured block)."""
    out = [f"PLAN: {block['goal']}"]
    for s in block["steps"]:
        out.append(f"step {s['step']}: {s['tool']}" + (f" ({s['note']})" if s["note"] else ""))
        out.extend(f"  {c['id']} [{c['coverage']}] {c['detail']}" for c in s["calls"])
    return "\n".join(out)[:2 * plans.CARD_LIMIT_SINGLE]


async def run_with_context(args: dict, ws=None, device: str | None = None, confirmer=None) -> dict:
    ctx = plans.current_context()
    if ctx is None or not plans.present_here():
        return {"ok": False, "error": REFUSE_UNATTENDED}
    if ws is None or confirmer is not None:       # no screen to show a plan on (or a caller-supplied confirmer)
        return {"ok": False, "error": "I can't show a plan card here; I'll ask step by step"}
    taint = taintscope.creator_level.get()
    try:
        plan = plans.validate(args.get("goal"), args.get("steps"), args.get("ttl_min"), taint=taint)
    except plans.PlanError as e:
        return {"ok": False, "error": str(e)}
    request_id = str(uuid.uuid4())
    pid = plans.create(plan, task_id=ctx.task_id, session_id=ctx.session_id, origin_device=device or ctx.origin_device,
                       request_id=request_id)
    block = plans.card_block(pid)
    has_ac = any(c["coverage"] == "approved_ac" for s in block["steps"] for c in s["calls"])
    request = {"type": "confirm_required", "request_id": request_id, "kind": "plan", "tool": "plan_propose",
               "command": _fallback_text(block), "target_device": device, "risk": "destructive" if has_ac else "none",
               "reason": "approve a plan once instead of each step", "scopes": ["once"], "plan": block}
    answer, extras = None, {}
    future = pending_confirmations.create(request_id, owner=pending_confirmations.owner_key(ws))
    try:
        await pending_confirmations.send_request(ws, request)
        answer = await pending_confirmations.await_answer(future, ANSWER_TIMEOUT_S)
        take = getattr(pending_confirmations, "take_extras", None)       # added by the P3 patch (step 4)
        extras = take(request_id) if callable(take) else {}
        rows = pending_confirmations.take_rows(request_id)
    except asyncio.TimeoutError:
        plans.decline(pid)
        return {"ok": False, "error": "the plan timed out unanswered; nothing was approved"}
    except Exception as e:  # noqa: BLE001 - could not ask: nothing approved
        log.warning("plan card failed: %s", type(e).__name__)
        plans.decline(pid)
        return {"ok": False, "error": "could not show the plan; I'll ask step by step"}
    finally:
        pending_confirmations.discard(request_id)
        pending_confirmations.take_scope(request_id)
    if answer is not True:
        plans.decline(pid, stepwise=bool((extras or {}).get("stepwise")))
        return {"ok": False, "error": ("you chose to be asked each time; carrying on step by step"
                                       if (extras or {}).get("stepwise") else "you declined the plan")}
    try:
        res = plans.approve(pid, rows=rows, ttl_min=(extras or {}).get("ttl_min", plans.DEFAULT_TTL_MIN),
                            decided_by="user:plan_card", taint_now=taintscope.creator_level.get())
    except plans.PlanError as e:
        return {"ok": False, "error": str(e)}
    return {"ok": True, **res, "note": "Run the steps in order. Calls not on the plan will ask."}


async def run(name: str, args: dict, origin_device_id: str | None = None) -> dict:
    """The plain path (no ws): plans need a screen and the owner present."""
    if name == "plan_propose":
        return {"ok": False, "error": REFUSE_UNATTENDED}
    return {"ok": False, "error": f"unknown tool: {name}"}
