"""Lane P, chunk P3 (prepared): the one seam between the risk gate and ``plans.match``.

``hub/agent/risk._request_confirmation`` (shared policy file, merged AFTER lane W's W3) calls ``consult`` just before its
existing task-scope check. This module holds all the logic so the patch in risk.py stays a few lines:

    verdict = plan_hook.consult(task_id=task_id, tool=tool, args=call.args if call else None, device=target_device,
                                risk=risk, codes=codes, call_taint=call.taint_level if call else None)
    if verdict.approved:                         # an exact, ticked, frozen plan call: no card
        confirm_log.requested(...); confirm_log.resolved(..., decision="auto_plan", scope="plan", latency_s=0.0)
        return True, None
    if verdict.context:                          # off-plan: the normal card, with the plan header
        request["plan_context"] = verdict.context
    ... (after the human answers) ...
    if verdict.deviation and not approved:
        plan_hook.on_declined(verdict, tool)

Fail closed: any exception in here is "no plan applies" (the normal card shows). Nothing here can approve a call that
``plans.match`` did not return a ``Hit`` for, and a Hit is only an exact frozen ticked call (see plans.py).
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, Mapping

from hub.autonomy import plans, taintscope

log = logging.getLogger("iris.autonomy.plan_hook")


@dataclass(frozen=True)
class Verdict:
    approved: bool = False
    hit: plans.Hit | None = None
    deviation: plans.Deviation | None = None

    @property
    def context(self) -> dict | None:
        """The ``plan_context`` block for the normal confirm card ("Not in your approved plan" / "Not in plan order")."""
        d = self.deviation
        if d is None:
            return None
        return {"plan_id": d.plan_id, "reason": d.reason, "nearest": d.nearest, "suspended": d.suspended,
                "header": ("Not in plan order" if d.reason.startswith("skips") else "Not in your approved plan")}


NONE = Verdict()
_UNSET: Any = object()      # consult() called without the registry's dispatched args (unit use): no comparison


def effective_taint(call_taint: str | None) -> str:
    """The worse of the taint the runner attached to this call and the task's creator taint contextvar (the runner
    sets it around the dispatch, so a confirmation raised inside ``async_dispatch`` sees it)."""
    return taintscope.worse(call_taint or "none", taintscope.creator_level.get())


def _plan_grant_covers(tool: str, args: Mapping, device: str | None, call_taint: str | None) -> bool:
    """P01c: an attended task's call covered by the plan grant the owner approved on the plan card (grants.plan_covers:
    same task, a listed step's matcher, uses left, not expired, never AC/home, and dead under ANY taint). The grant is
    looked up for the task of the current risk scope; any problem = not covered."""
    try:
        if effective_taint(call_taint) != "none":
            return False
        from hub.autonomy import gate, grants
        call = gate.build_call(tool, args, device)
        return grants._match_plan(call, gate.GateContext(attended=True, initiator="user", taint="none")) is not None
    except Exception:  # noqa: BLE001 - never approve on an error
        log.exception("plan grant consult failed; asking as normal")
        return False


def consult(*, task_id: str | None, tool: str, args: Mapping | None, device: str | None, risk: str,
            codes: list[str] | tuple[str, ...] = (), call_taint: str | None = None, dispatched_args: Any = _UNSET) -> Verdict:
    try:
        if not task_id or not isinstance(args, Mapping):
            return NONE
        # A call aimed at another device is never plan-covered (the plan card cannot vouch for what a remote machine
        # does, and the card names the device): it always asks. Same rule as plans.classify, enforced again here.
        if args.get("target_device"):          # (``device`` is only the origin device the card is shown on: not a remote target)
            return NONE
        from hub.tools import registry
        coerced, err = registry.validate_args(tool, dict(args))     # the hash is over what the runner dispatches
        if err:
            return NONE
        # ``device`` (the card's target = the task's ORIGIN device) is not part of a plan call's identity: a call's own
        # ``target_device`` is already inside its args. A plan call with an explicit ``device`` never matches here.
        if dispatched_args is not _UNSET:
            if not isinstance(dispatched_args, Mapping):      # the gate always knows what it will run; unknown = ask
                return NONE
            d2, derr = registry.validate_args(tool, dict(dispatched_args))
            if derr or d2 != coerced:          # a nested call (skill/scene step) inherited the OUTER call's args: not a plan call
                return NONE
        r = plans.match(task_id, tool, coerced, None, risk_class=risk, taint_level=effective_taint(call_taint),
                        codes=tuple(codes))
        if isinstance(r, plans.Hit):
            ctx = plans.current_context()
            if ctx is not None:          # the runner journals approved_ac hits after the call (design 2.5)
                ctx.hits.append((r, dict(coerced)))
            return Verdict(approved=True, hit=r)
        if isinstance(r, plans.Deviation):
            return Verdict(deviation=r)
        if _plan_grant_covers(tool, coerced, device, call_taint):
            return Verdict(approved=True)
        return NONE
    except Exception:  # noqa: BLE001 - never approve on an error
        log.exception("plan consult failed; asking as normal")
        return NONE


def on_declined(verdict: Verdict, tool: str) -> None:
    """The owner declined an off-plan card: an always-confirm-class tool pauses the plan."""
    try:
        if verdict.deviation is not None:
            plans.note_declined(verdict.deviation.plan_id, tool)
    except Exception:  # noqa: BLE001
        log.exception("plan note_declined failed")
