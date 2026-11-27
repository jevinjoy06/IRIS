"""Goal tools (autonomy refresh R08): ``goal_checkpoint`` and ``goal_control``, registered as extension tools.

``goal_checkpoint`` is how a goal episode reports back. Security-relevant properties (see tests/test_goal_loop.py):
  * it takes NO goal id. The goal is the one the executor is running this episode for (a context variable the
    executor sets), so an episode can only ever write to its OWN goal, never another one;
  * it changes no hub state by itself: it records a proposal (plan / status / note / evidence) in an in-memory
    collector that the executor reads after the episode and validates again. A plan is validated here as well so the
    model gets the error back, but the executor never trusts what it stored;
  * outside a goal episode it refuses.
Risk class: read-only for the gate (``risk.READ_ONLY_TOOLS``), domain ``observe`` -- internal, no approval.

``goal_control`` (pause / resume / cancel, resume may carry the owner's answer to an escalation) changes goal state
for the owner. Risk class: ``GATED_BY_DESIGN`` (asks under taint/autonomy like other state changes), domain
``automation`` (unattended it is "suggest only" at the default dial). It also refuses to run from inside a goal
episode, so a goal can never un-pause, answer or cancel itself or another goal.
"""
from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from typing import Any, Mapping

from hub import clock as hub_clock
from hub.autonomy import budgets, goals, planner

log = logging.getLogger("iris.tools.goal")

NAMES = ("goal_checkpoint", "goal_control")
MAX_NOTE = 500
MAX_EVIDENCE = 20
MAX_PLAN_SUBMISSIONS = 2      # the plan and ONE repair attempt, then notify-only

DEFINITIONS: list[dict] = [
    {"type": "function", "function": {
        "name": "goal_checkpoint",
        "description": ("Report progress on the goal you are working on (only valid inside a goal episode). In the "
                        "planning phase pass plan=[{id, text, side_effecting, verify:{kind, spec}}] (max 12 steps). "
                        "In a step pass status and a short note; evidence is the audit sequence numbers of the "
                        "actions you took. The hub checks the outcome itself; claiming done changes nothing without it."),
        "parameters": {"type": "object", "properties": {
            "status": {"type": "string", "enum": list(planner.STATUSES)},
            "note": {"type": "string", "description": "one or two sentences"},
            "evidence": {"type": "array", "items": {"type": "integer"}},
            "plan": {"type": "array", "items": {"type": "object"}},
        }}}},
    {"type": "function", "function": {
        "name": "goal_control",
        "description": ("Pause, resume or cancel a goal for the owner. resume may carry the owner's answer to a "
                        "question the goal asked (note). Not usable from inside a running goal."),
        "parameters": {"type": "object", "properties": {
            "action": {"type": "string", "enum": ["pause", "resume", "cancel"]},
            "goal_id": {"type": "string"},
            "note": {"type": "string"},
        }, "required": ["action", "goal_id"]}}},
]


@dataclass
class Collector:
    """What the model said through ``goal_checkpoint`` during one episode (a proposal, never a state change)."""
    goal_id: str
    phase: str                                   # plan | step | verify
    plan: list[dict] | None = None
    status: str = ""
    note: str = ""
    evidence: list[int] = field(default_factory=list)
    calls: int = 0
    rejections: list[str] = field(default_factory=list)     # why each submitted plan was refused (this episode)


_ACTIVE: dict[str, Collector] = {}


def begin(goal_id: str, phase: str) -> Collector:
    c = Collector(goal_id, phase)
    _ACTIVE[goal_id] = c
    return c


def end(goal_id: str) -> Collector | None:
    return _ACTIVE.pop(goal_id, None)


def _checkpoint(args: Mapping) -> dict:
    gid = budgets._goal_var.get()
    c = _ACTIVE.get(gid) if gid else None
    if c is None:
        return {"ok": False, "error": "goal_checkpoint is only valid inside a goal episode"}
    c.calls += 1
    if c.calls > 20:
        return {"ok": False, "error": "too many checkpoint calls in one episode"}
    if args.get("plan") is not None:
        if c.phase != "plan":
            return {"ok": False, "error": "a plan can only be submitted in the planning phase"}
        if len(c.rejections) >= MAX_PLAN_SUBMISSIONS:
            return {"ok": False, "error": "plan rejected twice; no more repair attempts. I will tell the owner instead "
                                          "of acting: " + c.rejections[-1][:200]}
        try:
            c.plan = planner.validate_plan(args["plan"])
        except planner.PlanError as e:
            c.rejections.append(str(e)[:400])
            left = MAX_PLAN_SUBMISSIONS - len(c.rejections)
            return {"ok": False, "error": f"plan rejected: {e}" + (" You have ONE repair attempt: resubmit a corrected "
                                                                  "plan." if left else " That was the repair attempt.")}
        return {"ok": True, "steps": len(c.plan)}
    status = args.get("status")
    if status is not None:
        if status not in planner.STATUSES:
            return {"ok": False, "error": f"status must be one of {list(planner.STATUSES)}"}
        c.status = status
    note = args.get("note")
    if note is not None:
        if not isinstance(note, str):
            return {"ok": False, "error": "note must be text"}
        c.note = note.strip()[:MAX_NOTE]
    ev = args.get("evidence")
    if ev is not None:
        if (not isinstance(ev, list) or len(ev) > MAX_EVIDENCE
                or any(isinstance(x, bool) or not isinstance(x, int) or x < 0 for x in ev)):
            return {"ok": False, "error": f"evidence must be up to {MAX_EVIDENCE} audit sequence numbers"}
        c.evidence = list(ev)
    return {"ok": True}


