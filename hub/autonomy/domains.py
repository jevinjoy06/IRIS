"""Domains (tool classes) and the autonomy dial (design sections 3.1 and 3.2). Pure data and functions.

Every registered tool maps to exactly one domain; a tool nobody classified falls into ``exec``, the strictest
non-risky domain (``is_classified`` lets a test fail on it). A call whose ``risk.assess`` is not ``none``
belongs to the matching risky domain (destructive / outbound / spend) whatever its tool says.

Dial: ``{domain[@device]: level}`` with levels L0 observe, L1 suggest, L2 act with approval, L3 act and report.
Risky domains and home_security are capped at L2 (no dial level or grant auto-runs them).
Stored in the ``autonomy_dial`` setting as JSON; ``{}`` means the built-in defaults below.
"""
from __future__ import annotations

import json
import re
import unicodedata
from typing import Any, Mapping

LEVELS = {"L0": 0, "L1": 1, "L2": 2, "L3": 3}
LEVEL_NAMES = {v: k for k, v in LEVELS.items()}

RISKY_DOMAINS = frozenset({"destructive", "outbound", "spend"})
HOME_SECURITY = "home_security"
HOME_CONTROL = "home_control"
# Always-confirm domains: every call asks a human, attended only, whatever the dial or any grant says.
FORGE = "forge"   # Tool Forge: forge__* calls. Always-confirm (L2 cap, FG-I14); NOT in BASE_DOMAINS so the dial/API listing is unchanged while Labs is off
ALWAYS_CONFIRM_DOMAINS = RISKY_DOMAINS | {HOME_SECURITY, FORGE}
BASE_DOMAINS = frozenset({
    "observe", "notify", "desktop", "files_scratch", "files_user", "exec", "web", "memory", "automation",
    HOME_CONTROL, HOME_SECURITY,
}) | RISKY_DOMAINS
# Physical-security tools (homes design). ANY other ``home_*`` tool nobody classified is home_security too:
# a new actuator is fail-closed the day it registers.
HOME_SECURITY_TOOLS = frozenset({"home_lock", "home_unlock", "home_alarm", "home_garage", "home_camera_view"})
HOME_CONTROL_TOOLS = frozenset({"home_light", "home_lights", "home_climate", "home_thermostat", "home_scene",
                                "home_media", "home_switch", "home_fan", "home_blinds", "home_set"})
_HOME_READ_ONLY = frozenset({"home_status", "home_list", "home_state", "home_devices"})
MAX_RISKY_LEVEL = 2
# Name tokens that mark a physical-security actuator or viewer on ANY tool (mcp__*, skills, new tools nobody
# classified). Tokens, not substrings, so ``blocked`` / ``clockwork`` do not match; fused compounds are listed.
_SECURITY_TOKENS = frozenset({
    "lock", "locks", "unlock", "unlocks", "relock", "deadbolt", "alarm", "alarms", "disarm", "garage", "door",
    "doors", "doorbell", "gate", "gates", "camera", "cameras", "cam", "cams", "siren", "sirens", "intercom",
})
_SECURITY_FUSED = ("unlock", "disarm", "deadbolt", "doorbell", "garage", "doorlock")
_NAME_SPLIT_RE = re.compile(r"[^A-Za-z0-9]+|(?<=[a-z0-9])(?=[A-Z])")


# Lookalike letters NFKC leaves alone (Cyrillic/Greek) mapped to ASCII (names and paths).
CONFUSABLES = {ord(k): v for k, v in {
    "а": "a", "е": "e", "о": "o", "р": "p", "с": "c", "х": "x", "у": "y",
    "і": "i", "ј": "j", "һ": "h", "ѕ": "s", "ԁ": "d", "ԛ": "q", "ԝ": "w",
    "б": "6", "в": "b", "м": "m", "н": "h", "к": "k", "т": "t", "г": "r",
    "α": "a", "ε": "e", "ο": "o", "ρ": "p", "ι": "i", "ν": "v", "κ": "k",
    "ı": "i", "․": ".", "‧": ".", "∕": "/", "⁄": "/", "⧵": "/",
}.items()}

