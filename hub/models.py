"""Model role router for IRIS — local Ollama models only.

Roles (see docs/plans/2026-11-17-iris-autonomy-design.md):
    fast    triage, chit-chat, extraction, labels — lowest latency
    agent   planning + tool use for real tasks — best tool-call reliability
    code    writing scripts the agent will run (defaults to agent)
    vision  looking at screenshots/images (optional)

Role → model lists come from ``hub/models.json`` (written by
``scripts/bench_models.py --write``), overridable per role with env
``IRIS_MODEL_<ROLE>`` (comma-separated). The first model in a role's list is
primary; the rest are fallbacks tried in order if a call fails outright.

Calls go to Ollama's *native* ``/api/chat`` rather than the OpenAI-compatible
endpoint: the native API is the only one that reliably honors ``think`` (needed
to keep reasoning models from burning the token budget on hidden thinking for
trivial turns) and ``keep_alive`` (needed so the agent model stays resident in
VRAM — the "cold-start latency spike" in docs/known-issues.md).
"""
from __future__ import annotations

import asyncio
import contextvars
import inspect
import json
import logging
import os
import re
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, AsyncIterator

import httpx

from hub import gpu_lease as _gpu_lease
from hub import ollama_health as _health
from hub import trace as _turn_trace
from hub import paths as _paths

_CONFIG_PATH = _paths.models_json()  # dev: hub/models.json; production: %LOCALAPPDATA%/IRIS/models.json

_DEFAULT_ROLES: dict[str, list[str]] = {
    "fast": ["qwen2.5:7b"],
    "agent": ["qwen2.5:7b"],
    "code": [],      # empty → falls back to agent
    "vision": [],    # empty → vision unavailable
}

# Per-role generation defaults. num_ctx is set explicitly because Ollama's
# default (2-4K) silently truncates agent prompts with tool schemas.
#
# num_predict caps generation: without it a degenerate repetition loop streams
# tokens until the context rolls over (BUG-19: 24k tokens / 2m50s in Ollama's
# server.log) and no inactivity timeout can see it, because chunks keep arriving.
_ROLE_OPTIONS: dict[str, dict[str, Any]] = {
    "fast": {"num_ctx": 8192, "temperature": 0.2, "num_predict": 1024},
    "agent": {"num_ctx": 16384, "temperature": 0.1, "num_predict": 4096},
    "code": {"num_ctx": 16384, "temperature": 0.1, "num_predict": 4096},
    "vision": {"num_ctx": 8192, "temperature": 0.1, "num_predict": 1024},
}


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, default))
    except ValueError:
        return default


# Stall detection (BUG-19). A whole-call timeout is the wrong tool: a hung request
# should be noticed in seconds, a long healthy generation should never be cut.
FIRST_TOKEN_RESIDENT_S = _env_float("IRIS_FIRST_TOKEN_S", 25.0)    # model already loaded
FIRST_TOKEN_LOADING_S = _env_float("IRIS_FIRST_TOKEN_LOAD_S", 90.0)  # a load is needed
INACTIVITY_S = _env_float("IRIS_INACTIVITY_S", 30.0)                 # gap between chunks

KEEP_ALIVE = os.environ.get("IRIS_KEEP_ALIVE", "30m")

# Per-role residency defaults. The vision model (gemma4:12b) is big and rarely
# needed: let it leave VRAM quickly so the next agent turn doesn't have to
# reload gpt-oss. Override with IRIS_KEEP_ALIVE_<ROLE> (e.g. IRIS_KEEP_ALIVE_VISION=0).
_ROLE_KEEP_ALIVE_DEFAULT: dict[str, str] = {"vision": "2m"}


def keep_alive_for(role: str) -> str:
    """Ollama ``keep_alive`` for ``role``: IRIS_KEEP_ALIVE_<ROLE>, else the role
    default (vision 2m), else the global IRIS_KEEP_ALIVE (30m)."""
    env = os.environ.get(f"IRIS_KEEP_ALIVE_{role.upper()}")
    if env and env.strip():
        return env.strip()
    return _ROLE_KEEP_ALIVE_DEFAULT.get(role, os.environ.get("IRIS_KEEP_ALIVE", KEEP_ALIVE))


# Size caps on what is sent to the model (BUG-5: a multi-MB message wedged Ollama).
MAX_MESSAGE_CHARS = 64 * 1024      # any single non-tool message
MAX_TOOL_CHARS = 20 * 1024         # any single tool result
_CHARS_PER_TOKEN = 3.6             # realistic for mixed prose/JSON (LR-1)
_OLD_MESSAGE_KEEP = 600            # chars kept of an old message once over budget


