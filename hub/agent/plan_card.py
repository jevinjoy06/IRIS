"""Plan card (P01a): the schema, validation and preview of "here is what I am about to do" (pure, no I/O).

The agent model writes a plan as JSON. Everything the owner is asked to approve is derived by IRIS from that JSON, never
trusted from it:

  * the tool must exist in the registry (unknown tools are refused; the check is injectable for tests);
  * ``ac`` (always-confirm) is computed here from ``gate.build_call`` + ``journal.always_confirm``; a model-supplied
    ``ac`` is discarded, and privilege-smuggling keys (auto_approve, risk, grant, trusted, approved) refuse the plan;
  * each step carries a ``render`` line built from tool + scope by a fixed template, shown beside the model's own
    ``summary``, so a misleading summary cannot hide what the step really touches (same rule as rule_draft read-back);
  * ``preview`` says per step whether it runs ``free`` (read-only), is ``covered`` (the plan grant will cover it: the same
    validator ``grants.create_plan`` uses says so) or ``asks`` (always-confirm, tainted context, or not coverable).

Nothing here mints a grant or talks to the gate's state: ``to_grant_steps`` only returns the step list for
``grants.create_plan`` (called from an admin human action, I3). Nothing here logs plan text.
"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from typing import Any, Callable, Iterable, Mapping

from hub.autonomy import gate, grants

MAX_STEPS = 12
MAX_GOAL = 300
MAX_SUMMARY = 200
MAX_EXACT_ARGS_JSON = 2000
SCOPE_KINDS = grants.PLAN_STEP_KINDS                       # argv_prefix | path_glob | host | app_name | exact
FORBIDDEN_KEYS = frozenset({"auto_approve", "autoapprove", "risk", "grant", "trusted", "approved", "approve",
                            "skip_confirm", "always_allow", "permission"})
_STEP_KEYS = frozenset({"n", "tool", "summary", "scope_kind", "scope", "ac"})   # `ac` is accepted and DISCARDED
_CTRL = re.compile(r"[\x00-\x1f\x7f​-‏‪-‮⁦-⁩]")
_TOOL_RE = re.compile(r"[A-Za-z0-9_.\-]{1,100}\Z")

ToolCheck = Callable[[str], bool]


class PlanError(ValueError):
    """The model's plan is not acceptable (the reason is safe to show the owner)."""


@dataclass(frozen=True)
class PlanStep:
    n: int
    tool: str
    summary: str
    scope_kind: str
    scope: Mapping[str, Any]
    ac: bool
    render: str


@dataclass(frozen=True)
class Plan:
    goal: str
    steps: tuple[PlanStep, ...]

    @property
    def plan_id(self) -> str:
        return "pl_" + hashlib.sha256(canonical(self).encode("utf-8")).hexdigest()[:16]


def canonical(plan: Plan) -> str:
    return json.dumps({"goal": plan.goal, "steps": [
        {"n": s.n, "tool": s.tool, "scope_kind": s.scope_kind, "scope": s.scope} for s in plan.steps]},
        sort_keys=True, separators=(",", ":"), default=str)


# --------------------------------------------------------------------------------------------- tool registry
def registry_tool_check() -> ToolCheck:
    """Default check: the tool is in the registry's active definitions (lazy import keeps this module light)."""
    from hub.tools import registry
    names = {d["function"]["name"] for d in registry.active_tool_definitions()}
    return lambda t: t in names


# --------------------------------------------------------------------------------------------- helpers
def _clean_text(value: object, limit: int, what: str, *, required: bool = True) -> str:
    if not isinstance(value, str):
        if required:
            raise PlanError(f"{what} must be text")
        return ""
    t = " ".join(_CTRL.sub(" ", value).split())[:limit]
    if required and not t:
        raise PlanError(f"{what} is empty")
    return t


def _args_for(tool: str, kind: str, scope: Mapping) -> dict:
    """The call args a step's scope implies, only to ask IRIS's own risk classifier about it."""
    if kind == "argv_prefix":
        return {"command": " ".join(scope.get("argv") or []), "cwd": scope.get("cwd")}
    if kind == "path_glob":
        pat = str(scope.get("pattern") or "")
        for suf in ("/**", "/*", "\\**", "\\*"):
            if pat.endswith(suf):
                pat = pat[: -len(suf)]
        return {"path": pat}
    if kind == "host":
        hosts = scope.get("hosts") or []
        return {"url": f"https://{hosts[0]}/"} if hosts else {}
    if kind == "app_name":
        names = scope.get("names") or []
        return {"app": names[0]} if names else {}
    if kind == "exact":
        a = scope.get("args")
        return dict(a) if isinstance(a, Mapping) else {}
    return {}


