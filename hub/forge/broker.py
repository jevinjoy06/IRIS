"""Forge broker (design 6.6, FG-I4 / FG-I5 / FG-I7 / FG-I8): the ONLY way a forged tool touches the world.

One ``Broker`` per forged call. It implements the sandbox ``Bridge`` protocol (``async call(tool, args)``). Every hop of
the forged code (``iris.call(tool, args)``) is decided here, in this order:

 1. shape: the name must be a plain ASCII tool name (a smuggled / unicode / padded name is a VIOLATION);
 2. deny list (UD-F3, UD-F8, FG-I5): forged tools, shell / ``run_python`` / any exec-class tool, process control,
    settings / grants / approvals / schedules / goals / plans / memory writes / forge tools, ``mcp__*``, home
    security, and any call the gate calls self-governance or hub-origin: a VIOLATION whatever the manifest says;
 3. manifest: the tool must be named EXACTLY (no wildcards) in the manifest's ``permissions.tools``; path arguments
    must sit inside ``paths_read`` / ``paths_write`` (literal AND resolved spelling), URLs must be https to a declared
    host, devices must be declared; protected paths are refused outright: all VIOLATIONS;
 4. caps: hops per call, deadline (the child's own time, not the human's), argument size and depth: a structured
    REFUSAL (``reason`` codes only, never policy detail);
 5. classification (``gate.build_call``, ``risk.assess``): a hop whose own risk is outside the forged tool's effective
    risk raises the observed floor (``Lifecycle.observe_hop``) and always asks;
 6. dry run: quarantined tools and "Try it safely" run read-only hops for real and only RECORD write hops;
 7. gate: ``risk.extra_gate`` under STRICT taint (``tainted`` whenever the frame carries any taint or the tier is
    below ``trusted``), rule checks, and ``hop_policy`` (below ``trusted`` every non-read-only hop asks). The card
    names the forged tool, the hop tool and the exact arguments; an approval of an always-confirm hop is recorded
    in ``hub.autonomy.approvals`` and consumed by the journal exactly as for a direct model call;
 8. dispatch through ``registry.async_dispatch`` inside the journal (``parent`` = the forged call's row), in a fresh
    task scope (no "Allow for this task" grant of another tool applies inside a frame, FG-I4), with the principal and
    strict taint visible via ``current_hop()`` / ``risk.CallContext``;
 9. result: redacted, control / bidi characters removed, truncated, counted; marked untrusted ``private``; the
    frame (and later the calling session) taint grows monotonically (FG-I8).

Refusals and declines return ``{"ok": False, "refused": True, "reason": <code>, "error": <generic>}`` to the forged
code and are journaled (``journal.record_skipped``, ``parent`` set). Violations raise ``BridgeViolation`` (the
sandbox kills the child) after journaling; ``hub.forge.bridge`` then suspends the tool and trips the breaker.
"""
from __future__ import annotations

import asyncio
import contextvars
import copy
import json
import logging
import os
import re
import time
import unicodedata
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable
from urllib.parse import urlsplit

from hub.forge import FORGE_PREFIX
from hub.forge import risk as fr
from hub.forge.sandbox_runner import BridgeViolation

log = logging.getLogger("iris.forge")

PRINCIPAL_KINDS_ALLOWED = ("owner", "iris", "agent")
MAX_HOP_BYTES = 16 * 1024            # = sandbox_runner.BRIDGE_RESULT_MAX: the runner rejects anything larger
MAX_TOTAL_BYTES = 64 * 1024          # all hop results of one call together
MAX_HOP_ARGS_BYTES = 32 * 1024
MAX_ARG_DEPTH = 8
MAX_STR = 16000
DEADLINE_SLACK_S = 1.0
HOP_CARD_TIMEOUT_S = 120.0           # F-13: a parked hop card never blocks the single forge slot longer than this
NAME_RE = re.compile(r"^[a-z][a-z0-9_]{1,63}$")


def _log_safe(x: Any, limit: int = 40) -> str:
    """F6-5: anything the forged code influenced is printable ASCII only (no newline / escape / separator can forge a log
    line) and capped before it reaches the hub log."""
    return re.sub(r"[^ -~]", "?", str(x)[:limit])

# ---------------------------------------------------------------- deny list (FG-I5, UD-F3, UD-F8)
DENY_EXACT = frozenset({
    "plan_propose", "schedule", "goal_control", "handoff_to", "checkpoint_rollback", "memory_write", "memory_forget",
    "set_setting", "ask_user", "execute_command", "run_python", "execute_remote", "run_command", "scene_run",
    "approve", "grant", "notify_owner",
})
DENY_PREFIXES = ("forge", "skill__", "scene_", "mcp__", "ext__", "autonomy_", "settings_", "grant_", "approval_")
DENY_TOKENS = frozenset({
    "forge", "skill", "scene", "grant", "grants", "approval", "approvals", "setting", "settings", "shell", "powershell",
    "bash", "cmd", "exec", "execute", "kill", "process", "processes", "sudo", "terminal", "command", "python",
    "script", "eval", "autonomy", "goal", "schedule", "handoff", "rollback", "plan",
})
_TOKEN_SPLIT = re.compile(r"[^a-z0-9]+")