def _clip(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return text[:limit] + f"\n...[truncated {len(text) - limit} chars]"


def guard_tools(tools: list[dict] | None, num_ctx: int, *, warn: bool = True) -> list[dict] | None:
    """Tool definitions that would use over half the context window are trimmed (and a warning logged) so they can
    never starve the conversation. The router keeps normal offers far below this."""
    if not tools:
        return tools
    window = int(num_ctx * _CHARS_PER_TOKEN)
    if len(json.dumps(tools)) <= window // 2:
        return tools
    if warn:
        logging.getLogger("iris.models").warning(
            "tool definitions use %d of %d chars of the context window: trimming their descriptions",
            len(json.dumps(tools)), window)
    return trim_tool_descriptions(tools, window // 2)


def trim_tool_descriptions(tools: list[dict], max_chars: int) -> list[dict]:
    """Copies of ``tools`` with descriptions shortened (progressively) until the JSON fits ``max_chars``, or only the
    names and bare parameters remain. Never mutates the input."""
    def cut(d: dict, cap: int) -> dict:
        fn = dict(d.get("function") or {})
        desc = str(fn.get("description") or "")
        if len(desc) > cap:
            fn["description"] = desc[: max(0, cap - 1)].rstrip() + "…" if cap else ""
        params = fn.get("parameters")
        if isinstance(params, dict) and isinstance(params.get("properties"), dict):
            fn["parameters"] = {**params, "properties": {
                k: ({kk: vv for kk, vv in v.items() if kk != "description"} if cap < 60 and isinstance(v, dict) else v)
                for k, v in params["properties"].items()}}
        return {**d, "function": fn}
    out = tools
    for cap in (160, 80, 40, 0):
        out = [cut(d, cap) for d in tools]
        if len(json.dumps(out)) <= max_chars:
            break
    return out


def limit_messages(messages: list[dict], num_ctx: int, tools: list[dict] | None = None) -> list[dict]:
    """Bound what one call sends: cap each message, then shrink the oldest
    history/tool output (keeping the system prompt and the latest message)
    until the whole conversation fits the context budget. Never mutates input."""
    tools_len = len(json.dumps(tools)) if tools else 0
    window = int(num_ctx * _CHARS_PER_TOKEN)
    tools_len = len(json.dumps(guard_tools(tools, num_ctx, warn=False))) if tools else 0
    budget = max(4000, window - tools_len)
    out: list[dict] = []
    for m in messages:
        m = dict(m)
        content = m.get("content")
        if isinstance(content, str):
            m["content"] = _clip(content, MAX_TOOL_CHARS if m.get("role") == "tool" else MAX_MESSAGE_CHARS)
        out.append(m)

    def total() -> int:
        return sum(len(m.get("content") or "") for m in out)

    first = 1 if out and out[0].get("role") == "system" else 0
    last = len(out) - 1
    # LR-1: the current goal (latest user turn) is pinned: it is never clipped or dropped.
    goal = max((k for k, m in enumerate(out) if m.get("role") == "user"), default=-1)
    newest_tool = max((k for k, m in enumerate(out) if m.get("role") == "tool"), default=-1)

    def shrink(only_tools: bool) -> None:
        for k in range(first, last):
            if total() <= budget:
                return
            m = out[k]
            if k == goal or (only_tools and (m.get("role") != "tool" or k == newest_tool)):
                continue
            c = m.get("content")
            if isinstance(c, str) and len(c) > _OLD_MESSAGE_KEEP:
                m["content"] = _clip(c, _OLD_MESSAGE_KEEP)

    # Old tool results shrink first, then any other old message (oldest-first).
    shrink(only_tools=True)
    shrink(only_tools=False)
    # Still over (very long conversation): drop whole oldest plain turns, never the
    # goal and never tool-call/tool-result messages (that would orphan the pairing).
    j = first
    while total() > budget and j < len(out) - 1:
        if j != goal and out[j].get("role") in ("user", "assistant") and not out[j].get("tool_calls"):
            del out[j]
            if goal > j:
                goal -= 1
            if newest_tool > j:
                newest_tool -= 1
        else:
            j += 1
    # Last resort: clip the newest tool result, then the system prompt, then the last message.
    if total() > budget and 0 <= newest_tool < len(out):
        c = out[newest_tool].get("content")
        if isinstance(c, str) and newest_tool != goal:
            room = max(1000, budget - (total() - len(c)))
            out[newest_tool]["content"] = _clip(c, room)
    if total() > budget and first and isinstance(out[0].get("content"), str):
        c = out[0]["content"]
        room = max(3000, budget - (total() - len(c)))
        out[0]["content"] = _clip(c, room)
    if total() > budget and out:
        c = out[-1].get("content")
        if isinstance(c, str):
            room = max(1000, budget - (total() - len(c)))
            out[-1]["content"] = _clip(c, room)
    return out


class ModelChainError(RuntimeError):
    """Every model tried for a role failed. ``failed`` lists the models that were tried
    (in order) so a caller can stop using them for the rest of a task."""

    def __init__(self, message: str, failed: list[str] | None = None):
        super().__init__(message)
        self.failed = list(failed or [])


class ModelStalled(ModelChainError):
    """The turn's total model-wait budget (IRIS_TURN_MODEL_BUDGET) is spent: the model
    server accepted requests but kept not answering. Never retried further."""


class OllamaDegraded(ModelStalled):
    """Ollama stopped answering (canary failed) or the needed model's swap hung and no
    resident model can stand in. Raised immediately - a turn must not hang 75 s on a
    server we already know is wedged. ``str(e)`` is the honest user-facing message."""


class _Budget:
    """Per-turn allowance for time spent *waiting on a model that does not answer*
    (first-token / inactivity stalls), summed across same-model retries and the
    fallback chain (BUG-21). Healthy generation and tool time are never charged."""

    def __init__(self, total: float):
        self.total = total
        self.wasted = 0.0
        self.waiting_since: float | None = None   # a model call is waiting for its first token
        self.notified = 0                         # progress notices sent for the current wait

    def remaining(self) -> float:
        return self.total - self.wasted

    def charge(self, seconds: float) -> None:
        self.wasted += max(0.0, seconds)


_turn_budget: "contextvars.ContextVar[_Budget | None]" = contextvars.ContextVar(
    "iris_turn_budget", default=None)


def _settle_wait(b: "_Budget") -> None:
    """Charge the time a model call has been waiting for output, then stop the clock."""
    if b.waiting_since is not None:
        b.charge(time.monotonic() - b.waiting_since)
        b.waiting_since = None


def turn_budget_s() -> float:
    return _env_float("IRIS_TURN_MODEL_BUDGET", 75.0)


def begin_turn_budget() -> "tuple[_Budget, contextvars.Token | None]":
    """Open a per-turn model-wait budget in the current context (reusing an outer one,
    e.g. brain's turn budget around runner.run_task). Pair with ``end_turn_budget``."""
    cur = _turn_budget.get()
    if cur is not None:
        return cur, None
    b = _Budget(turn_budget_s())
    return b, _turn_budget.set(b)


def end_turn_budget(token: "contextvars.Token | None") -> None:
    if token is not None:
        _turn_budget.reset(token)


_GARBAGE_RUN = re.compile("[?�]{4,}|(.)\\1{15,}")
_CTRL = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f]")
_MAX_ARG_STR = 4000


def _clean_arg(v: Any) -> Any:
    """Strip what a degenerate gpt-oss sample leaves in tool-call arguments (runs of '?' or
    U+FFFD, one character repeated 16+ times, control chars) so replaying the history does
    not re-prime the same corruption (or crash another model's tool-call parser)."""
    if isinstance(v, str):
        v = _CTRL.sub("", _GARBAGE_RUN.sub("", v))
        return v if len(v) <= _MAX_ARG_STR else v[:_MAX_ARG_STR]
    if isinstance(v, dict):
        return {k: _clean_arg(x) for k, x in v.items() if k != "_raw"}
    if isinstance(v, list):
        return [_clean_arg(x) for x in v]
    return v


def sanitize_history(messages: list[dict]) -> list[dict]:
    """Make a conversation safe to replay to ANY model (incl. a different one after a
    mid-task fallback): clean tool-call args, drop hidden ``thinking`` fields, strip
    tool_calls that have no results after them and drop tool results that have no
    tool_calls before them (orphans make Ollama/templates 400/500). Never mutates input."""
    out: list[dict] = []
    for m in messages:
        m = dict(m)
        m.pop("thinking", None)
        if m.get("tool_calls"):
            calls = []
            for tc in m["tool_calls"]:
                fn = tc.get("function", tc)
                args = fn.get("arguments", {})
                if isinstance(args, str):
                    try:
                        args = json.loads(args) if args.strip() else {}
                    except json.JSONDecodeError:
                        args = {}
                calls.append({"function": {"name": fn.get("name", ""),
                                           "arguments": _clean_arg(args) if isinstance(args, dict) else {}}})
            m["tool_calls"] = calls
        out.append(m)
    result: list[dict] = []
    for i, m in enumerate(out):
        if m.get("role") == "tool":
            j = len(result) - 1
            while j >= 0 and result[j].get("role") == "tool":
                j -= 1
            if j < 0 or not result[j].get("tool_calls"):
                continue  # orphan tool result
        elif m.get("tool_calls") and not (i + 1 < len(out) and out[i + 1].get("role") == "tool"):
            m.pop("tool_calls")  # tool call with no result after it
            if not (m.get("content") or "").strip():
                continue
        result.append(m)
    return result


# Models that rejected a ``think`` param ("does not support thinking"). Callers
# ask for thinking generically (e.g. IRIS_AGENT_THINK) without knowing which
# model the role resolves to, so a non-thinking model must degrade to a plain
# call instead of failing the whole turn.
_NO_THINK: set[str] = set()


def _is_no_think_error(text: str) -> bool:
    return "does not support thinking" in text


def _ollama_root() -> str:
    """Native API root derived from OLLAMA_BASE_URL (which points at /v1)."""
    base = os.environ.get("OLLAMA_BASE_URL", "http://localhost:11434/v1").rstrip("/")
    return base[:-3] if base.endswith("/v1") else base


def load_roles() -> dict[str, list[str]]:
    roles = {k: list(v) for k, v in _DEFAULT_ROLES.items()}
    try:
        data = json.loads(_CONFIG_PATH.read_text(encoding="utf-8"))
        for role, models in (data.get("roles") or {}).items():
            if isinstance(models, list) and all(isinstance(m, str) for m in models):
                roles[role] = models
    except FileNotFoundError:
        pass
    except (OSError, json.JSONDecodeError) as e:
        print(f"[models] ignoring unreadable {_CONFIG_PATH.name}: {e}", flush=True)
    for role in list(roles):
        env = os.environ.get(f"IRIS_MODEL_{role.upper()}")
        if env:
            roles[role] = [m.strip() for m in env.split(",") if m.strip()]
    # Legacy single-model env var still works as the agent primary.
    legacy = os.environ.get("OLLAMA_MODEL")
    if legacy and not os.environ.get("IRIS_MODEL_AGENT") and not _CONFIG_PATH.exists():
        roles["agent"] = [legacy] + [m for m in roles["agent"] if m != legacy]
    return roles


# SP-06: tier selection lives in hub/model_tiers.py; re-exported here so callers have one place to look.
from hub.model_tiers import tier_for, write_profile  # noqa: E402,F401


_bg_fallback = False  # R14: supervisor fallback pins *background* agent/code work to the fast chain


def set_background_fallback(on: bool) -> None:
    global _bg_fallback
    _bg_fallback = bool(on)


def background_fallback() -> bool:
    return _bg_fallback


def _is_background_call() -> bool:
    try:
        from hub.autonomy import lane
        return lane.current_ticket.get() is not None
    except Exception:  # noqa: BLE001 - never let the override machinery break model selection
        return False


def models_for(role: str) -> list[str]:
    if role == CPU_ROLE:
        return [CPU_MODEL]
    roles = load_roles()
    if _bg_fallback and role in ("agent", "code") and roles.get("fast") and _is_background_call():
        return list(roles["fast"])  # foreground calls (no lane ticket) keep their normal chain
    chain = roles.get(role) or []
    if not chain and role in ("code", "fast"):
        chain = roles.get("agent") or []
    return chain


# ---- R3-03b: GPU courtesy ("light" mode): no GPU-role call while the owner's GPU is busy
CPU_ROLE = "cpu"
CPU_MODEL = "qwen3:4b-instruct"
LIGHT_PREFIX = "I'm in light mode while your GPU is busy. Long tasks will be weaker."
_light = False
_prefix_pending = False


class CourtesyRefused(ModelChainError):
    """A call that needs the GPU was refused because courtesy (light) mode is active."""


def set_courtesy_light(on: bool) -> None:
    global _light, _prefix_pending
    _light = bool(on)
    _prefix_pending = _light


def courtesy_light() -> bool:
    return _light


def courtesy_prefix() -> str:
    """The honest light-mode notice: returned once per light episode, "" otherwise."""
    global _prefix_pending
    if _light and _prefix_pending:
        _prefix_pending = False
        return LIGHT_PREFIX
    return ""


def _courtesy_route(role: str, options: dict | None, background: bool) -> tuple[str, dict | None]:
    """In light mode: background lane and vision are refused; everything else runs on the
    CPU-pinned model (``num_gpu: 0``). Identity when not in light mode."""
    if not _light:
        return role, options
    if background:
        raise CourtesyRefused("background work is paused while your GPU is busy")
    if role == "vision":
        raise CourtesyRefused("image understanding is unavailable while your GPU is busy")
    return CPU_ROLE, {**(options or {}), "num_gpu": 0}


def get(role: str) -> str | None:
    chain = models_for(role)
    return chain[0] if chain else None


def has(role: str) -> bool:
    return get(role) is not None


@dataclass
class ChatResult:
    """Accumulated result of a (possibly streamed) chat call."""
    model: str
    content: str = ""
    thinking: str = ""
    tool_calls: list[dict] = field(default_factory=list)  # [{"name":..., "arguments": {...}}]
    done_reason: str | None = None
    served_by: str = ""        # model that actually answered (== model; set for routing logs)
    routed: bool = False       # True when residency routing substituted the resident model
    usage: dict | None = None  # {"prompt_tokens": n, "completion_tokens": n} when the backend reports it


def _num_ctx_override(model: str) -> int:
    """Optional ``"num_ctx": {"<model>": N}`` in models.json: ONE context size for that model
    across every caller (hub calls, warm-up, dev-hub.mjs preload, scripts)."""
    try:
        data = json.loads(_CONFIG_PATH.read_text(encoding="utf-8"))
        return int((data.get("num_ctx") or {}).get(model) or 0)
    except (OSError, ValueError, TypeError, AttributeError):
        return 0


_ctx_warned: set[tuple[str, int, int]] = set()


def effective_num_ctx(model: str, wanted: int) -> int:
    """Context to request given what /api/ps last showed. A smaller request than the loaded
    context reuses the loaded one (a different num_ctx makes Ollama RELOAD the same model: the
    load/evict churn behind the wedges). A larger request is honoured (4096 would truncate
    agent prompts) but logged once, because it forces a reload."""
    have = (_ps_cache[1].get(model, 0) if _ps_cache else 0)
    if have > wanted:
        return have
    if 0 < have < wanted and (model, have, wanted) not in _ctx_warned:
        _ctx_warned.add((model, have, wanted))
        print(f"[models] {model} is resident at context {have} but {wanted} was requested: "
              f"Ollama will reload it (preload/other clients should use num_ctx={wanted})", flush=True)
    return wanted


def num_ctx_for(model: str, role: str | None = None) -> int:
    """Context size to request for ``model``: the max over every role it serves.

    Ollama reloads a model whenever num_ctx changes, so when one model backs
    several roles (e.g. qwen2.5:7b as both fast and agent) each role asking for
    its own size would thrash VRAM — measured at ~2-4 s per role switch.
    """
    override = _num_ctx_override(model)
    if override:
        return override
    sizes = [_ROLE_OPTIONS.get(role or "", {}).get("num_ctx", 0)]
    for r, chain in load_roles().items():
        if model in (chain or models_for(r)):
            sizes.append(_ROLE_OPTIONS.get(r, {}).get("num_ctx", 0))
    return max(sizes) or 8192


def _think_param(model: str, think: bool | str | None) -> bool | str | None:
    """Map a generic think request onto what the model family accepts.

    gpt-oss only takes effort levels ("low"/"medium"/"high"), not booleans.
    """
    if think is None:
        return None
    if model.startswith("gpt-oss"):
        if think is False:
            return "low"
        return think if isinstance(think, str) else "medium"
    return bool(think) if not isinstance(think, str) else True


def _trace_enabled() -> bool:
    return os.environ.get("IRIS_MODEL_TRACE", "").strip().lower() in ("1", "true", "yes", "on")


def _caller() -> str:
    """First stack frame outside this module (for IRIS_MODEL_TRACE logs)."""
    f = sys._getframe(1)
    while f is not None and f.f_globals.get("__name__") == __name__:
        f = f.f_back
    return f"{f.f_globals.get('__name__')}.{f.f_code.co_name}" if f else "?"


def _trace(kind: str, role: str, model: str, opts: dict, think: Any, routed: bool) -> None:
    if _trace_enabled():
        print(f"[models] trace {kind} role={role} model={model} num_ctx={opts.get('num_ctx')} "
              f"think={think!r} routed={routed} caller={_caller()}", flush=True)


def _dump_messages(role: str, model: str, body: dict) -> None:
    """Debug aid: with IRIS_MODEL_DUMP=<file>, append every model request (role, model, options, the exact
    messages and tool names, not the tool schemas) as one JSON line. Off by default; never fatal."""
    path = os.environ.get("IRIS_MODEL_DUMP", "").strip()
    if not path:
        return
    try:
        rec = {"t": time.time(), "role": role, "model": model, "options": body.get("options"),
               "think": body.get("think"), "tools": [t.get("function", {}).get("name") for t in body.get("tools") or []],
               "messages": body["messages"]}
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, ensure_ascii=False, default=str) + chr(10))
    except Exception as e:  # noqa: BLE001 - a debug dump must never cost a model call
        print(f"[models] IRIS_MODEL_DUMP failed: {e}", flush=True)