def _is_forge(tool: str) -> bool:
    """Any spelling of ``forge__*`` (case, width, zero-width, lookalikes); fails toward "is forged"."""
    from hub.forge import is_forge_name
    return is_forge_name(tool)


def fold_name(name: str) -> str:
    """Canonical form of a TOOL NAME for every name-based classification: NFKC (full-width, ligatures, ...), invisible
    format/control characters removed (zero-width space/joiner, BOM, soft hyphen, bidi marks), Cyrillic/Greek
    lookalike letters mapped to ASCII. The raw name is still what dispatches; this only decides how it is classified."""
    if not isinstance(name, str):
        return ""
    t = unicodedata.normalize("NFKC", name)
    t = "".join(c for c in t if unicodedata.category(c) not in ("Cf", "Cc"))
    return unicodedata.normalize("NFKC", t.translate(CONFUSABLES))


def looks_like_home_security(tool: str) -> bool:
    """True when the tool NAME suggests a lock/alarm/garage/door/gate/camera/siren (any prefix, any case; the name
    is folded first so full-width / zero-width / confusable spellings do not hide it)."""
    if not isinstance(tool, str):
        return False
    tool = fold_name(tool)
    low = tool.lower()
    if any(f in low for f in _SECURITY_FUSED):
        return True
    return any(t.lower() in _SECURITY_TOKENS for t in _NAME_SPLIT_RE.split(tool) if t)


# Generic service-call tools (Home Assistant call_service, ha_*, any mcp__* with a domain/service shape) are not named
# for what they do; the DOMAIN / SERVICE / ENTITY arguments say it. Classified by name pattern AND by arguments.
_SERVICE_TOOL_RE = re.compile(r"(?i)(?:^|[^a-z0-9])(?:call[_-]?service|service[_-]?call|ha[_-]|homeassistant|home[_-]?assistant|"
                              r"hass|invoke[_-]?service|run[_-]?service|execute[_-]?service|turn[_-]?(?:on|off)|toggle|"
                              r"open[_-]?cover|close[_-]?cover|press|trigger|activate|control)")
_SERVICE_ARG_KEYS = frozenset({"domain", "service", "service_name", "service_domain", "entity_id", "entity_ids", "entity",
                               "device_class", "device_type", "platform", "target", "action", "command", "name", "type",
                               "service_data", "data"})
_SECURITY_DOMAIN_WORDS = frozenset({"lock", "locks", "unlock", "relock", "alarm", "alarm_control_panel", "alarm_control",
                                    "garage", "door", "doors", "cover", "covers", "siren", "sirens", "camera", "cameras",
                                    "gate", "gates", "deadbolt", "disarm", "arm_away", "arm_home", "doorbell", "intercom"})


def _arg_strings(obj: Any, depth: int = 0, key: str = "") -> "list[tuple[str, str]]":
    out: list[tuple[str, str]] = []
    if depth > 4:
        return out
    if isinstance(obj, str):
        if len(obj) <= 300:
            out.append((key, obj))
    elif isinstance(obj, Mapping):
        for k, v in obj.items():
            if isinstance(k, str):
                out.extend(_arg_strings(v, depth + 1, fold_name(k).lower()))
    elif isinstance(obj, (list, tuple)):
        for v in obj[:50]:
            out.extend(_arg_strings(v, depth + 1, key))
    return out