# F-3 (SA-F3): ALLOW-LIST FIRST. A forged hop may only call a tool named here; every other registered tool, and every
# tool added later, is denied by default. ``tests/test_forge_broker.py::test_every_registry_tool_is_allowed_or_denied``
# enumerates the registry so a new tool must be placed here on purpose. Read-only/observe tools (local or cloud-read)
# plus a SMALL set of declared safe writes (each of which always shows a card; see ``_gated``).
FORGE_HOP_READS = frozenset({
    "alarm_list", "apps_installed", "archive_list", "assignments_list", "battery_info", "business_days", "calculate",
    "calendar_agenda", "capture_list", "cards_review", "checkpoint_list", "clipboard_read", "code_search", "convert",
    "countdown", "course_info", "date_math", "defender_status", "disk_usage", "doc_outline",
    "email_search", "email_unread", "file_diff", "file_find", "file_hash", "file_list", "file_read", "file_search",
    "file_tail", "find_duplicates", "fpga_status", "gcal_find_free_time", "gcal_search_events",
    "gcontacts_search", "gdrive_read", "gdrive_search", "git_local", "github", "gmail_read", "gmail_search",
    "gtasks_list", "image_describe", "json_query", "json_validate", "list_feeds", "live_cams_list",
    "machine_health", "mail_drafts_list", "math_cas", "memory_recall", "network_info", "number_format", "ocr_text",
    "pdf_pages", "pdf_text", "qr_read", "random_pick", "recall", "recent_files",
    "regex_test", "research_topic", "startup_list", "stats_describe", "study_report",
    "system_info", "table_query", "tailscale_status", "timezone_convert", "transcribe_file", "trash_list",
    "updates_pending", "watch_list", "web_search", "window_list", "world_clock", "xlsx_read",
    # network reads that are not in the read-only table (they need a declared host, see ``scope_violation``)
    "web_fetch", "dns_lookup", "ping", "traceroute", "cert_check", "package_info", "dep_audit",
})
FORGE_HOP_SAFE_WRITES = frozenset({
    "clipboard_write", "file_write", "docs_write", "xlsx_write", "doc_convert", "chart_make", "window_action",
    "window_focus", "gmail_send", "gmail_create_draft", "gcal_create_event", "gcal_update_event",
})
FORGE_HOP_ALLOWED = FORGE_HOP_READS | FORGE_HOP_SAFE_WRITES
# domains a forged hop may never reach whatever the list says (backstop derived from the policy classes)
DENY_DOMAINS = frozenset({"exec", "forge", "memory", "automation", "notify", "home_security", "home_control"})


def deny_reason(tool: str, args: Any = None) -> str | None:
    """Coarse code if ``tool`` may never be a hop (whatever the manifest says), else None. Fails closed."""
    try:
        if not isinstance(tool, str) or not tool:
            return "reserved"
        from hub.autonomy import domains, gate
        folded = domains.fold_name(tool).lower()
        if tool.startswith(FORGE_PREFIX) or folded.startswith(FORGE_PREFIX):
            return "forge_tool"                                   # UD-F8: no forged-calls-forged in v1
        if tool in DENY_EXACT or folded in DENY_EXACT:
            return "exec" if folded in ("execute_command", "run_python", "execute_remote", "run_command") else "self_governance"
        if folded.startswith(DENY_PREFIXES) or tool.startswith(DENY_PREFIXES):
            return "reserved"
        if any(t in DENY_TOKENS for t in _TOKEN_SPLIT.split(folded) if t):
            return "exec" if any(t in ("shell", "powershell", "bash", "cmd", "exec", "execute", "kill", "process",
                                       "processes", "sudo", "terminal", "command", "python", "script", "eval")
                                 for t in _TOKEN_SPLIT.split(folded)) else "self_governance"
        a = args if isinstance(args, dict) else {}
        if tool not in FORGE_HOP_ALLOWED:
            return "not_allowed"                                  # F-3: allow-list first, a new tool defaults to denied
        from hub.agent import risk as agent_risk
        from hub.tools import registry  # noqa: F401 - registering every family's policy before it is read
        if agent_risk.policy_class(tool) is None:
            return "unclassified"
        try:
            level = agent_risk.assess(tool, a)[0]
        except Exception:  # noqa: BLE001
            level = "none"
        dom = domains.domain_of(tool, a, level)
        if dom == "exec" and tool in FORGE_HOP_SAFE_WRITES:
            dom = "outbound"        # a connector write classifies as exec only when its risk is not yet assessed
        if dom in DENY_DOMAINS:
            return "exec" if dom == "exec" else "reserved"        # an unclassified tool counts as exec (fail closed)
        if gate.is_self_governance(tool, a) or gate.touches_hub_origin(a):
            return "self_governance"
    except Exception:  # noqa: BLE001 - cannot decide: refuse
        log.warning("broker deny check failed (refusing)", exc_info=True)
        return "reserved"
    return None


def registry_tool_names() -> frozenset[str]:
    """Every tool the registry knows (built-in, extension, connector definitions): the inventory a manifest is checked
    against and the set an inventory test enumerates."""
    from hub.tools import registry
    names = {d["function"]["name"] for d in registry.TOOL_DEFINITIONS}
    names |= {d["function"]["name"] for d in registry._EXTENSION_DEFS}
    try:
        names |= {d["function"]["name"] for d in registry._connector_definitions()}
    except Exception:  # noqa: BLE001 - no connectors configured
        log.debug("connector definitions unavailable", exc_info=True)
    return frozenset(n for n in names if isinstance(n, str))


# ---------------------------------------------------------------- caller context and frame
@dataclass
class CallerContext:
    """Who is calling and in what situation. Built by the model-facing tool (F4-a) from the runner's TaskContext
    (``CallerContext.from_task``) or by a REST route (Workshop "Try it safely"). The broker never infers
    ``attended`` from anything the child says."""
    ws: Any = None
    confirmer: Any = None
    device: str | None = None
    attended: bool = False
    initiator: str = "user"               # 'user' | 'iris' (journal initiator)
    session_id: str | None = None
    task_id: str | None = None
    goal_id: str | None = None
    taint_sources: set = field(default_factory=set)
    call_approved: bool = False           # the caller says it showed the call card; ONLY believed with ``approval_token``
    approval_token: str | None = None     # ``bridge.issue_call_approval(name, args, principal)``, minted where the card was shown
    screen: bool = False

    @classmethod
    def from_task(cls, tctx: Any, *, task_id: str | None = None, call_approved: bool = False,
                  approval_token: str | None = None) -> "CallerContext":
        srcs = set(getattr(tctx, "taint_sources", None) or ())
        if getattr(tctx, "tainted", False) and not srcs:
            srcs.add("private")
        init = getattr(tctx, "initiator", "user")
        return cls(ws=getattr(tctx, "ws", None), confirmer=getattr(tctx, "confirmer", None),
                   device=getattr(tctx, "origin_device_id", None),
                   attended=bool(getattr(tctx, "attended", False)) and init == "user"
                   and not getattr(tctx, "autonomous", False),
                   initiator=init if init in ("user", "iris") else "iris", session_id=getattr(tctx, "session_id", None),
                   task_id=task_id, goal_id=getattr(tctx, "goal_id", None), taint_sources=srcs,
                   call_approved=call_approved, approval_token=approval_token)