def _payload(model: str, role: str, messages: list[dict], tools: list[dict] | None,
             stream: bool, think: bool | str | None, fmt: Any, options: dict | None) -> dict:
    opts = dict(_ROLE_OPTIONS.get(role, {}))
    opts["num_ctx"] = num_ctx_for(model, role)
    if options:
        opts.update(options)
    if not (options and "num_ctx" in options):
        opts["num_ctx"] = effective_num_ctx(model, opts["num_ctx"])
    _trace("call", role, model, opts, think, bool(options and "num_ctx" in options))
    tools = guard_tools(tools, opts["num_ctx"])
    body: dict[str, Any] = {
        "model": model,
        "messages": _to_native_messages(sanitize_history(limit_messages(messages, opts["num_ctx"], tools))),
        "stream": stream,
        "keep_alive": keep_alive_for(role),
        "options": opts,
    }
    if tools:
        body["tools"] = tools
    t = _think_param(model, think) if model not in _NO_THINK else None
    if t is not None:
        body["think"] = t
    if fmt is not None:
        body["format"] = fmt
    _dump_messages(role, model, body)
    return body


def _to_native_messages(messages: list[dict]) -> list[dict]:
    """Convert OpenAI-style messages (string tool-call arguments) to Ollama native.

    Native /api/chat wants tool_call arguments as objects and tool results with
    ``tool_name`` rather than ``tool_call_id``. Accepts either shape.
    """
    out = []
    for m in messages:
        m = dict(m)
        if m.get("tool_calls"):
            calls = []
            for tc in m["tool_calls"]:
                fn = tc.get("function", tc)
                args = fn.get("arguments", {})
                if isinstance(args, str):
                    try:
                        args = json.loads(args) if args.strip() else {}
                    except json.JSONDecodeError:
                        args = {}
                calls.append({"function": {"name": fn.get("name", ""), "arguments": args}})
            m["tool_calls"] = calls
        if m.get("content") is None:
            m["content"] = ""
        if m.get("role") == "tool" and "tool_name" not in m and "name" in m:
            m["tool_name"] = m.pop("name")
        m.pop("tool_call_id", None)
        m.pop("derived", None)   # BR-06 provenance flag: for our own trust checks, not for the model API
        out.append(m)
    return out