def compute_ac(tool: str, kind: str, scope: Mapping) -> bool:
    """Always-confirm, decided by IRIS only. Fails closed: any doubt is AC."""
    try:
        call = gate.build_call(tool, _args_for(tool, kind, scope))
        from hub.autonomy import journal
        return bool(gate.is_always_confirm(call) or journal.always_confirm(call.risk, call.domain, call.always_confirm))
    except Exception:  # noqa: BLE001 - cannot classify: always-confirm
        return True


def describe(tool: str, kind: str, scope: Mapping) -> str:
    """Fixed-template line shown next to the model's summary (never model text)."""
    if kind == "argv_prefix":
        return f"{tool}: run `{' '.join(scope.get('argv') or [])}` in {scope.get('cwd')}"
    if kind == "path_glob":
        return f"{tool}: files under {scope.get('pattern')}"
    if kind == "host":
        return f"{tool}: sites {', '.join(scope.get('hosts') or [])}"
    if kind == "app_name":
        return f"{tool}: apps {', '.join(scope.get('names') or [])}"
    args = scope.get("args") or {}
    return f"{tool}: exactly {json.dumps(args, sort_keys=True, default=str)[:120]}" if args else f"{tool}: (arguments decided later)"


def _clean_scope(tool: str, kind: str, scope: object) -> dict:
    if not isinstance(scope, Mapping):
        raise PlanError(f"{tool}: scope must be an object")
    if kind == "exact":
        args = scope.get("args", {})
        if not isinstance(args, Mapping):
            raise PlanError(f"{tool}: exact scope needs an args object")
        try:
            blob = json.dumps(args, sort_keys=True, default=str)
        except (TypeError, ValueError) as e:
            raise PlanError(f"{tool}: args are not plain data") from e
        if len(blob) > MAX_EXACT_ARGS_JSON:
            raise PlanError(f"{tool}: args are too large for a plan step")
        return {"args": json.loads(blob)}
    dom = _domain_for_validation(tool)
    try:
        return grants._validate_scope(kind, scope, tool, dom)
    except grants.GrantError as e:
        raise PlanError(f"{tool}: {e}") from e


def _domain_for_validation(tool: str) -> str:
    from hub.autonomy import domains
    return domains.domain_of(tool, {}, "none")


# --------------------------------------------------------------------------------------------- parsing
def parse_plan(raw: object, *, tool_check: ToolCheck | None = None) -> Plan:
    """Validate the model's plan (a JSON string or an already-parsed object). Raises PlanError."""
    if isinstance(raw, (bytes, bytearray)):
        raw = raw.decode("utf-8", "replace")
    if isinstance(raw, str):
        if len(raw) > 60_000:
            raise PlanError("the plan is too long")
        try:
            raw = json.loads(raw)
        except ValueError as e:
            raise PlanError("the plan is not valid JSON") from e
    if not isinstance(raw, Mapping):
        raise PlanError("the plan must be an object")
    goal = _clean_text(raw.get("goal"), MAX_GOAL, "goal")
    steps_raw = raw.get("steps")
    if not isinstance(steps_raw, (list, tuple)) or not 1 <= len(steps_raw) <= MAX_STEPS:
        raise PlanError(f"a plan has 1-{MAX_STEPS} steps")
    check = tool_check or registry_tool_check()
    steps: list[PlanStep] = []
    for i, s in enumerate(steps_raw):
        if not isinstance(s, Mapping):
            raise PlanError(f"step {i + 1} must be an object")
        bad = {str(k).lower() for k in s} & FORBIDDEN_KEYS
        if bad:
            raise PlanError(f"step {i + 1} tries to set {sorted(bad)[0]}; permissions come from the owner, not the plan")
        tool = s.get("tool")
        if not isinstance(tool, str) or not _TOOL_RE.match(tool) or not check(tool):
            raise PlanError(f"step {i + 1}: unknown tool")
        kind = s.get("scope_kind", "exact")
        if kind not in SCOPE_KINDS:
            raise PlanError(f"step {i + 1}: scope_kind must be one of {', '.join(SCOPE_KINDS)}")
        scope = _clean_scope(tool, kind, s.get("scope", {} if kind == "exact" else None))
        summary = _clean_text(s.get("summary"), MAX_SUMMARY, f"step {i + 1} summary")
        steps.append(PlanStep(n=i + 1, tool=tool, summary=summary, scope_kind=kind, scope=scope,
                              ac=compute_ac(tool, kind, scope), render=describe(tool, kind, scope)))
    return Plan(goal=goal, steps=tuple(steps))