def args_look_home_security(tool: str, args: "Mapping | None") -> bool:
    """True when a generic service-call style tool (by name pattern, an mcp__* tool, or any tool whose args carry a
    ``domain``/``service`` pair) names a lock/alarm/garage/door/cover/siren/camera domain, service or entity."""
    if not isinstance(args, Mapping) or not args:
        return False
    name = fold_name(tool)
    keys = {fold_name(k).lower() for k in args if isinstance(k, str)}
    shaped = bool({"service", "service_name", "domain", "service_domain"} & keys)
    if not (shaped or name.startswith("mcp__") or _SERVICE_TOOL_RE.search(name)):
        return False
    for k, v in _arg_strings(args):
        if k and k not in _SERVICE_ARG_KEYS:
            continue
        low = fold_name(v).lower()
        words = [w for w in re.split(r"[^a-z0-9]+", low) if w]
        if any(w in _SECURITY_DOMAIN_WORDS for w in words) or any(f in low for f in _SECURITY_FUSED):
            return True
        if any(low.startswith(p) for p in ("lock.", "alarm_control_panel.", "cover.", "camera.", "siren.")):
            return True
    return False


# Defaults of design section 3.2 (a strict superset of today: unattended non-read-only work asks).
DEFAULT_DIAL: dict[str, int] = {
    "observe": 3, "notify": 3, "desktop": 2, "files_scratch": 3, "files_user": 2, "exec": 2, "web": 3,
    "memory": 2, "automation": 1, "destructive": 1, "outbound": 1, "spend": 1,
    HOME_CONTROL: 2, HOME_SECURITY: 1,
}
DEFAULT_MCP_LEVEL = 2  # an MCP server nobody configured asks

_DEVICE_RE = re.compile(r"[A-Za-z0-9_.\-]{1,64}")
_MCP_RE = re.compile(r"mcp:[A-Za-z0-9_.\-]{1,64}")

# Non-read-only registered tools. Read-only tools (risk.READ_ONLY_TOOLS, connector ``auto``) are ``observe``.
TOOL_DOMAINS: dict[str, str] = {
    # notify
    "notify": "notify", "timer_set": "notify", "timer_cancel": "notify", "ask_user": "notify", "watch_process": "notify",
    # observe (not on READ_ONLY_TOOLS because they need a device round-trip, but they only look)
    "checkpoint_list": "observe", "look": "observe", "screen_explain": "observe", "live_view": "observe",
    "snapshot_feed": "observe", "describe_feed": "observe", "watch_feed": "automation",
    # desktop
    "app_open": "desktop", "window_focus": "desktop", "window_action": "desktop", "media_control": "desktop",
    "volume": "desktop", "open_url": "desktop", "lock_screen": "desktop", "set_setting": "desktop",
    "clipboard_write": "desktop", "handoff_to": "desktop",
    # files: file_write / docs_write are split by path in domain_of; screenshot_save writes only to scratch
    "screenshot_save": "files_scratch",
    "file_move": "files_user", "file_copy": "files_user", "file_rename": "files_user", "file_delete": "files_user",
    "checkpoint_rollback": "files_user", "zip_create": "files_user", "zip_extract": "files_user",
    # exec
    "execute_command": "exec", "run_python": "exec", "process_stop": "exec", "power_action": "exec",
    "scene_run": "exec", "course_dates_to_calendar": "exec", "mail_drafts_push": "exec", "mail_batch_send": "exec",
    "plan_week_apply": "exec",
    # web
    "web_fetch": "web", "web_browse": "web", "web_screenshot": "web", "http_request": "web",
    # memory (persistent state about the user or their studies)
    "memory_write": "memory", "memory_forget": "memory", "course_add_syllabus": "memory",
    "course_save_syllabus": "memory", "study_start": "memory", "study_stop": "memory", "cards_import": "memory",
    "cards_draft": "memory", "cards_approve": "memory", "quiz_start": "memory", "lecture_summarize": "memory",
    "capture": "memory", "mail_draft_create": "memory", "mail_draft_reply": "memory", "mail_draft_discard": "memory",
    "assignment_update": "memory",
    # automation (things that make IRIS act later)
    "schedule": "automation", "alarm_set": "automation", "alarm_cancel": "automation",
    "scene_draft_from_text": "automation", "goal_control": "automation", "plan_propose": "automation", "watch_add": "automation", "watch_remove": "automation",
}
_PATH_SPLIT_TOOLS = frozenset({"file_write", "docs_write"})
# Connector write tools (Google/Microsoft): exec unless the risk assessment makes them outbound/destructive.
_CONNECTOR_WRITE_PREFIXES = ("gcal_", "gtasks_", "gmail_", "gdrive_", "ms_", "outlook_", "onedrive_")