def _raise_for_status(r: httpx.Response) -> None:
    """raise_for_status that keeps Ollama's error body (the 500 reason is in it)."""
    if r.status_code >= 400:
        body = r.text[:300].strip()
        raise httpx.HTTPStatusError(f"{r.status_code}: {body}", request=r.request, response=r)


# One pooled keep-alive AsyncClient per (event loop, Ollama root). BUG-20: building a
# fresh httpx.AsyncClient per call cost ~440 ms on Windows (SSL-context build plus a
# new localhost TCP connect), twice per model call (the /api/ps probe and the chat).
_pools: dict[tuple[int, str], httpx.AsyncClient] = {}


def _shared_client() -> httpx.AsyncClient:
    loop = asyncio.get_running_loop()
    root = _ollama_root()
    key = (id(loop), root)
    c = _pools.get(key)
    if c is None or c.is_closed:
        # drop pools that belong to loops that are gone (tests, reloads)
        for k in [k for k, v in _pools.items() if k[0] != id(loop) and v.is_closed]:
            _pools.pop(k, None)
        c = httpx.AsyncClient(
            base_url=root, timeout=httpx.Timeout(30.0, connect=10.0),
            limits=httpx.Limits(max_keepalive_connections=8, keepalive_expiry=60.0))
        _pools[key] = c
    return c


class _Lease:
    """``async with _client(t) as c`` over the shared pool, with ``t`` applied per
    request. Leaving the block does NOT close the pool; leaving a ``stream`` block
    early closes just that connection (which is what aborts a stalled generation)."""

    def __init__(self, timeout: "float | httpx.Timeout"):
        self._timeout = timeout
        self._c: httpx.AsyncClient | None = None

    async def __aenter__(self) -> "_Lease":
        self._c = _shared_client()
        return self

    async def __aexit__(self, *exc: Any) -> None:
        self._c = None

    async def get(self, url: str, **kw: Any) -> httpx.Response:
        return await self._c.get(url, timeout=self._timeout, **kw)  # type: ignore[union-attr]

    async def post(self, url: str, **kw: Any) -> httpx.Response:
        return await self._c.post(url, timeout=self._timeout, **kw)  # type: ignore[union-attr]

    def stream(self, method: str, url: str, **kw: Any):
        return self._c.stream(method, url, timeout=self._timeout, **kw)  # type: ignore[union-attr]


def _client(timeout: "float | httpx.Timeout") -> _Lease:
    return _Lease(timeout)


# --------------------------------------------------------------------------- residency routing
#
# Only one big model fits in 16 GB next to desktop use, and every call to a model
# that is NOT resident evicts the one that is (10-20 s per swap, each way).
# Low-stakes roles (triage, chit-chat, labels, fact extraction, proactive decide,
# session summary) therefore prefer whichever configured text model is already
# loaded. ``agent`` keeps its own chain and ``vision`` is never substituted.

_LOW_STAKES_ROLES = frozenset({"fast"})
_PS_TTL = 5.0
_ps_cache: tuple[float, dict[str, int]] | None = None
_ps_sizes: dict[str, int] = {}          # {model: size_vram bytes} from the last /api/ps
_last_served: dict[str, dict[str, Any]] = {}


def residency_routing_enabled() -> bool:
    return os.environ.get("IRIS_RESIDENCY_ROUTING", "1").strip().lower() not in (
        "0", "false", "no", "off")


async def resident_models(*, force: bool = False) -> dict[str, int]:
    """{model name: loaded context_length} from /api/ps, cached ~2 s. Never raises
    (an unreachable Ollama just means 'nothing known to be resident')."""
    global _ps_cache
    now = time.monotonic()
    if not force and _ps_cache and now - _ps_cache[0] < _PS_TTL:
        return _ps_cache[1]
    resident: dict[str, int] = {}
    sizes: dict[str, int] = {}
    try:
        async with _client(2.0) as c:
            r = await c.get("/api/ps")
            r.raise_for_status()
            for m in (r.json().get("models") or []):
                name = m.get("name") or m.get("model")
                if name:
                    resident[name] = int(m.get("context_length") or 0)
                    sizes[name] = int(m.get("size_vram") or m.get("size") or 0)
        _ps_sizes.clear()
        _ps_sizes.update(sizes)
    except (httpx.HTTPError, ValueError, TypeError) as e:
        print(f"[models] /api/ps unavailable: {e}", flush=True)
    _ps_cache = (now, resident)
    return resident


def _mark_resident(model: str) -> None:
    """A call just completed on ``model``, so it is loaded: keep the cached /api/ps
    view current (event-based invalidation) instead of re-probing every call."""
    global _ps_cache
    if _ps_cache is not None:
        known = dict(_ps_cache[1])
        known.setdefault(model, 0)
        _ps_cache = (time.monotonic(), known)


def last_served() -> dict[str, dict[str, Any]]:
    """{role: {"model", "routed", "at"}} - which model actually served each role last."""
    return {k: dict(v) for k, v in _last_served.items()}


def _note_served(role: str, model: str, routed: bool) -> None:
    prev = _last_served.get(role)
    _last_served[role] = {"model": model, "routed": routed, "at": time.time()}
    _mark_resident(model)
    _health.clear_model(model)
    _health.mark_ok(f"{model} answered")
    if routed and (not prev or prev.get("model") != model or not prev.get("routed")):
        print(f"[models] served_by role={role} model={model} (residency-routed: "
              f"{get(role)} not resident)", flush=True)


# Startup warm loads fast then agent (the agent model must be the one left resident).
# A low-stakes call that lands mid-warm (e.g. the proactive engine's first decision
# ~10 s after boot) would otherwise see the 4B resident, call it, and make Ollama
# evict the half-loaded agent model (BUG-13). Those calls wait for warm to finish.
_warm_gate: asyncio.Event | None = None
_WARM_WAIT_S = 120.0


async def _wait_for_warm() -> None:
    gate = _warm_gate
    if gate is None or gate.is_set() or os.environ.get("IRIS_WARM_GATE", "1") == "0":
        return
    try:
        await asyncio.wait_for(gate.wait(), _WARM_WAIT_S)
    except asyncio.TimeoutError:
        print("[models] warm still running; proceeding with low-stakes call", flush=True)


async def _plan(role: str, options: dict | None,
                skip: tuple[str, ...] = ()) -> list[tuple[str, dict | None, bool]]:
    """Ordered (model, options, routed) attempts for ``role`` (minus ``skip``), after the
    Ollama health filter: fail fast when Ollama is known-degraded, and when the needed
    model's swap is known-stalled, degrade to a resident model (never for vision)."""
    plan = await _plan_residency(role, options, skip)
    if not _health.enabled() or not plan:
        return plan
    msg = await _health.gate()
    if msg:
        raise OllamaDegraded(msg)
    if not any(_health.model_stalled(m) for m, _o, _r in plan):
        return plan
    resident = await resident_models()
    keep = [(m, o, r) for m, o, r in plan if m in resident or not _health.model_stalled(m)]
    if keep:
        return keep
    if role != "vision":
        pool = dict.fromkeys(models_for("agent") + models_for("fast") + [m for m, _o, _r in plan])
        pick = next((m for m in pool if m in resident and not _health.model_stalled(m)), None)
        if pick:
            opts = dict(options or {})
            if resident[pick]:
                opts["num_ctx"] = resident[pick]
            print(f"[models] role={role}: {plan[0][0]} is stalled, degrading to resident {pick}",
                  flush=True)
            return [(pick, opts, True)]
    raise OllamaDegraded(_health.degraded_message(plan[0][0]))


async def _plan_residency(role: str, options: dict | None,
                          skip: tuple[str, ...] = ()) -> list[tuple[str, dict | None, bool]]:
    chain = [m for m in models_for(role) if m not in skip]
    normal = [(m, options, False) for m in chain]
    if not chain or role not in _LOW_STAKES_ROLES or not residency_routing_enabled():
        return normal
    await _wait_for_warm()
    resident = await resident_models()
    if not resident or chain[0] in resident:
        return normal
    pick = next((m for m in dict.fromkeys(models_for("agent") + chain) if m in resident), None)
    if pick is None:
        return normal
    opts = dict(options or {})
    if resident[pick]:
        # A different num_ctx forces an Ollama reload; reuse what is loaded.
        opts["num_ctx"] = resident[pick]
    return [(pick, opts, True)] + [(m, options, False) for m in chain if m != pick]