def control(action: str, goal_id: str, note: str = "") -> dict:
    """Pause / resume / cancel a goal (also the owner-answer path for an escalation). Never called by an episode."""
    if budgets._goal_var.get():
        return {"ok": False, "error": "goal_control cannot be used from inside a running goal"}
    if action not in ("pause", "resume", "cancel"):
        return {"ok": False, "error": "action must be pause, resume or cancel"}
    if not isinstance(goal_id, str) or not goal_id:
        return {"ok": False, "error": "goal_id is required"}
    note = (note or "").strip()[:goals.MAX_NOTE]
    try:
        g = goals.get(goal_id)
        if action == "pause":
            g = goals.transition(goal_id, "paused", actor="iris", reason="goal_control pause", paused_by="user")
        elif action == "cancel":
            g = goals.transition(goal_id, "cancelled", actor="iris", reason="goal_control cancel")
        else:
            if g["status"] not in ("paused", "blocked", "waiting"):
                return {"ok": False, "error": f"a {g['status']} goal cannot be resumed"}
            if g["status"] == "paused" and g.get("paused_by") == "killswitch":
                return {"ok": False, "error": "this goal is held by the kill switch; resume that first"}
            if g["status"] == "waiting" and g.get("wait_kind") == "approval":
                return {"ok": False, "error": "this goal is waiting for an approval; answer the card"}
            if note:
                goals.add_note(goal_id, "user", note)
            g = goals.transition(goal_id, "active", actor="iris", reason="goal_control resume",
                                 next_run_at=hub_clock.get().now().isoformat(timespec="seconds"))
            _reset_attempts(goal_id)
            g = goals.get(goal_id)
    except goals.GoalError as e:
        return {"ok": False, "error": str(e)}
    return {"ok": True, "goal": {"id": g["id"], "title": g["title"], "status": g["status"]}}


def answer_question(goal_id: str, question_id: str, answer: Any, *, attended: bool, tainted: bool,
                    voice: bool = False) -> dict:
    """Record the owner's reply to a ``user_confirm`` question. For the authenticated REST / card / voice-session
    layer (it knows ``attended`` and ``tainted``); NOT an agent tool. The executor believes a reply only when it
    names the pending ``question_id``, was attended, was not tainted and is an explicit affirmative
    (``verify.confirm_verdict``). Never reactivates the goal by itself beyond a normal resume."""
    if budgets._goal_var.get():
        return {"ok": False, "error": "cannot answer from inside a running goal"}
    try:
        g = goals.get(goal_id)
        if g["status"] != "waiting" or g.get("wait_kind") != "user":
            return {"ok": False, "error": "this goal is not waiting for you"}
        text = answer if isinstance(answer, str) else ("yes" if answer is True else "no")
        goals.add_note(goal_id, "user", str(text)[:goals.MAX_NOTE],
                       {"confirm_id": str(question_id), "attended": bool(attended), "tainted": bool(tainted), "voice": bool(voice),
                        "answer": answer if isinstance(answer, (str, bool)) else None})
        goals.transition(goal_id, "active", actor="user", reason="answered",
                         next_run_at=hub_clock.get().now().isoformat(timespec="seconds"))
    except goals.GoalError as e:
        return {"ok": False, "error": str(e)}
    return {"ok": True}


def _reset_attempts(goal_id: str) -> None:
    """An owner answer starts a fresh attempt count and clears the backoff/escalation marks."""
    from hub import memory
    conn = memory._connect()
    try:
        conn.execute("UPDATE goals SET attempt=0, backoff_until=NULL, escalated_at=NULL WHERE id=?", (goal_id,))
        conn.commit()
    finally:
        conn.close()


def dispatch(name: str, tool_input: dict) -> str:
    args = tool_input if isinstance(tool_input, Mapping) else {}
    try:
        if name == "goal_checkpoint":
            out = _checkpoint(args)
        elif name == "goal_control":
            out = control(str(args.get("action") or ""), args.get("goal_id") or "", str(args.get("note") or ""))
        else:
            out = {"ok": False, "error": f"unknown tool {name}"}
    except Exception as e:  # noqa: BLE001 - a tool never raises into the runner
        log.exception("%s failed", name)
        out = {"ok": False, "error": f"{type(e).__name__}"}
    return json.dumps(out)


def definition(name: str) -> dict:
    return next(d for d in DEFINITIONS if d["function"]["name"] == name)


def register() -> None:
    from hub.tools import registry
    registry.register_extension(DEFINITIONS, dispatch)


def unregister() -> None:
    from hub.tools import registry
    registry.unregister_extension(NAMES)