@dataclass
class Frame:
    """One invocation of one forged tool (design 6.6)."""
    tool: str                                  # the forged tool name (without prefix)
    hash: str
    tier: str
    title: str
    permissions: Any                           # manifest Permissions
    effective_risk: tuple[str, ...]
    principal: Any                             # lifecycle.Principal (the CALLING principal)
    ctx: CallerContext
    dry_run: bool = False
    max_hops: int = 10
    wall_s: float = 20.0
    taint: set = field(default_factory=set)    # monotonic
    calls: int = 0
    bytes_total: int = 0
    effects: list = field(default_factory=list)
    hops: list = field(default_factory=list)    # [{"tool","outcome"}] outcomes: ran|failed|refused|simulated|declined
    parent_id: int | None = None
    violation: str | None = None
    aborted: str | None = None       # F-9: switched off while running: the child is stopped, nothing is suspended
    declined: int = 0
    observed: list = field(default_factory=list)


@dataclass(frozen=True)
class HopInfo:
    """What an executor (or a test recorder) can see about the hop it is running for."""
    forged_tool: str
    forged_hash: str
    tier: str
    principal: Any
    hop_tool: str
    hop_args: dict
    taint_level: str
    parent_id: int | None
    hop_index: int
    dry_run: bool


_hop_var: contextvars.ContextVar = contextvars.ContextVar("iris_forge_hop", default=None)


def current_hop() -> HopInfo | None:
    """The hop being executed in this context, or None outside a forged call's hop."""
    return _hop_var.get()


# ---------------------------------------------------------------- argument helpers
def _walk(obj: Any, key: str = "", depth: int = 0):
    """(key, string) for every string and number in a JSON-ish structure; depth-bounded (deeper = signalled by key
    '\\x00deep'). Numbers are yielded as text so ``{"host": 2130706433}`` is still examined."""
    if depth > MAX_ARG_DEPTH:
        yield "\x00deep", ""
        return
    if isinstance(obj, str):
        yield key, obj
    elif isinstance(obj, (int, float)) and not isinstance(obj, bool):
        yield key, str(obj)
    elif isinstance(obj, dict):
        for k, v in obj.items():
            yield from _walk(v, str(k).lower() if isinstance(k, str) else "", depth + 1)
    elif isinstance(obj, (list, tuple)):
        for v in obj:
            yield from _walk(v, key, depth + 1)


def _depth_ok(obj: Any, depth: int = 0) -> bool:
    if depth > MAX_ARG_DEPTH:
        return False
    if isinstance(obj, dict):
        return all(_depth_ok(v, depth + 1) for v in obj.values())
    if isinstance(obj, (list, tuple)):
        return all(_depth_ok(v, depth + 1) for v in obj)
    return True


_PATH_KEY = re.compile(r"(?:^|_)(?:path|paths|file|files|filename|filepath|dir|dirs|directory|folder|source|sources|src|"
                       r"dest|destination|dst|archive|zip|root|cwd|save_as|outfile|output_path|out_path|repo_path)$")
# keys that are only sometimes paths (an e-mail "to", a "target" device): paths when the VALUE looks like a path or the
# tool's own schema describes them as one (F-4); a key the schema does not declare at all is ALWAYS treated as a path
_WEAK_PATH_KEY = re.compile(r"(?:^|_)(?:target|output|out|location|from|to|input|in)$")
_WRITE_KEY = re.compile(r"(?:^|_)(?:output|out|outfile|save_as|dest|destination|dst|to|target|output_path|out_path)$")
_PATHISH = re.compile(r"^(?:[A-Za-z]:|[\\/]|~|\.\.?[\\/])|[\\/]")
_SRC_KEY = re.compile(r"(?:^|_)(?:source|sources|src|from|input|in)$")
_SCHEME = re.compile(r"^[A-Za-z][A-Za-z0-9+.\-]{1,15}://")
_PATH_DESC = re.compile(r"path|file|folder|director|\.(?:png|pdf|zip|docx|xlsx|csv)", re.I)
# F-1: argument names that carry a network location, whatever the tool
_HOSTISH_KEY = re.compile(r"(?:^|_)(?:url|urls|uri|uris|host|hosts|hostname|hostnames|domain|domains|server|servers|"
                          r"endpoint|endpoints|base_url|address|addresses|ip|ips|origin|referer|referrer|proxy|"
                          r"webhook|callback|link|links|feed|nameserver|resolver)$")
_HOST_CHARS = re.compile(r"^[a-z0-9._\-]+$")
_IPV4 = re.compile(r"^\d{1,3}(?:\.\d{1,3}){3}$")
_TLD = re.compile(r"\.[a-z]{2,}$")


class _HostBad(Exception):
    """A host-looking value that cannot be proven to be a declared host."""