# Ollama runs with NUM_PARALLEL=1, so a second request for the loaded model queues
# behind the first. Background work (fact extraction, labels, summaries, procedure
# distilling, proactive decisions) is routed onto whichever model is resident -
# usually the agent model - and must never queue in front of a live agent turn.
_agent_inflight = 0
_agent_idle: asyncio.Event | None = None
_BACKGROUND_WAIT_S = 90.0


def _idle_event() -> asyncio.Event:
    global _agent_idle
    if _agent_idle is None:
        _agent_idle = asyncio.Event()
        _agent_idle.set()
    return _agent_idle


def _agent_enter() -> None:
    global _agent_inflight
    _agent_inflight += 1
    _idle_event().clear()


def _agent_exit() -> None:
    global _agent_inflight
    _agent_inflight = max(0, _agent_inflight - 1)
    if _agent_inflight == 0:
        _idle_event().set()


async def _wait_agent_idle() -> None:
    ev = _idle_event()
    if ev.is_set():
        return
    try:
        await asyncio.wait_for(ev.wait(), _BACKGROUND_WAIT_S)
    except asyncio.TimeoutError:
        print("[models] agent still busy; running background call anyway", flush=True)
    else:
        await asyncio.sleep(0.2)  # let the foreground turn's next call (tool result) in first
        if not ev.is_set():
            await _wait_agent_idle()


# --------------------------------------------------------------------------- swap serialization
#
# The Ollama wedge (docs/OLLAMA-RELIABILITY.md): two things in flight at once while a model
# is being swapped - or a vision load evicting the resident 13 GB agent model - leaves a
# request for the new model hanging with no bytes. So: every request for a model that is
# NOT resident takes ONE lock until its first byte arrives (the load is done) or it fails;
# a vision swap that would evict the agent model first unloads it explicitly (keep_alive 0),
# runs under the lock for the whole call, then restores the agent model.

LOAD_LOCK_WAIT_S = _env_float("IRIS_LOAD_LOCK_WAIT_S", 150.0)
VRAM_MARGIN_GB = _env_float("IRIS_VRAM_MARGIN_GB", 1.0)
VISION_BUSY_WAIT_S = _env_float("IRIS_VISION_BUSY_WAIT_S", 30.0)
UNLOAD_TIMEOUT_S = _env_float("IRIS_UNLOAD_TIMEOUT_S", 20.0)
RELOAD_TIMEOUT_S = _env_float("IRIS_RELOAD_TIMEOUT_S", 120.0)
_GB = 1024 ** 3
_load_locks: dict[int, asyncio.Lock] = {}
_bg_tasks: set[asyncio.Task] = set()
_vram_cache: tuple[float, int] | None = None
_size_cache: dict[str, tuple[float, int]] = {}


def _load_lock() -> asyncio.Lock:
    loop = asyncio.get_running_loop()
    lk = _load_locks.get(id(loop))
    if lk is None:
        lk = _load_locks[id(loop)] = asyncio.Lock()
    return lk


def _spawn_bg(coro) -> asyncio.Task:
    t = asyncio.get_running_loop().create_task(coro)
    _bg_tasks.add(t)
    t.add_done_callback(_bg_tasks.discard)
    t.add_done_callback(lambda x: x.cancelled() or x.exception())
    return t


async def drain_background() -> None:
    """Wait for restore/reload tasks (tests, shutdown)."""
    while _bg_tasks:
        await asyncio.gather(*list(_bg_tasks), return_exceptions=True)


def _activity(title: str, detail: str | None = None) -> None:
    try:
        from hub import events
        events.emit_activity("thought", title, detail=detail, data={"source": "ollama_swap"})
    except Exception as e:  # noqa: BLE001 - observability only
        print(f"[models] activity not emitted: {e}", flush=True)


async def _vram_total_bytes() -> int:
    """GPU memory: IRIS_VRAM_GB, else nvidia-smi (cached 60 s), else 16 GB."""
    global _vram_cache
    env = os.environ.get("IRIS_VRAM_GB")
    if env:
        try:
            return int(float(env) * _GB)
        except ValueError:
            pass
    now = time.monotonic()
    if _vram_cache and now - _vram_cache[0] < 60:
        return _vram_cache[1]

    def _smi() -> int:
        import subprocess

        from hub.tools.safe_env import build_minimal_env
        out = subprocess.run(["nvidia-smi", "--query-gpu=memory.total", "--format=csv,noheader,nounits"],
                             capture_output=True, text=True, timeout=5, env=build_minimal_env()).stdout  # QW-01
        return int(float(out.strip().splitlines()[0])) * 1024 * 1024

    try:
        total = await asyncio.to_thread(_smi)
    except Exception:  # noqa: BLE001 - no nvidia-smi: assume 16 GB
        total = 16 * _GB
    _vram_cache = (now, total)
    return total


async def _model_size_bytes(model: str) -> int:
    hit = _size_cache.get(model)
    if hit and time.monotonic() - hit[0] < 300:
        return hit[1]
    size = 0
    try:
        async with _client(5.0) as c:
            r = await c.get("/api/tags")
            r.raise_for_status()
            for m in r.json().get("models", []):
                if model in (m.get("name"), m.get("model")):
                    size = int(m.get("size") or 0)
    except (httpx.HTTPError, ValueError, TypeError):
        size = 0
    if size:
        _size_cache[model] = (time.monotonic(), size)
    return size


async def would_evict(model: str, resident_others: list[str]) -> bool:
    """Would loading ``model`` next to what is resident overflow VRAM (so Ollama
    would evict one of them on its own)? Unknown sizes count as 'yes'."""
    total = await _vram_total_bytes()
    need = await _model_size_bytes(model)
    used = sum(_ps_sizes.get(m, 0) for m in resident_others)
    if not total or not need:
        return True
    return used + int(need * 1.1) > total - int(VRAM_MARGIN_GB * _GB)


async def _unload(model: str) -> None:
    """Explicitly evict ``model`` (keep_alive 0) and verify via /api/ps."""
    global _ps_cache
    try:
        async with _client(UNLOAD_TIMEOUT_S) as c:
            r = await asyncio.wait_for(
                c.post("/api/generate", json={"model": model, "prompt": "", "keep_alive": 0}),
                UNLOAD_TIMEOUT_S)
            r.raise_for_status()
    except (httpx.HTTPError, asyncio.TimeoutError) as e:
        _health.mark_degraded(f"unloading {model} did not complete ({type(e).__name__})")
        raise OllamaDegraded(_health.degraded_message()) from e
    for _ in range(20):
        _ps_cache = None
        if model not in await resident_models(force=True):
            return
        await asyncio.sleep(0.25)
    print(f"[models] {model} still listed in /api/ps after unload", flush=True)


async def _load_model(model: str, role: str) -> None:
    """Warm-load ``model`` (empty prompt). Caller holds the load lock."""
    global _ps_cache
    try:
        async with _client(RELOAD_TIMEOUT_S) as c:
            r = await asyncio.wait_for(c.post("/api/generate", json={
                "model": model, "prompt": "", "keep_alive": keep_alive_for(role),
                "options": {"num_ctx": num_ctx_for(model, role)}}), RELOAD_TIMEOUT_S)
            r.raise_for_status()
        _ps_cache = None
        _mark_resident(model)
        _health.clear_model(model)
    except (httpx.HTTPError, asyncio.TimeoutError) as e:
        print(f"[models] reload of {model} failed: {type(e).__name__}: {e}", flush=True)
        _health.note_incident(model, stalled=True, loading=True)


def _role_of(model: str) -> str:
    for r in ("agent", "fast", "code"):
        if model in models_for(r):
            return r
    return "agent"


async def _prepare_vision_swap(model: str, resident: dict[str, int]) -> list[str]:
    """Called under the load lock for a vision model that is not resident. If loading it
    would evict the resident (agent) model: wait until no agent call is in flight, tell the
    user, and unload that model ourselves. Returns the models to restore afterwards."""
    others = [m for m in resident if m != model]
    if not others or not await would_evict(model, others):
        return []
    why = _gpu_lease.yield_reason()
    if why:                               # ENV-04b: never evict the resident model while the GPU is leased
        raise ModelChainError(f"can't look at the screen right now: {why}. Try again when it is released.", [model])
    ev = _idle_event()
    if not ev.is_set():
        try:
            await asyncio.wait_for(ev.wait(), VISION_BUSY_WAIT_S)
        except asyncio.TimeoutError:
            raise ModelChainError(
                "can't look at the screen right now: the agent model is busy and the vision "
                "model would evict it. Try again when the current task finishes.", [model]) from None
    _activity("Switching to the vision model, about 20 s",
              f"unloading {', '.join(others)} to make room for {model}; it is reloaded afterwards")
    for m in others:
        await _unload(m)
    return others