def parse_level(value: Any) -> int:
    if isinstance(value, bool):
        raise ValueError(f"bad level {value!r}")
    if isinstance(value, int) and 0 <= value <= 3:
        return value
    if isinstance(value, str) and value.strip().upper() in LEVELS:
        return LEVELS[value.strip().upper()]
    raise ValueError(f"bad level {value!r} (use L0, L1, L2 or L3)")


def valid_domain(name: str) -> bool:
    return name in BASE_DOMAINS or name == FORGE or bool(_MCP_RE.fullmatch(name))


def parse_dial(raw: "str | Mapping | None") -> dict[str, int]:
    """Validate a stored/submitted dial; returns ``{key: int}`` (the overrides only). Raises ValueError.
    Unknown domains, bad devices and risky levels above L2 are rejected, never silently clamped."""
    if raw is None or raw == "":
        return {}
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except json.JSONDecodeError as e:
            raise ValueError(f"dial is not valid JSON: {e.msg}") from e
    if not isinstance(raw, Mapping):
        raise ValueError("dial must be an object of domain -> level")
    out: dict[str, int] = {}
    for key, val in raw.items():
        if not isinstance(key, str):
            raise ValueError("dial keys must be strings")
        domain, _, device = key.partition("@")
        if not valid_domain(domain):
            raise ValueError(f"unknown dial domain {domain!r}")
        if "@" in key and not _DEVICE_RE.fullmatch(device):
            raise ValueError(f"bad device in dial key {key!r}")
        level = parse_level(val)
        if domain in ALWAYS_CONFIRM_DOMAINS and level > MAX_RISKY_LEVEL:
            raise ValueError(f"{domain} is capped at L{MAX_RISKY_LEVEL}")
        out[key] = level
    return out


def dump_dial(dial: Mapping[str, int]) -> str:
    return json.dumps({k: LEVEL_NAMES[v] for k, v in sorted(dial.items())}, separators=(",", ":"))


def _forge_level(dial: Mapping[str, int], device: str | None) -> int:
    try:
        for key in ((f"{FORGE}@{device}",) if device else ()) + (FORGE,):
            if key in dial:
                return min(MAX_RISKY_LEVEL, max(0, int(dial[key])))
    except (TypeError, ValueError):
        return 1
    return 1


def effective_level(dial: Mapping[str, int], domain: str, device: str | None = None) -> int:
    """The level for ``domain`` on ``device``: the device override, else the domain, else the default.
    Unknown or unparsable values fail closed to L1 (suggest only), never upward."""
    if domain == FORGE:     # FG-I14: never above L2, whatever a stored dial or a grant says
        return _forge_level(dial, device)
    try:
        if device and f"{domain}@{device}" in dial:
            return min(3, max(0, int(dial[f"{domain}@{device}"])))
        if domain in dial:
            return min(3, max(0, int(dial[domain])))
    except (TypeError, ValueError):
        return 1
    if domain in DEFAULT_DIAL:
        return DEFAULT_DIAL[domain]
    return DEFAULT_MCP_LEVEL if domain.startswith("mcp:") else 1


def _declared_domain(tool: str) -> str | None:
    """The domain a family declared for a NEW tool (hub/tools/policy_decl.py), consulted after TOOL_DOMAINS."""
    try:
        from hub.agent import risk
        decl = risk._decl(tool)     # None when a built-in table or a connector manifest claims the name
        return decl.domain if decl is not None and decl.domain in BASE_DOMAINS else None
    except Exception:  # noqa: BLE001 - doubt: unclassified, which is the stricter ``exec``
        return None