def _host_of(s: str, hostish: bool, netish: bool) -> str | None:
    """The (lower-case ASCII) host ``s`` would contact, None when ``s`` is not host-like at all, ``_HostBad`` when it
    looks like a host but cannot be compared (userinfo, bad port, non-https scheme, unicode, IPv6 ...)."""
    t = s.strip()
    if not t:
        if hostish:
            raise _HostBad
        return None
    if len(t) > 2048 or any(ch.isspace() or ord(ch) < 32 for ch in t):
        if hostish or _SCHEME.match(t):
            raise _HostBad
        return None
    m = _SCHEME.match(t)
    if m:
        if t[:m.end() - 3].lower() != "https":
            raise _HostBad
        rest = t[m.end():]
        explicit = True
    else:
        if "\\" in t and not hostish:
            return None                                              # a Windows path, not a network location
        rest, explicit = (t[2:] if t.startswith("//") else t), hostish or t.startswith("//")
    if "\\" in rest.split("/", 1)[0]:
        raise _HostBad
    auth = re.split(r"[/?#]", rest, maxsplit=1)[0]
    if "@" in auth:
        if explicit or "/" in rest:
            raise _HostBad                                           # smuggled userinfo: trusted.example.com@evil.example.com
        return None                                                  # an e-mail address is not a network location
    host, port = auth, ""
    if auth.startswith("["):
        if not hostish and not explicit and not netish:
            return None
        raise _HostBad                                               # IPv6 literals can never be a declared host
    if ":" in auth:
        host, _, port = auth.rpartition(":")
        if not port.isdigit() or int(port) != 443:
            if explicit or hostish:
                raise _HostBad
            return None
    host = host.rstrip(".").lower()
    if not explicit and not hostish:
        looks = bool(_IPV4.match(host) or ("." in host and _TLD.search(host) and _HOST_CHARS.match(host)))
        if not looks or not (netish or port or _IPV4.match(host)):
            return None
    if not host or ".." in host or not host.isascii() or not _HOST_CHARS.match(host):
        raise _HostBad                                               # unicode / punycode tricks: only ASCII compares
    return host


def _tool_props(tool: str) -> dict | None:
    """The tool's own argument schema properties (F-4), None for a tool with no known schema."""
    try:
        from hub.tools import registry
        sch = registry._schema_for(tool)
        if isinstance(sch, dict):
            props = sch.get("properties")
            return props if isinstance(props, dict) else {}
    except Exception:  # noqa: BLE001 - schema unknown: stricter handling
        log.debug("no schema for %s", tool, exc_info=True)
    return None


def _is_network(tool: str) -> bool:
    try:
        from hub.connectors import egress
        return egress.egress_class(tool) != "local"
    except Exception:  # noqa: BLE001 - cannot tell: it may contact a host
        return True


def _inside(path: str, roots: list[str]) -> bool:
    try:
        lit = os.path.normcase(os.path.normpath(path))
        real = os.path.normcase(os.path.realpath(path))
        for r in roots:
            rl = os.path.normcase(os.path.normpath(r))
            rr = os.path.normcase(os.path.realpath(r))
            if all(_under(p, base) for p, base in ((lit, rl), (real, rr))):
                return True
    except (ValueError, OSError):
        return False
    return False


def _under(path: str, root: str) -> bool:
    try:
        return os.path.commonpath([path, root]) == root
    except ValueError:
        return False


def _file_root() -> str:
    """Where the file tools resolve a RELATIVE path (``fileops._resolve``): the hub's file-system root."""
    from hub.tools import file_system
    return str(file_system._ALLOWED_ROOT)


def _path_value(props: dict | None, key: str, s: str) -> tuple[bool, bool]:
    """(is_path, is_write_key) for one string value under ``key``."""
    strong, weak = bool(_PATH_KEY.search(key)), bool(_WEAK_PATH_KEY.search(key))
    wkey = bool(_WRITE_KEY.search(key))
    if props is None:
        return (strong or weak or bool(_PATHISH.search(s))), wkey       # unknown tool: any path-looking value
    spec = props.get(key)
    if not isinstance(spec, dict):                                       # key the schema does not declare: by name
        return (strong or weak or (bool(_PATHISH.search(s)) and not _SCHEME.match(s))), wkey
    if strong:
        return True, wkey
    if weak:
        return (bool(_PATH_DESC.search(str(spec.get("description", "")))) or bool(_PATHISH.search(s))), wkey
    return False, wkey


def scope_violation(perms: Any, tool: str, args: dict, read_only: bool) -> str | None:
    """Manifest-scope check of the arguments (design 6.6 step 3). A code on violation, else None."""
    from hub.autonomy import gate
    try:
        if not _depth_ok(args):
            return "too_deep"
        if gate.touches_protected(args) or gate.touches_protected_parent(tool, args):
            return "protected_path"
        devices = set(getattr(perms, "devices", ("hub",)) or ("hub",))
        for k in ("target_device", "device"):
            v = args.get(k)
            if v not in (None, "") and v not in devices:
                return "device_not_declared"
        hosts = {str(h).lower() for h in (getattr(perms, "hosts", ()) or ())}
        netish = _is_network(tool)
        if netish and not hosts:
            return "host_not_declared"       # F-1: a tool that reaches the network needs a declared host, whatever its args
        props = _tool_props(tool)
        reads, writes = list(perms.paths_read), list(perms.paths_write)
        for key, s in _walk(args):
            if key == "\x00deep":
                return "too_deep"
            if len(s) > 8000:
                if _HOSTISH_KEY.search(key):
                    return "host_not_declared"
                if _PATH_KEY.search(key) or _WEAK_PATH_KEY.search(key):
                    return "path_not_declared"
                continue
            try:
                host = _host_of(s, bool(_HOSTISH_KEY.search(key)), netish)
            except _HostBad:
                return "host_not_declared"
            if host is not None:
                if host not in hosts:
                    return "host_not_declared"
                continue
            if _SCHEME.match(s):
                continue
            is_path, wkey = _path_value(props, key, s)
            if key and is_path:
                v = s.strip()
                if "\x00" in s or not v or v.startswith("~") or re.match(r"^[A-Za-z]:(?![\\/])", v):
                    return "path_not_declared"
                if not os.path.isabs(v):             # relative: the file tools resolve it under their root, never "here"
                    v = os.path.join(_file_root(), v)
                if gate.is_protected_path(v):
                    return "protected_path"
                roots = writes if (wkey or not (read_only or _SRC_KEY.search(key))) else reads
                if not roots or not _inside(v, roots):
                    return "path_not_declared"
    except Exception:  # noqa: BLE001 - cannot decide: violation (fail closed)
        log.warning("broker scope check failed (refusing)", exc_info=True)
        return "scope_error"
    return None