async def _restore_after_vision(vision_model: str, unloaded: list[str]) -> None:
    """Unload the vision model and bring back what we evicted (serialized, best effort)."""
    if _health.is_degraded():
        return
    try:
        await asyncio.wait_for(_load_lock().acquire(), LOAD_LOCK_WAIT_S)
    except asyncio.TimeoutError:
        return
    try:
        resident = await resident_models(force=True)
        todo = [m for m in unloaded if m not in resident]
        if not todo:
            return
        _activity("Vision done, reloading the agent model", ", ".join(todo))
        if vision_model in resident:
            await _unload(vision_model)
        for m in todo:
            await _load_model(m, _role_of(m))
    except Exception as e:  # noqa: BLE001 - best effort; the next agent call loads it anyway
        print(f"[models] restore after vision failed: {e}", flush=True)
    finally:
        _load_lock().release()


class _Swap:
    """Holds the global load lock for one request for a non-resident model."""

    def __init__(self, model: str, role: str):
        self.model, self.role = model, role
        self.held = False
        self.unloaded: list[str] = []
        self.t0: float | None = None       # load started (lock acquired, model not resident)

    async def acquire(self) -> bool:
        """Take the lock; False (lock released) when the model turned out to be resident
        already (another request finished loading it while we waited)."""
        lock = _load_lock()
        contended = lock.locked()
        try:
            await asyncio.wait_for(lock.acquire(), LOAD_LOCK_WAIT_S)
        except asyncio.TimeoutError:
            raise _Stalled(f"another model load held the swap lock for {LOAD_LOCK_WAIT_S:.0f}s") from None
        self.held = True
        try:
            resident = await resident_models(force=contended)
            if self.model in resident:
                self.release()
                return False
            if self.role == "vision":
                self.unloaded = await _prepare_vision_swap(self.model, resident)
            self.t0 = time.monotonic()
        except BaseException:
            self.release()
            raise
        return True

    def first_byte(self) -> None:
        """The load finished (output started). Vision keeps the lock for its whole call."""
        if self.t0 is not None:            # R3-04: the load's wall time, for the "why was that slow?" answer
            _turn_trace.record_span("model_swap", time.monotonic() - self.t0, model=self.model, role=self.role)
            self.t0 = None
        if self.role != "vision":
            self.release()

    def release(self) -> None:
        if self.held:
            self.held = False
            _load_lock().release()

    def finish(self) -> None:
        self.release()
        if self.unloaded:
            _spawn_bg(_restore_after_vision(self.model, self.unloaded))
            self.unloaded = []


def _attempts() -> int:
    try:
        return max(1, int(os.environ.get("IRIS_MODEL_ATTEMPTS", "2")))
    except ValueError:
        return 2


def _backoff(attempt: int) -> float:
    return float(os.environ.get("IRIS_MODEL_BACKOFF_S", "0.5")) * (attempt + 1)


class _Stalled(RuntimeError):
    """No first token / no chunk within the stall window; the request was cancelled."""


class _OllamaError(RuntimeError):
    """Ollama reported an error inside the stream (acts like a 5xx)."""


def _is_transient(e: Exception) -> bool:
    """5xx from Ollama (e.g. gpt-oss emitting a malformed tool call), a stall, or a
    dropped connection: worth one more try on the same model before falling back."""
    if isinstance(e, (_Stalled, _OllamaError)):
        return True
    if isinstance(e, httpx.HTTPStatusError):
        return e.response.status_code >= 500
    return isinstance(e, (httpx.ReadError, httpx.RemoteProtocolError, httpx.ConnectError))


def _retry_options(role: str, options: dict | None, attempt: int) -> dict | None:
    """Retries nudge temperature up so a deterministic bad sample (malformed tool
    JSON) is not simply reproduced."""
    if attempt == 0:
        return options
    opts = dict(options or {})
    base = opts.get("temperature", _ROLE_OPTIONS.get(role, {}).get("temperature", 0.2))
    opts["temperature"] = min(1.0, base + 0.3 * attempt)
    return opts


# --- backend seam + GPU-seconds accounting --------------------------------------
# ``set_backend(obj)`` swaps the transport for tests / the autonomy testbed. The
# backend implements ``async chat(role, messages, *, tools, think, fmt, options,
# timeout, skip, background) -> ChatResult`` and ``stream_chat(role, messages, *,
# tools, think, options, timeout)`` (async generator of the same events as the
# real one); an optional ``async chat_json(role, prompt, *, system, timeout,
# background)`` is used by ``chat_json`` when present. Listeners registered with
# ``on_call_complete(fn)`` get ``(role, model, seconds, ok)`` after every call.
_backend: Any = None
_call_listeners: list = []


def set_backend(backend: Any) -> Any:
    """Install ``backend`` (None restores the real Ollama path); returns the previous one."""
    global _backend
    prev, _backend = _backend, backend
    return prev


def get_backend() -> Any:
    return _backend


def on_call_complete(fn) -> None:
    """Register ``fn(role, model, seconds, ok)``; called after every model call."""
    if fn not in _call_listeners:
        _call_listeners.append(fn)


def remove_call_listener(fn) -> None:
    if fn in _call_listeners:
        _call_listeners.remove(fn)


def _accepts_usage(fn) -> bool:
    try:
        params = inspect.signature(fn).parameters.values()
    except (TypeError, ValueError):
        return False
    return any(p.name == "usage" or p.kind is inspect.Parameter.VAR_KEYWORD for p in params)


def _notify_call(role: str, model: str, seconds: float, ok: bool, usage: dict | None = None) -> None:
    """Report a finished call. Listeners that accept a ``usage`` kwarg get it; legacy 4-arg ones do not."""
    for fn in list(_call_listeners):
        try:
            if _accepts_usage(fn):
                fn(role, model, seconds, ok, usage=usage)
            else:
                fn(role, model, seconds, ok)
        except Exception as e:  # a broken listener must not break a model call
            print(f"[models] call listener failed: {e}", flush=True)


async def chat(role: str, messages: list[dict], *, tools: list[dict] | None = None,
               think: bool | str | None = False, fmt: Any = None,
               options: dict | None = None, timeout: float = 120.0,
               skip: tuple[str, ...] = (), background: bool = False) -> ChatResult:
    """Non-streaming chat on the given role (see ``_chat_impl``); delegates to the
    installed backend if any and reports the call to ``on_call_complete`` listeners."""
    role, options = _courtesy_route(role, options, background)
    t0 = time.monotonic()
    model, ok, usage = "", False, None
    try:
        if _backend is not None:
            call = _backend.chat(role, messages, tools=tools, think=think, fmt=fmt,
                                 options=options, timeout=timeout, skip=skip,
                                 background=background)
        else:
            call = _chat_impl(role, messages, tools=tools, think=think, fmt=fmt,
                              options=options, timeout=timeout, skip=skip,
                              background=background)
        if background:  # R05: a background-role call yields to a foreground turn (preempted via the lane ticket)
            from hub.autonomy import lane as _lane
            res = await _lane.guard_model(call)
        else:
            res = await call
        model, ok, usage = res.model, True, getattr(res, "usage", None)
        return res
    finally:
        _notify_call(role, model, time.monotonic() - t0, ok, usage)


async def _chat_impl(role: str, messages: list[dict], *, tools: list[dict] | None = None,
                     think: bool | str | None = False, fmt: Any = None,
                     options: dict | None = None, timeout: float = 120.0,
                     skip: tuple[str, ...] = (), background: bool = False) -> ChatResult:
    """Non-streaming chat on the given role, with fallback across its models.

    A transient 5xx is retried once on the same model (short backoff) before the
    next model in the chain is tried. Raises RuntimeError if every model fails.
    """
    if background:
        await _wait_agent_idle()
    tracked = role in ("agent", "code")
    if tracked:
        _agent_enter()
    try:
        return await _chat_chain(role, messages, tools, think, fmt, options, timeout, skip)
    finally:
        if tracked:
            _agent_exit()


def _raise_if_budget_spent(last_err: Exception | None, tried: list[str]) -> None:
    b = _turn_budget.get()
    if b is not None and last_err is not None and b.remaining() <= 0.05:
        raise ModelStalled(
            f"model stalled: no usable answer within the {b.total:.0f}s turn budget", tried)


