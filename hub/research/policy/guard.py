"""Tool-dispatch hook: any research / person-lookup tool MUST pass the subject gate first.

* ``@requires_subject_gate("tool_name")`` wraps a tool handler ``fn(tool_input: dict, ...)``. At call
  time it asks the configured gate provider to classify ``tool_input[request_key]`` (and the optional
  stated ``purpose``). No provider, a provider error, an ask, or a decline all DENY (default-deny);
  the tool body never runs.
* ``dispatch_check(tool_name)`` is called from ``hub.tools.registry`` dispatch: a tool whose name
  looks like research/person lookup but is not registered as gated is refused.
* ``unguarded_research_tools(names)`` / ``assert_research_tools_gated`` back the registry test that
  fails when a research tool lacks the guard.
"""
from __future__ import annotations

import asyncio
import functools
import inspect
import json
import logging
import re
from contextvars import ContextVar
from typing import Any, Callable, Iterable, Protocol

from hub.research.policy.copy import copy_key_for, render
from hub.research.policy.tiers import Action, Decision

log = logging.getLogger("iris.research.guard")

RESEARCH_TOOL_NAME = re.compile(
    r"research|person|people|osint|background_check|dossier|find_(?:person|people)|lookup_|people_search|whois_person|"
    r"profile_lookup|deep_search|exposure|social_lookup", re.I)

_GATED: dict[str, Callable] = {}
current_decision: ContextVar[Decision | None] = ContextVar("research_subject_decision", default=None)


class GateProvider(Protocol):
    def check(self, request: str, *, purpose: str | None = None, tool: str = "") -> Decision: ...


_provider: GateProvider | None = None


def set_gate_provider(provider: GateProvider | None) -> None:
    """Install (or clear) the process-wide gate. Cleared/unset means every gated tool is denied."""
    global _provider
    _provider = provider


def get_gate_provider() -> GateProvider | None:
    return _provider


def _deny(tool: str, reasons: list[str], message: str, *, follow_up: str | None = None) -> str:
    return json.dumps({"ok": False, "declined": True, "tool": tool, "reasons": reasons, "error": message,
                       **({"follow_up": follow_up} if follow_up else {})})


def _evaluate(tool: str, tool_input: Any, request_key: str, purpose_key: str) -> tuple[Decision | None, str | None]:
    """Return (decision, None) when allowed, else (None, denial_json). Fail closed on every failure."""
    prov = _provider
    if prov is None:
        return None, _deny(tool, ["gate_unreachable"], "Research is unavailable: the subject policy gate is not reachable, "
                           "so I'm not running it.")
    if not isinstance(tool_input, dict):
        return None, _deny(tool, ["bad_input"], "That research request was malformed, so I didn't run it.")
    request = tool_input.get(request_key) or tool_input.get("query") or tool_input.get("subject") or ""
    if not isinstance(request, str) or not request.strip():
        return None, _deny(tool, ["empty_request"], "Tell me what to research and I'll check it first.")
    purpose = tool_input.get(purpose_key)
    try:
        decision = prov.check(request, purpose=purpose if isinstance(purpose, str) else None, tool=tool)
    except Exception as e:  # noqa: BLE001 - unreachable/erroring gate => default-deny
        log.error("subject gate unreachable for %s: %s", tool, e)
        return None, _deny(tool, ["gate_error"], "Research is unavailable: the subject policy gate didn't answer, "
                           "so I'm not running it.")
    if not isinstance(decision, Decision):
        return None, _deny(tool, ["gate_bad_answer"], "The subject policy gate gave an unusable answer, so I'm not running it.")
    if decision.action is Action.ALLOW:
        return decision, None
    if decision.action is Action.ASK:
        return None, _deny(tool, list(decision.reasons), decision.follow_up or "I need one more detail first.",
                           follow_up=decision.follow_up)
    c = render(decision.copy_key or copy_key_for(decision.reasons))
    return None, _deny(tool, list(decision.reasons), c.text())


def requires_subject_gate(name: str | None = None, *, request_key: str = "query", purpose_key: str = "purpose"):
    """Decorator for research/person-lookup tool handlers (sync or async): ``handler(tool_input, ...)``."""
    def wrap(fn: Callable) -> Callable:
        tool = name or fn.__name__
        takes_decision = "subject_decision" in inspect.signature(fn).parameters

        def _run_args(kwargs: dict, decision: Decision) -> dict:
            return {**kwargs, "subject_decision": decision} if takes_decision else kwargs

        if inspect.iscoroutinefunction(fn):
            @functools.wraps(fn)
            async def awrapper(tool_input, *a, **kw):
                decision, denial = _evaluate(tool, tool_input, request_key, purpose_key)
                if denial:
                    return denial
                tok = current_decision.set(decision)
                try:
                    return await fn(tool_input, *a, **_run_args(kw, decision))
                finally:
                    current_decision.reset(tok)
            wrapper: Callable = awrapper
        else:
            @functools.wraps(fn)
            def swrapper(tool_input, *a, **kw):
                decision, denial = _evaluate(tool, tool_input, request_key, purpose_key)
                if denial:
                    return denial
                tok = current_decision.set(decision)
                try:
                    return fn(tool_input, *a, **_run_args(kw, decision))
                finally:
                    current_decision.reset(tok)
            wrapper = swrapper
        wrapper.__requires_subject_gate__ = True  # type: ignore[attr-defined]
        wrapper.__subject_gate_tool__ = tool      # type: ignore[attr-defined]
        _GATED[tool] = wrapper
        return wrapper
    return wrap


def is_gated(tool_name: str) -> bool:
    fn = _GATED.get(tool_name)
    return bool(fn and getattr(fn, "__requires_subject_gate__", False))


def looks_like_research_tool(tool_name: str) -> bool:
    return bool(RESEARCH_TOOL_NAME.search(tool_name or ""))


def dispatch_check(tool_name: str) -> str | None:
    """Registry hook. Returns a denial JSON for a research-looking tool that is not gated, else None."""
    if looks_like_research_tool(tool_name) and not is_gated(tool_name):
        return _deny(tool_name, ["no_subject_gate"], "This research tool has no subject policy gate, so it is blocked.")
    return None


def unguarded_research_tools(names: Iterable[str], gated: Iterable[str] | None = None) -> list[str]:
    ok = set(gated) if gated is not None else {n for n in _GATED if is_gated(n)}
    return sorted(n for n in names if looks_like_research_tool(n) and n not in ok)


def assert_research_tools_gated(names: Iterable[str], gated: Iterable[str] | None = None) -> None:
    bad = unguarded_research_tools(names, gated)
    if bad:
        raise AssertionError("research tools without @requires_subject_gate: " + ", ".join(bad))


class GateService:
    """The standard provider: classify through a ``ResearchSession`` (limits, drift state, audit)."""

    def __init__(self, session_factory: Callable[[], Any]) -> None:
        self._factory = session_factory

    def check(self, request: str, *, purpose: str | None = None, tool: str = "") -> Decision:
        session = self._factory()
        out = session.start(request)
        if out.decision.action is Action.ASK and purpose:
            out = session.provide_purpose(purpose)
        return out.decision