# ---------------------------------------------------------------- sanitising and capping results
def _clean_str(s: str, cap: int) -> str:
    out = []
    for ch in s:
        cat = unicodedata.category(ch)
        if cat == "Cf":                       # bidi marks, zero-width, BOM, soft hyphen
            continue
        if cat in ("Cc", "Cs", "Co", "Cn") and ch not in "\n\t":
            out.append(" ")
            continue
        if cat in ("Zl", "Zp"):
            out.append("\n")
            continue
        out.append(ch)
    t = "".join(out)
    return t if len(t) <= cap else t[:cap]


def _shape(obj: Any, str_cap: int, st: dict, depth: int = 0) -> Any:
    """Sanitise strings and bound containers; ``st['cut']`` records that something was cut."""
    if depth > 10:
        st["cut"] = True
        return "[too deep]"
    if isinstance(obj, str):
        if len(obj) > str_cap:
            st["cut"] = True
        return _clean_str(obj, str_cap)
    if isinstance(obj, dict):
        if len(obj) > 100:
            st["cut"] = True
        return {_clean_str(str(k), 80): _shape(v, str_cap, st, depth + 1) for k, v in list(obj.items())[:100]}
    if isinstance(obj, (list, tuple)):
        if len(obj) > 200:
            st["cut"] = True
        return [_shape(v, str_cap, st, depth + 1) for v in list(obj)[:200]]
    if obj is None or isinstance(obj, (bool, int)):
        return obj
    if isinstance(obj, float):
        return obj if obj == obj and obj not in (float("inf"), float("-inf")) else None
    return _clean_str(str(obj), str_cap)


_PEM = re.compile(r"-----BEGIN [A-Z0-9 ]{1,40}-----.*?(?:-----END [A-Z0-9 ]{1,40}-----|\Z)", re.S)


def _pre_redact(obj: Any, depth: int = 0) -> Any:
    """Forge-specific pass (SA-F3 F-11) before ``logs.redact_obj``: PEM blocks (body included) and dict KEYS, which the
    generic redactor leaves alone."""
    from hub import logs
    if depth > 12:
        return "[too deep]"
    if isinstance(obj, str):
        return _PEM.sub("[redacted private key]", obj)
    if isinstance(obj, dict):
        return {(logs.redact(_PEM.sub("[redacted private key]", k)) if isinstance(k, str) else k): _pre_redact(v, depth + 1)
                for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_pre_redact(v, depth + 1) for v in obj]
    return obj


def _redact(obj: Any) -> Any:
    try:
        from hub import logs
        return logs.redact_obj(_pre_redact(obj))
    except Exception:  # noqa: BLE001 - never hand unredacted data over if the redactor is broken
        return {"ok": False, "error": "result withheld (redaction unavailable)"}


def cap_json(obj: Any, limit: int) -> tuple[Any, bool]:
    """Sanitise (control / bidi), redact secrets and cut ``obj`` until its JSON is at most ``limit`` bytes.
    Returns (value, truncated)."""
    st = {"cut": False}
    cap = MAX_STR
    while True:
        val = _redact(_shape(obj, cap, st))
        text = json.dumps(val, default=str, ensure_ascii=True)
        if len(text) <= limit:
            return val, bool(st["cut"])
        st["cut"] = True
        if cap <= 32:
            break
        cap //= 2
    keep = max(0, limit - 120)
    return {"ok": bool(isinstance(obj, dict) and obj.get("ok", True) is not False), "truncated": True,
            "text": _clean_str(json.dumps(val, default=str, ensure_ascii=True), keep)[:keep]}, True


# ---------------------------------------------------------------- the broker
Dispatch = Callable[..., Awaitable[str]]