async def _chat_chain(role, messages, tools, think, fmt, options, timeout, skip) -> ChatResult:
    last_err: Exception | None = None
    tried: list[str] = []
    for model, base_opts, routed in await _plan(role, options, tuple(skip)):
        tried.append(model)
        for attempt in range(_attempts()):
            try:
                # httpx's timeout bounds each socket read, not the whole call; the
                # wall-clock wait_for makes one hung model unable to wedge the turn
                # (cancelling closes the connection, which aborts Ollama's generation).
                res = await asyncio.wait_for(
                    _chat_one(model, role, messages, tools, think, fmt,
                              _retry_options(role, base_opts, attempt), timeout),
                    timeout=timeout)
                res.served_by, res.routed = model, routed
                if (res.done_reason == "length" and not res.tool_calls
                        and not (options and "num_predict" in options)
                        and attempt + 1 < _attempts()):
                    # Hit the num_predict cap: a runaway/looping sample. Resample once.
                    print(f"[models] {role}:{model} hit the generation cap; retrying", flush=True)
                    last_err = RuntimeError("generation cap reached")
                    continue
                _note_served(role, model, routed)
                if tried and tried[0] != model:  # R3-04: a model earlier in the chain failed; this one answered
                    _turn_trace.record_span("fallback", 0, source=tried[0], model=model)
                return res
            except _Stalled as e:
                last_err = e
                print(f"[models] {role}:{model} stalled (attempt {attempt + 1}): {e}", flush=True)
                continue  # retry once on the same model, then fall through the chain
            except _OllamaError as e:
                last_err = e
                print(f"[models] {role}:{model} failed (attempt {attempt + 1}): {e}", flush=True)
                if attempt + 1 < _attempts():
                    await asyncio.sleep(_backoff(attempt))
                    continue
                break
            except asyncio.TimeoutError:
                last_err = RuntimeError(f"timed out after {timeout:.0f}s")
                print(f"[models] {role}:{model} timed out after {timeout:.0f}s; trying next",
                      flush=True)
                break
            except (httpx.HTTPError, ValueError) as e:
                last_err = e
                print(f"[models] {role}:{model} failed (attempt {attempt + 1}): {e}", flush=True)
                if _is_transient(e) and attempt + 1 < _attempts():
                    await asyncio.sleep(_backoff(attempt))
                    continue
                break
    _raise_if_budget_spent(last_err, tried)
    raise ModelChainError(f"no model available for role {role!r}: {last_err}", tried)


async def _chat_one(model: str, role: str, messages: list[dict], tools, think, fmt,
                    options, timeout: float) -> ChatResult:
    """One non-streaming-for-the-caller chat. Internally streamed so a stalled request
    is detected by first-token / inactivity timeouts instead of one long wait."""
    for _ in range(2):
        try:
            async for ev in _raw_stream(model, role, messages, tools, think, options,
                                        timeout, fmt):
                if ev["type"] == "done":
                    return ev["result"]
        except _NoThink:
            _NO_THINK.add(model)
            continue
        break
    raise _OllamaError("stream ended without a result")


def _mark_done(ev: dict, role: str, model: str, routed: bool) -> None:
    if ev["type"] == "done":
        ev["result"].served_by, ev["result"].routed = model, routed
        _note_served(role, model, routed)


async def stream_chat(role: str, messages: list[dict], *, tools: list[dict] | None = None,
                      think: bool | str | None = False, options: dict | None = None,
                      timeout: float = 300.0) -> AsyncIterator[dict]:
    """Stream chat events (see ``_stream_impl``); backend-aware and listener-reporting."""
    role, options = _courtesy_route(role, options, False)
    t0 = time.monotonic()
    model, ok, usage = "", False, None
    inner = (_backend.stream_chat(role, messages, tools=tools, think=think,
                                  options=options, timeout=timeout)
             if _backend is not None else
             _stream_impl(role, messages, tools=tools, think=think, options=options,
                          timeout=timeout))
    try:
        async for ev in inner:
            if ev.get("type") == "done":
                model = getattr(ev.get("result"), "model", "") or model
                usage = getattr(ev.get("result"), "usage", None)
                ok = True
            yield ev
    finally:
        _notify_call(role, model, time.monotonic() - t0, ok, usage)


async def _stream_impl(role: str, messages: list[dict], *, tools: list[dict] | None = None,
                       think: bool | str | None = False, options: dict | None = None,
                       timeout: float = 300.0) -> AsyncIterator[dict]:
    """Stream chat events: {"type":"content"|"thinking","text"}, {"type":"tool_call",...},
    and finally {"type":"done","result":ChatResult}.

    A failure before anything was emitted is retried (transient 5xx) and then falls
    through to the next model; a mid-stream failure is raised to the caller.
    """
    last_err: Exception | None = None
    first_model: str | None = None
    for model, base_opts, routed in await _plan(role, options):
        first_model = first_model or model
        for attempt in range(_attempts()):
            opts = _retry_options(role, base_opts, attempt)
            try:
                if model != first_model and attempt == 0:  # R3-04: an earlier model in the chain failed
                    _turn_trace.record_span("fallback", 0, source=first_model, model=model)
                try:
                    async for ev in _stream_one(model, role, messages, tools, think, opts, timeout):
                        _mark_done(ev, role, model, routed)
                        yield ev
                except _NoThink:
                    _NO_THINK.add(model)
                    async for ev in _stream_one(model, role, messages, tools, think, opts, timeout):
                        _mark_done(ev, role, model, routed)
                        yield ev
                return
            except (_Emitted, ModelStalled):
                raise
            except (httpx.HTTPError, ValueError, RuntimeError) as e:
                last_err = e
                print(f"[models] {role}:{model} stream failed (attempt {attempt + 1}): {e}",
                      flush=True)
                if _is_transient(e) and attempt + 1 < _attempts():
                    await asyncio.sleep(_backoff(attempt))
                    continue
                break
    _raise_if_budget_spent(last_err, [])
    raise RuntimeError(f"no model available for role {role!r}: {last_err}")


class _NoThink(Exception):
    """Model rejected the think param before emitting anything."""


class _Emitted(RuntimeError):
    """A stream failed after emitting output — must not fall back silently."""


async def _stream_one(model: str, role: str, messages: list[dict], tools: list[dict] | None,
                      think: bool | str | None, options: dict | None,
                      timeout: float) -> AsyncIterator[dict]:
    """One streaming attempt against one model (see stream_chat for fallback)."""
    emitted = False
    try:
        async for ev in _raw_stream(model, role, messages, tools, think, options, timeout, None):
            if ev["type"] != "done":
                emitted = True
            yield ev
    except (httpx.HTTPError, ValueError, RuntimeError) as e:
        if emitted:
            raise _Emitted(str(e)) from e
        raise


async def _first_token_window(model: str) -> tuple[float, bool]:
    """(window, needs_load): 25 s when the model is already resident, 90 s when a load is needed."""
    try:
        resident = await resident_models()  # TTL-cached; refreshed on load/serve events
    except Exception:  # noqa: BLE001 - never block a call on the probe
        resident = {}
    if model in resident:
        return FIRST_TOKEN_RESIDENT_S, False
    return FIRST_TOKEN_LOADING_S, True