# --------------------------------------------------------------------------------------------- preview
FREE, COVERED, ASKS = "free", "covered", "asks"


def _grant_step(step: PlanStep) -> dict:
    scope = step.scope
    if step.scope_kind == "exact":
        call = gate.build_call(step.tool, dict(scope.get("args") or {}))
        scope = {"fingerprint": call.args_hash}
    return {"tool": step.tool, "scope_kind": step.scope_kind, "scope": dict(scope)}


def _is_read_only(step: PlanStep) -> bool:
    try:
        call = gate.build_call(step.tool, _args_for(step.tool, step.scope_kind, step.scope))
        return bool(call.read_only) and not gate.is_always_confirm(call)
    except Exception:  # noqa: BLE001
        return False


def preview(plan: Plan, ctx: gate.GateContext | None = None) -> list[dict]:
    """Per step: ``free`` (read-only), ``covered`` (the plan grant will cover it) or ``asks`` (it will ask at the time)."""
    tainted = ctx is not None and ctx.taint_level != "none"
    out = []
    for s in plan.steps:
        if s.ac:
            status = ASKS
        elif _is_read_only(s):
            status = FREE
        elif tainted:
            status = ASKS
        elif s.scope_kind == "exact" and not s.scope.get("args"):
            status = ASKS                                   # nothing known now, so nothing a grant could match
        else:
            try:
                grants._validate_plan_step(s.n - 1, _grant_step(s))
                status = COVERED
            except grants.GrantError:
                status = ASKS
        out.append({"n": s.n, "tool": s.tool, "summary": s.summary, "render": s.render, "ac": s.ac, "status": status})
    return out


def to_grant_steps(plan: Plan, ctx: gate.GateContext | None = None) -> list[dict]:
    """The steps for ``grants.create_plan``: only the ``covered`` ones (free steps need none, asking steps cannot have one)."""
    return [_grant_step(s) for s, p in zip(plan.steps, preview(plan, ctx)) if p["status"] == COVERED]


# --------------------------------------------------------------------------------------------- edits
def apply_edits(plan: Plan, edits: object, *, tool_check: ToolCheck | None = None) -> Plan:
    """Owner edits: ``{"remove": [n, ...], "scope": {n: <new scope>}}``. A step's tool can never change and steps cannot
    be added; the whole plan is re-validated, and the result must keep at least one step."""
    if not isinstance(edits, Mapping) or set(edits) - {"remove", "scope"}:
        raise PlanError("edits may only remove steps or change a step's scope")
    remove = edits.get("remove", [])
    scope_edits = edits.get("scope", {})
    if (not isinstance(remove, (list, tuple)) or not isinstance(scope_edits, Mapping)
            or any(isinstance(n, bool) or not isinstance(n, int) for n in remove)):
        raise PlanError("bad edits")
    by_n = {s.n: s for s in plan.steps}
    if any(n not in by_n for n in remove):
        raise PlanError("no such step")
    raw_steps = []
    for s in plan.steps:
        if s.n in remove:
            continue
        sc: Any = s.scope
        for k, v in scope_edits.items():
            if str(k) == str(s.n):
                sc = v
        raw_steps.append({"tool": s.tool, "summary": s.summary, "scope_kind": s.scope_kind, "scope": sc})
    if any(str(k) not in {str(n) for n in by_n} for k in scope_edits):
        raise PlanError("no such step")
    if not raw_steps:
        raise PlanError("nothing left to do: cancel the plan instead")
    return parse_plan({"goal": plan.goal, "steps": raw_steps}, tool_check=tool_check or (lambda t: t in {s.tool for s in plan.steps}))


# --------------------------------------------------------------------------------------------- presentation
def voice_line(plan: Plan, prev: Iterable[Mapping] | None = None) -> str:
    """What the voice client says: the owner's chance to say "go" or tap to edit. Built from steps, not model prose."""
    prev = list(prev) if prev is not None else preview(plan)
    n = len(plan.steps)
    parts = [f"{p['n']}, {p['summary']}" + (" (I will ask first)" if p["status"] == ASKS else "") for p in prev[:6]]
    more = f", and {n - 6} more" if n > 6 else ""
    return f"I'll do {n} thing{'s' if n != 1 else ''}: " + "; ".join(parts) + more + ". Say go, or tap to edit."


def contract_text(plan: Plan) -> str:
    """The approved plan as the contract injected into the agent prompt (IRIS-built, summaries only as labels)."""
    lines = [f"Approved plan for: {plan.goal}"]
    lines += [f"{s.n}. {s.render}" for s in plan.steps]
    lines.append("Do only these steps. Anything outside this list needs its own confirmation.")
    return "\n".join(lines)