class Broker:
    """The parent-side bridge for one forged call. ``await broker.call(tool, args)`` for every ``iris.call``."""

    def __init__(self, frame: Frame, *, lifecycle: Any = None, dispatch: Dispatch | None = None,
                 monotonic: Callable[[], float] = time.monotonic,
                 on_declined: Callable[[], bool] | None = None) -> None:
        self.frame = frame
        self.lifecycle = lifecycle
        self._dispatch = dispatch
        self._mono = monotonic
        self._started = monotonic()
        self._waited = 0.0
        self._on_declined = on_declined

    # ------------------------------------------------------------------ journal helpers
    def _jctx(self, **extra: Any) -> dict:
        f = self.frame
        return {"initiator": f.ctx.initiator, "attended": bool(f.ctx.attended), "goal_id": f.ctx.goal_id,
                "task_id": f.ctx.task_id, "taint": "strict", "parent": f.parent_id, **extra}

    def _skip_row(self, tool: str, args: dict, note: str) -> None:
        """Journal a refused / simulated hop. Never raises (the refusal stands either way)."""
        try:
            from hub import logs
            from hub.autonomy import journal
            safe_args = logs.redact_obj(args) if isinstance(args, dict) else {}
            if len(json.dumps(safe_args, default=str)) > 4000:
                safe_args = {"_note": "arguments too large to journal"}
            journal.record_skipped({"tool": tool if isinstance(tool, str) and NAME_RE.fullmatch(tool) else "?",
                                    "args": safe_args, "device": None, "domain": "forge",
                                    "risk": "none"}, self._jctx(), note)
        except Exception:  # noqa: BLE001
            log.warning("could not journal a skipped forge hop", exc_info=True)

    def _refuse(self, tool: str, args: dict, reason: str, error: str, *, outcome: str = "refused") -> dict:
        self.frame.hops.append({"tool": tool if isinstance(tool, str) else "?", "outcome": outcome, "reason": reason})
        self._skip_row(tool, args, f"refused: {reason}")
        return {"ok": False, "refused": True, "reason": reason, "error": error}

    def _violate(self, tool: Any, args: dict, code: str) -> None:
        f = self.frame
        f.violation = f.violation or code
        f.hops.append({"tool": tool if isinstance(tool, str) else "?", "outcome": "violation", "reason": code})
        self._skip_row(tool if isinstance(tool, str) else "?", args if isinstance(args, dict) else {},
                       f"refused: guard violation ({code})")
        log.warning("forge guard violation: tool=%s hop=%s code=%s", _log_safe(f.tool, 64), _log_safe(tool), _log_safe(code, 64))
        raise BridgeViolation(f"broker:{code}")

    # ------------------------------------------------------------------ main entry
    async def call(self, tool: str, args: dict) -> dict:
        t_in = self._mono()
        try:
            return await self._call(tool, args)
        finally:
            self._waited += self._mono() - t_in

    async def _call(self, tool: str, args: dict) -> dict:
        f = self.frame
        f.calls += 1
        if not isinstance(args, dict):
            args = {}
        if not isinstance(tool, str) or not NAME_RE.fullmatch(tool):
            self._violate(tool, args, "bad_tool_name")
        code = deny_reason(tool, args)
        if code:
            self._violate(tool, args, f"deny_{code}")
        if tool not in f.permissions.tools:
            self._violate(tool, args, "not_declared")
        ro = self._read_only(tool, args)
        sv = scope_violation(f.permissions, tool, args, ro)
        if sv:
            self._violate(tool, args, sv)
        # ---- from here on: refusals (structured), not violations
        if self._switched_off():
            self._abort(tool, args, "forge_disabled")             # F-9: stop the child, do not just refuse this hop
        if not f.ctx.attended:
            return self._refuse(tool, args, "unattended", "forged tools do not run unattended")
        if f.calls > f.max_hops:
            return self._refuse(tool, args, "budget", "this tool used all of its steps", outcome="refused")
        child_time = (self._mono() - self._started) - self._waited
        if child_time > f.wall_s + DEADLINE_SLACK_S:
            return self._refuse(tool, args, "deadline", "this tool ran out of time")
        try:
            size = len(json.dumps(args, default=str))
        except (TypeError, ValueError):
            size = MAX_HOP_ARGS_BYTES + 1
        if size > MAX_HOP_ARGS_BYTES or not _depth_ok(args):
            return self._refuse(tool, args, "args_too_large", "the arguments are too large")
        return await self._gated(tool, copy.deepcopy(args), ro)

    @staticmethod
    def _paused() -> bool:
        try:
            from hub.autonomy import killswitch
            return bool(killswitch.is_paused())
        except Exception:  # noqa: BLE001 - cannot tell: treated as paused
            return True

    @staticmethod
    def _read_only(tool: str, args: dict) -> bool:
        try:
            from hub.autonomy import gate
            return bool(gate.build_call(tool, args).read_only)
        except Exception:  # noqa: BLE001
            return False

    # ------------------------------------------------------------------ gate and dispatch
    def _switched_off(self) -> bool:
        from hub import forge, labs  # noqa: F401 - importing labs installs the provider behind forge.enabled()
        return (not forge.enabled()) or self._paused()

    def _abort(self, tool: Any, args: dict, code: str) -> None:
        """The Tool Forge was switched off (or IRIS paused) while the child was running: stop the child NOW. This is not
        a guard violation of the tool: ``bridge`` sees ``frame.aborted`` and does not suspend or trip anything."""
        f = self.frame
        f.aborted = f.aborted or code
        f.hops.append({"tool": tool if isinstance(tool, str) else "?", "outcome": "refused", "reason": code})
        self._skip_row(tool if isinstance(tool, str) else "?", args if isinstance(args, dict) else {}, f"refused: {code}")
        raise BridgeViolation(f"broker:{code}")

    def _card_line(self, raised: bool) -> str:
        f = self.frame
        return (f"[{f.title}] forge__{f.tool}, a tool IRIS wrote (asked by a tool IRIS wrote; trial tier "
                f"{f.tier.replace('_', ' ')}), wants to run this step"
                + ("; this step is riskier than the tool declared" if raised else ""))

    async def _gated(self, tool: str, args: dict, ro_hint: bool) -> dict:
        from hub.agent import risk as rg
        from hub.autonomy import gate as agate
        from hub.tools import registry
        f, ctx = self.frame, self.frame.ctx
        device = args.get("target_device") or ctx.device
        try:
            call = agate.build_call(tool, args, device)
            level, why = rg.assess(tool, args)
        except Exception:  # noqa: BLE001
            log.warning("forge hop classification failed", exc_info=True)
            return self._refuse(tool, args, "gate_error", "this step could not be checked")
        read_only = bool(call.read_only) and level == "none"
        # (5) observed risk: a hop above the tool's effective risk raises the floor and always asks
        raised = False
        if level != "none" and level not in f.effective_risk:
            raised = True
            f.observed.append(level)
            if self.lifecycle is not None:
                try:
                    self.lifecycle.observe_hop(f.tool, f.hash, (level,))
                    v = self.lifecycle.store.get_version(f.hash)
                    if v is not None and v.tier in ("approved_per_call", "quarantined", "suspended"):
                        f.tier = v.tier        # observe_hop may have demoted the tool: the stricter tier now applies
                except Exception:  # noqa: BLE001 - the ask still happens; the floor is best effort here
                    log.warning("observe_hop failed", exc_info=True)
            f.effective_risk = tuple(dict.fromkeys((*f.effective_risk, level)))
        policy = fr.hop_policy(f.tier, read_only)
        if policy == "deny":
            return self._refuse(tool, args, "tier", "this tool may not run a step right now")
        # (6) dry run: read-only hops are real reads, everything else is only recorded
        if policy == "simulate" or (f.dry_run and not read_only):
            return self._simulate(tool, args)
        # (7) gate under STRICT taint
        tainted = bool(f.taint) or f.tier != "trusted"
        try:
            found = rg.extra_gate(tool, args, autonomous=False, tainted=tainted, allow_autonomous_exec=False,
                                  taint_level="strict", context_hosts=frozenset())
        except Exception:  # noqa: BLE001 - cannot evaluate: ask
            found = ("this step could not be checked", ["gate:error"])
        codes = list(found[1]) if found else []
        if any(c == rg.RULE_DENY_CODE for c in codes):
            return self._refuse(tool, args, "rule", "your guard rules do not allow this step")
        # F-3 / F-1: every non-read-only hop asks (also the first hop of a trusted tool with a clean caller) and a hop
        # that reaches the network always asks, whatever its read-only class says
        needs_ask = (bool(found) or level != "none" or policy == "ask" or raised or bool(call.always_confirm)
                     or not read_only or _is_network(tool))
        ask_here = needs_ask and level == "none"       # level != none: the DISPATCHER builds the real card (F-2)
        if ask_here:
            denial = await self._ask(tool, args, found, why, raised, device)
            if denial is not None:
                return denial
            if self._switched_off():                  # F-9: re-checked after the human wait
                self._abort(tool, args, "forge_disabled")
        # (8) dispatch inside the journal
        return await self._run_hop(tool, args, call, device, ask_here, needs_ask, level, found, raised, registry)

    def _simulate(self, tool: str, args: dict) -> dict:
        f = self.frame
        try:
            from hub import logs
            shown = json.dumps(logs.redact_obj(args), default=str, ensure_ascii=True)
        except Exception:  # noqa: BLE001
            shown = "{}"
        shown = _clean_str(shown, 300)
        text = f"dry run: would call {tool} with args {shown}"
        f.effects.append({"would": tool, "args": json.loads(json.dumps(args, default=str))})
        f.hops.append({"tool": tool, "outcome": "simulated"})
        self._skip_row(tool, args, "dry run: not run")
        return {"ok": True, "dry_run": True, "note": "not run: this tool is in its trial period", "result": text}

    def _declined(self, tool: str, args: dict) -> dict:
        """Bookkeeping for a card the human did not approve (shared by the broker's and the dispatcher's card)."""
        f = self.frame
        f.declined += 1
        stop = False
        if self._on_declined is not None:
            try:
                stop = bool(self._on_declined())
            except Exception:  # noqa: BLE001
                log.warning("declined-card bookkeeping failed", exc_info=True)
        if stop:                        # more than 3 declined cards in a day: end the run, the bridge trips + suspends
            f.violation = "declined_limit"
            self._skip_row(tool, args, "refused: declined")
            raise BridgeViolation("broker:declined_limit")
        return self._refuse(tool, args, "declined", "that step was not approved", outcome="declined")

    async def _ask(self, tool: str, args: dict, found: Any, why: str, raised: bool, device: str | None) -> dict | None:
        """Show the card for a hop the dispatcher will NOT ask about (risk none). It is the card a direct call would
        show (same summary and preview) plus the forge context line. Returns a refusal dict if not approved."""
        from hub.agent import risk as rg
        from hub.tools import registry
        f, ctx = self.frame, self.frame.ctx
        summary = registry._summarize(tool, args)
        if len(summary) > rg.CARD_SUMMARY_LIMIT:
            return self._refuse(tool, args, "too_large_to_show", "this step is too large to show for approval")
        reason = rg.merge_reasons(found[0] if found else None, why or None) or "a step of a tool IRIS wrote"
        digest = registry._args_digest(args)
        scope_tok = rg.open_task_scope(None, allow_grants=False)          # no ambient "Allow for this task" grant applies
        call_tok = rg.set_call_context(rg.CallContext(args, list(found[1]) if found else [], gate_only=True,
                                                      taint_level="strict"))
        card_tok = rg.set_card_context({"line": self._card_line(raised), "tool": f"forge__{f.tool}"})
        try:
            approved, err = await rg.request_confirmation(
                ctx.ws, tool=tool, summary=summary, log_summary=f"forge__{f.tool} -> {registry._log_summary(tool, args) or tool}",
                preview=registry._preview(tool, args), risk="destructive", reason=reason, target_device=device,
                confirmer=ctx.confirmer, timeout=min(registry.CONFIRMATION_TIMEOUT_SECONDS, HOP_CARD_TIMEOUT_S))
        finally:
            rg.reset_card_context(card_tok)
            rg.reset_call_context(call_tok)
            rg.close_task_scope(scope_tok)
        if not approved:
            return self._declined(tool, args)
        if registry._args_digest(args) != digest:
            return self._refuse(tool, args, "args_changed", "the step changed after it was shown")
        return None

    def _record_approval(self, tool: str, args: dict, call: Any, device: str | None) -> str | None:
        """The human's yes becomes a consumed approval of THIS frozen call, which the journal demands for always-confirm
        calls (I0), exactly as the agent runner does for a direct call. None = could not record -> do not run."""
        from hub.tools import registry
        try:
            from hub.autonomy import approvals
            ctx = self.frame.ctx
            row = approvals.request(mode="live", tool=tool, args=args, device=device, risk=call.risk,
                                    summary=registry._summarize(tool, args), taint="strict", goal_id=ctx.goal_id,
                                    task_id=ctx.task_id)
            approvals.decide(row["id"], True, "user")
            approvals.consume(row["id"], tool=tool, args=args, device=device, attended=bool(ctx.attended), taint="strict")
            return str(row["id"])
        except Exception:  # noqa: BLE001
            log.warning("could not record approval for forge hop %s", _log_safe(tool), exc_info=True)
            return None

    async def _run_hop(self, tool: str, args: dict, call: Any, device: str | None, asked: bool, needs_ask: bool,
                       level: str, found: Any, raised: bool, registry: Any) -> dict:
        """Dispatch the hop. The journal row (and the consumed approval of an always-confirm call) is written by the
        dispatcher's ``before_run`` hook, i.e. only AFTER the card the human actually saw was approved (F-2)."""
        from hub import logs
        from hub.agent import risk as rg
        from hub.agent import taint as taintmod
        from hub.autonomy import journal, taintscope, undo
        from hub.tools import file_system
        f, ctx = self.frame, self.frame.ctx
        state: dict = {"rid": None, "err": None}
        loop = asyncio.get_running_loop()
        limit = registry.tool_timeout(tool, args, 30.0)
        cm_box: list = []

        async def before_run(info: dict) -> str | None:
            carded = asked or bool(info.get("asked"))
            if needs_ask and not carded:
                state["err"] = "no_card"
                return "no approval card was shown for this step"       # never run what the human has not seen
            if self._switched_off():
                state["err"] = "forge_disabled"
                return "the Tool Forge is switched off"
            run_args = info.get("args") if isinstance(info.get("args"), dict) else args
            approval_id: str | None = None
            from hub.autonomy import gate as agate
            if agate.is_always_confirm(call):
                approval_id = self._record_approval(tool, run_args, call, device)
                if approval_id is None:
                    state["err"] = "approval_unrecorded"
                    return "the approval could not be recorded"
            call_d = {"tool": tool, "args": run_args, "device": device, "domain": call.domain, "risk": call.risk,
                      "always_confirm": call.always_confirm}
            try:
                state["rid"] = journal.begin(call_d, self._jctx(approval_id=approval_id, inverse=undo.capture))
            except journal.JournalError:
                state["err"] = "not_run"
                return "not run"
            except Exception:  # noqa: BLE001 - journal unavailable for a hop: it does not run
                log.warning("forge hop journal failed", exc_info=True)
                state["err"] = "journal_unavailable"
                return "the journal could not record this step"
            if cm_box:                                  # the tool's own time starts now, after the human wait
                cm_box[0].reschedule(loop.time() + limit)
            return None

        info = HopInfo(f.tool, f.hash, f.tier, f.principal, tool, copy.deepcopy(args), "strict", f.parent_id,
                       len(f.hops) + 1, f.dry_run)
        hop_tok = _hop_var.set(info)
        scope_tok = rg.open_task_scope(None, allow_grants=False)
        call_tok = rg.set_call_context(rg.CallContext(args, list(found[1]) if found else [], gate_only=(level == "none"),
                                                      taint_level="strict"))
        card_tok = rg.set_card_context({"line": self._card_line(raised), "tool": f"forge__{f.tool}"})
        fs_tok = file_system.WRITE_CTX.set({"session": ctx.session_id, "taint": "private"})
        ts_tok = taintscope.creator_level.set("strict")
        raw: Any = None
        try:
            try:
                if self._dispatch is not None:          # test seam: a replaced dispatcher still goes through the hook
                    veto = await before_run({"asked": False, "args": args})
                    raw = json.dumps({"ok": False, "error": veto}) if veto else await asyncio.wait_for(
                        self._dispatch(tool, copy.deepcopy(args), ctx.ws, device, confirmer=ctx.confirmer), timeout=limit)
                else:
                    async with asyncio.timeout(registry.CONFIRMATION_TIMEOUT_SECONDS + 30.0 + limit) as cm:
                        cm_box.append(cm)
                        raw = await registry.async_dispatch(tool, copy.deepcopy(args), ctx.ws, device,
                                                            confirmer=ctx.confirmer, before_run=before_run)
            except asyncio.CancelledError:
                if state["rid"] is not None:
                    try:
                        journal.mark_unknown(state["rid"], "cancelled while in flight")
                    except Exception:  # noqa: BLE001
                        log.warning("could not mark forge hop unknown", exc_info=True)
                raise
            except TimeoutError:
                raw = json.dumps({"ok": False, "error": f"{tool} timed out"})
            except Exception as e:  # noqa: BLE001 - one bad hop never crashes the call
                log.warning("forge hop %s raised %s", _log_safe(tool), type(e).__name__)
                raw = json.dumps({"ok": False, "error": "failed"})
        finally:
            taintscope.creator_level.reset(ts_tok)
            file_system.WRITE_CTX.reset(fs_tok)
            rg.reset_card_context(card_tok)
            rg.reset_call_context(call_tok)
            rg.close_task_scope(scope_tok)
            _hop_var.reset(hop_tok)
        rid = state["rid"]
        res = self._parse(raw)
        if rid is None:
            # nothing ran: the dispatcher refused, the card was declined, or the hook vetoed (never leak its text)
            err = str(res.get("error") or "").lower()
            if state["err"] == "forge_disabled":
                self._abort(tool, args, "forge_disabled")
            if state["err"] in ("approval_unrecorded", "journal_unavailable", "not_run", "no_card"):
                return self._refuse(tool, args, state["err"], "this step could not be recorded, so it was not run")
            if needs_ask and ("declin" in err or "timed out" in err):
                return self._declined(tool, args)
            return self._refuse(tool, args, "not_run", "this step was not run")
        ok = res.get("ok") is not False and not res.get("error")
        try:
            journal.finish(rid, ok, str(logs.redact(raw if isinstance(raw, str) else json.dumps(res, default=str)))[:500])
        except Exception:  # noqa: BLE001 - the hop ran; recording failed (startup sweep marks it unknown)
            log.warning("could not finish forge hop journal row %s", rid, exc_info=True)
        # (9) taint is monotonic: whatever source the hop result carries joins the frame and the session
        src = taintmod.normalize_source(res.get("untrusted_source")) if res.get("untrusted") is True else None
        if src:
            f.taint.add(src)
            taintmod.mark(ctx.session_id, source=src)
        f.taint.add("private")           # a forged tool's output is strict (FG-I7); applies to its remaining hops too
        val, truncated = cap_json(res, MAX_HOP_BYTES)
        size = len(json.dumps(val, default=str))
        if f.bytes_total + size > MAX_TOTAL_BYTES:
            f.hops.append({"tool": tool, "outcome": "ran" if ok else "failed", "capped": True})
            return {"ok": False, "refused": True, "reason": "budget", "error": "the tool received as much data as allowed"}
        f.bytes_total += size
        f.hops.append({"tool": tool, "outcome": "ran" if ok else "failed", "journal_id": rid,
                       "write": not (call.read_only and call.risk == "none")})
        if isinstance(val, dict):
            val = {**val, "untrusted": True, "untrusted_source": "private", **({"truncated": True} if truncated else {})}
        else:
            val = {"ok": ok, "value": val, "untrusted": True, "untrusted_source": "private"}
        return val

    @staticmethod
    def _parse(raw: Any) -> dict:
        try:
            res = json.loads(raw) if isinstance(raw, (str, bytes)) else raw
        except (ValueError, RecursionError):
            return {"ok": False, "error": "unusable result"}
        if isinstance(res, dict):
            return res
        return {"ok": True, "value": res}