def is_classified(tool: str) -> bool:
    """True when ``tool`` has an explicit domain (read-only, table, connector write or MCP)."""
    tool = fold_name(tool)
    if tool.startswith("home_"):
        return True   # classified by rule: unknown home_* is home_security
    if tool in TOOL_DOMAINS or tool in _PATH_SPLIT_TOOLS or tool.startswith(("mcp__", "skill__")) or _is_forge(tool):
        return True
    if _declared_domain(tool) is not None:
        return True       # W0-a: a family declaration (hub/tools/policy_decl.py) names the domain
    if tool.startswith(_CONNECTOR_WRITE_PREFIXES):
        return True
    return _is_read_only(tool)


def _is_read_only(tool: str) -> bool:
    from hub.agent import risk  # lazy: keeps this module cheap to import for settings validation
    return risk.is_read_only(tool)


def domain_of(tool: str, args: Mapping | None = None, risk_level: str = "none") -> str:
    """The single domain of one call. ``risk_level`` is ``risk.assess(tool, args)[0]``."""
    args = args if isinstance(args, Mapping) else {}
    tool = fold_name(tool)           # W3 (4): NFKC / zero-width / confusables never change how a name classifies
    if tool.lower().startswith(("home_", "home-")) and not tool.startswith("home_"):
        tool = "home_" + tool[5:]
    if args_look_home_security(tool, args) and not (tool.startswith("home_") and tool in _HOME_READ_ONLY):
        return HOME_SECURITY         # W3 (3): a generic service call is classified by its domain/service/entity args too
    if tool.startswith("home_") and tool not in _HOME_READ_ONLY:
        # home_security wins over any risk level (the stricter, attended-only domain); unknown home_* too
        return HOME_CONTROL if tool in HOME_CONTROL_TOOLS and risk_level not in RISKY_DOMAINS else HOME_SECURITY
    if (tool not in TOOL_DOMAINS and tool not in _PATH_SPLIT_TOOLS and not tool.startswith(_CONNECTOR_WRITE_PREFIXES)
            and looks_like_home_security(tool)
            and (tool.startswith("mcp__") or not _is_read_only(tool))):
        return HOME_SECURITY      # MCP/other lock/alarm/garage/door/camera tools: attended-only, whatever the dial
    if risk_level in RISKY_DOMAINS:
        return risk_level
    if _is_forge(tool):      # Tool Forge: its own always-confirm domain (a risky hop is risky on its own row)
        return FORGE
    if tool.startswith("mcp__"):
        server = tool.split("__", 2)[1] if tool.count("__") >= 2 else ""
        return f"mcp:{server}" if _MCP_RE.fullmatch(f"mcp:{server}") else "exec"
    if tool.startswith("skill__"):      # R2-15 K2: a skill chains other tools; each step is classified on its own
        return "exec"
    if tool == "execute_command":
        from hub.agent import shellclass
        try:
            return "observe" if shellclass.is_read_only(args.get("command")) else "exec"
        except Exception:  # noqa: BLE001 - a classifier bug must fail closed to the stricter domain
            return "exec"
    if tool in _PATH_SPLIT_TOOLS:
        from hub.agent import risk
        try:
            return "files_scratch" if risk._in_scratch(args.get("path") or args.get("file")) else "files_user"
        except Exception:  # noqa: BLE001
            return "files_user"
    if tool in TOOL_DOMAINS:
        return TOOL_DOMAINS[tool]
    if _is_read_only(tool):
        return "observe"
    return _declared_domain(tool) or "exec"


def migrate_legacy(allow_autonomous_exec: bool, dial_raw: "str | Mapping | None") -> tuple[dict[str, int], bool]:
    """Fold the legacy ``allow_autonomous_exec=true`` into the dial: exec, files_user and desktop go to L3
    (only ever raising, and only for keys the user has not set). Returns ``(dial, changed)``. The caller
    persists the result and clears the legacy flag in the same update so it runs once."""
    dial = parse_dial(dial_raw)
    if not allow_autonomous_exec:
        return dial, False
    changed = False
    for dom in ("exec", "files_user", "desktop"):
        if dom not in dial:
            dial[dom] = 3
            changed = True
    return dial, changed