async def _raw_stream(model: str, role: str, messages: list[dict], tools: list[dict] | None,
                      think: bool | str | None, options: dict | None, timeout: float,
                      fmt: Any) -> AsyncIterator[dict]:
    """Stream one request. Raises _Stalled when no first token arrives within the
    first-token window or no chunk for INACTIVITY_S; leaving the ``async with``
    closes the HTTP stream, which makes Ollama abort the generation."""
    result = ChatResult(model=model)
    deadline = time.monotonic() + timeout
    budget = _turn_budget.get()
    if budget is not None and budget.remaining() <= 0.05:
        raise ModelStalled(
            f"model stalled: no usable answer within the {budget.total:.0f}s turn budget",
            [model])
    first_window, needs_load = await _first_token_window(model)
    swap: _Swap | None = None
    if needs_load:
        # ONE model load at a time; waiting for the lock is not a stall and is not charged.
        swap = _Swap(model, role)
        if not await swap.acquire():
            swap = None
            first_window = FIRST_TOKEN_RESIDENT_S
    if budget is not None:
        first_window = max(0.05, min(first_window, budget.remaining()))
    got_any = False
    loading = swap is not None
    stalled = False
    if budget is not None:
        budget.waiting_since, budget.notified = time.monotonic(), 0
    # httpx's read timeout also covers the wait for response headers (Ollama sends
    # them with the first chunk), so it doubles as the first-token guard.
    http_timeout = httpx.Timeout(timeout, connect=10.0, read=max(first_window, INACTIVITY_S))
    try:
        async with _client(http_timeout) as c:
            async with c.stream("POST", "/api/chat", json=_payload(
                    model, role, messages, tools, True, think, fmt, options)) as r:
                if r.status_code >= 400:
                    body = (await r.aread()).decode("utf-8", "replace")[:300]
                    if r.status_code == 400 and _is_no_think_error(body) and model not in _NO_THINK:
                        raise _NoThink(body)
                    raise httpx.HTTPStatusError(f"{r.status_code}: {body}",
                                                request=r.request, response=r)
                lines = r.aiter_lines().__aiter__()
                while True:
                    window = INACTIVITY_S if got_any else first_window
                    if budget is not None and got_any:
                        window = max(0.05, min(window, budget.remaining()))
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise RuntimeError(f"stream exceeded {timeout:.0f}s")
                    if budget is not None:
                        budget.waiting_since = time.monotonic()
                    try:
                        line = await asyncio.wait_for(lines.__anext__(), min(window, remaining))
                    except StopAsyncIteration:
                        if budget is not None:
                            budget.waiting_since = None
                        break
                    except asyncio.TimeoutError:
                        if remaining <= window:
                            raise RuntimeError(f"stream exceeded {timeout:.0f}s") from None
                        stalled = True
                        raise _Stalled(
                            f"no {'chunk' if got_any else 'first token'} for {window:.0f}s") from None
                    got_any = True
                    if swap is not None:
                        swap.first_byte()             # load finished: next swap may start
                    if budget is not None:
                        budget.waiting_since = None   # output arrived: that wait was healthy
                    if not line.strip():
                        continue
                    data = json.loads(line)
                    if data.get("error"):
                        raise _OllamaError(str(data["error"]))
                    msg = data.get("message") or {}
                    if msg.get("thinking"):
                        result.thinking += msg["thinking"]
                        yield {"type": "thinking", "text": msg["thinking"]}
                    if msg.get("content"):
                        result.content += msg["content"]
                        yield {"type": "content", "text": msg["content"]}
                    for tc in msg.get("tool_calls") or []:
                        call = _norm_call(tc)
                        result.tool_calls.append(call)
                        yield {"type": "tool_call", **call}
                    if data.get("done"):
                        result.done_reason = data.get("done_reason")
                        if "eval_count" in data or "prompt_eval_count" in data:
                            result.usage = {"prompt_tokens": int(data.get("prompt_eval_count") or 0),
                                            "completion_tokens": int(data.get("eval_count") or 0)}
        yield {"type": "done", "result": result}
    except httpx.ReadTimeout as e:
        stalled = True
        raise _Stalled(f"no {'chunk' if got_any else 'first token'} within the read timeout") from e
    except asyncio.CancelledError:
        # Cancelled (caller's wall-clock wait_for, user interrupt). Leaving the ``async with``
        # closes the HTTP stream, which aborts Ollama's side; verify state out of band.
        if not got_any:
            _health.note_incident(model, stalled=False, loading=loading)
        raise
    finally:
        if stalled and not got_any:
            _health.note_incident(model, stalled=True, loading=loading)
        if swap is not None:
            swap.finish()
        # Charge whatever wait was in progress however it ended (stall timeout, the
        # caller's wall-clock wait_for cancelling us, an error): triage's own 20 s cap
        # used to cancel from outside and leave the wait uncharged (BUG-21).
        if budget is not None:
            _settle_wait(budget)


def _norm_call(tc: dict) -> dict:
    fn = tc.get("function", tc)
    args = fn.get("arguments", {})
    if isinstance(args, str):
        try:
            args = json.loads(args) if args.strip() else {}
        except json.JSONDecodeError:
            args = {"_raw": args}
    return {"name": fn.get("name", ""), "arguments": args if isinstance(args, dict) else {}}


def _result_from_message(model: str, msg: dict, done_reason: str | None) -> ChatResult:
    return ChatResult(
        model=model,
        content=msg.get("content") or "",
        thinking=msg.get("thinking") or "",
        tool_calls=[_norm_call(tc) for tc in msg.get("tool_calls") or []],
        done_reason=done_reason,
    )


async def chat_json(role: str, prompt: str, *, system: str | None = None,
                    timeout: float = 60.0, background: bool = False) -> Any:
    """Ask a role for a JSON answer; returns the parsed value (raises ValueError if invalid)."""
    if _backend is not None and hasattr(_backend, "chat_json"):
        t0, ok = time.monotonic(), False
        try:
            out = await _backend.chat_json(role, prompt, system=system, timeout=timeout,
                                           background=background)
            ok = True
            return out
        finally:
            _notify_call(role, "", time.monotonic() - t0, ok)
    msgs = ([{"role": "system", "content": system}] if system else []) + [
        {"role": "user", "content": prompt}]
    res = await chat(role, msgs, fmt="json", think=False, timeout=timeout,
                     background=background)
    text = res.content.strip()
    if text.startswith("```"):
        text = text.strip("`")
        text = text[4:] if text.startswith("json") else text
    return json.loads(text)


async def warm(roles: tuple[str, ...] = ("fast", "agent")) -> dict[str, str]:
    """Load role primaries into VRAM so the first real turn isn't a cold start.

    Returns {role: "ok"|error string}. Never raises.
    """
    global _warm_gate, _ps_cache
    status: dict[str, str] = {}
    seen: set[str] = set()
    why = _gpu_lease.yield_reason()       # ENV-04b: a leaseholder owns the GPU; do not load models beside it
    if why:
        return {r: f"skipped: {why}" for r in roles}
    gate = _warm_gate = asyncio.Event()
    try:
        return await _warm(roles, status, seen)
    finally:
        _ps_cache = None  # warm changed what is resident
        gate.set()


async def _warm(roles: tuple[str, ...], status: dict[str, str], seen: set[str]) -> dict[str, str]:
    # Warm the agent model LAST: with limited VRAM the most recently loaded
    # model is the one still resident, and the agent model is the one that is
    # expensive to reload (gpt-oss:20b ~13 GB) when the first real task arrives.
    roles = tuple(r for r in roles if r != "agent") + tuple(r for r in roles if r == "agent")
    for role in roles:
        model = get(role)
        if not model or model in seen:
            status[role] = "ok" if model else "unconfigured"
            continue
        seen.add(model)
        _trace("warm", role, model, {"num_ctx": num_ctx_for(model, role)}, None, False)
        try:
            have = (await resident_models(force=True)).get(model, 0)
        except Exception:  # noqa: BLE001 - the probe is an optimisation only
            have = 0
        if have and have >= num_ctx_for(model, role):
            status[role] = "ok"      # already loaded with enough context: loading again would reload it
            continue
        try:
            async with _load_lock():  # never compete with another load
                async with _client(180.0) as c:
                    r = await c.post("/api/generate", json={
                        "model": model, "prompt": "", "keep_alive": keep_alive_for(role),
                        # Same num_ctx real calls use, or the first call reloads anyway.
                        "options": {"num_ctx": num_ctx_for(model, role)}})
                    r.raise_for_status()
            status[role] = "ok"
        except httpx.HTTPError as e:
            status[role] = f"error: {e}"
    return status


async def health() -> dict:
    """Snapshot for /api/models: roles, installed + loaded models."""
    roles = load_roles()
    info: dict[str, Any] = {"roles": roles, "installed": [], "loaded": [], "ok": False,
                            "residency_routing": residency_routing_enabled(),
                            "served_by": last_served(), "ollama": _health.snapshot()}
    try:
        async with _client(5.0) as c:
            tags = (await c.get("/api/tags")).json()
            ps = (await c.get("/api/ps")).json()
        info["installed"] = [m["name"] for m in tags.get("models", [])]
        info["loaded"] = [{"name": m["name"], "vram": m.get("size_vram"),
                           "expires_at": m.get("expires_at"),
                           "context_length": m.get("context_length"),
                           "wanted_ctx": num_ctx_for(m["name"])} for m in ps.get("models", [])]
        info["ok"] = True
    except (httpx.HTTPError, ValueError, KeyError) as e:
        info["error"] = str(e)
    return info
