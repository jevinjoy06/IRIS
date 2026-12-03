"""Tool definitions (OpenAI/Ollama format) and dispatch.

``async_dispatch`` is the single choke point every tool call goes through, so
the risk gate (hub/agent/risk.py) lives here: a call whose assessed risk is
not ``none`` needs human approval before it runs, and fails closed otherwise.
"""
import asyncio
import inspect
import copy
import json
import time
import logging
from typing import TYPE_CHECKING, Callable, Iterable

if TYPE_CHECKING:
    from fastapi import WebSocket

from hub.tools import file_system, web_search, clipboard, system_info, notifications, timers, window_control
from hub.tools import ask_user, look, run_python, web_fetch, file_search
from hub.tools import shell, devtools, browse, github_read, extra, http_request, research_tools, result_taint
from hub.tools.remote_exec import execute_remote, CONFIRMATION_TIMEOUT_SECONDS
from hub.agent import risk as risk_gate, ownerquote
from hub.research.policy import guard as subject_guard
from hub import memory
from hub import devices
from hub import alarms, scheduler

log = logging.getLogger("iris.registry")

def _fn(name: str, description: str, parameters: dict) -> dict:
    return {"type": "function", "function": {"name": name, "description": description, "parameters": parameters}}

TOOL_DEFINITIONS = [
    _fn("file_read", "Read the contents of a file on the hub machine (text files, plus .docx/.pptx/.xlsx and .pdf text).", {
        "type": "object",
        "properties": {
            "path": {"type": "string", "description": "Bare relative path from FILE_SYSTEM_ROOT (the user's home folder), e.g. 'Documents/notes.txt'. No leading slash or backslash, and no '~' — those are rejected."},
        },
        "required": ["path"],
    }),
    _fn("file_write", "Write content to a file on the hub machine. Creates parent directories as needed.", {
        "type": "object",
        "properties": {
            "path": {"type": "string", "description": "Bare relative path from FILE_SYSTEM_ROOT (the user's home folder), e.g. 'Documents/notes.txt'. No leading slash or backslash, and no '~' — those are rejected."},
            "content": {"type": "string", "description": "Text content to write"},
            "risk": risk_gate.RISK_PARAM,
        },
        "required": ["path", "content"],
    }),
    _fn("file_list", "List the contents of a folder on the hub machine ('what is in my Documents'). Use file_find to search by name or file_search to search inside files.", {
        "type": "object",
        "properties": {
            "path": {"type": "string", "description": "Bare relative path from FILE_SYSTEM_ROOT (the user's home folder), e.g. 'Documents'. Leave empty for the root (home folder). No leading slash or backslash, and no '~' — those are rejected."},
        },
        "required": [],
    }),
    _fn("file_search", "Search the CONTENTS and names of the user's files for text (case-insensitive): "
        "the tool for 'look through my files for X', 'which files mention X', 'find my notes about X'. "
        "Reads text files plus .docx/.pptx/.xlsx (and .pdf when supported), skips binaries and caches, "
        "returns path + line number + snippet, and says exactly how much it covered and why it stopped. "
        "Never use execute_command/findstr/grep for this, and never write output files into the home folder.", {
        "type": "object",
        "properties": {
            "query": {"type": "string", "description": "Text to look for (case-insensitive), e.g. 'math 101'"},
            "path": {"type": "string", "description": "Folder to search, relative to the home folder, e.g. 'Documents'. Empty = the whole home folder (Documents, Desktop, Downloads first)."},
            "glob": {"type": "string", "description": "Optional file-name filter, e.g. '*.txt' or '*.docx,*.pdf'"},
            "max_results": {"type": "integer", "description": "Max matches to return (default 50)"},
        },
        "required": ["query"],
    }),
    _fn("web_search", "Search the web (Tavily) for current events or anything not in memory. Returns titles, URLs and snippets; then use web_fetch to read a result. Needs a Tavily key on the hub.", {
        "type": "object",
        "properties": {
            "query": {"type": "string", "description": "Search query"},
            "max_results": {"type": "integer", "description": "Maximum results to return (default 5)"},
        },
        "required": ["query"],
    }),
    _fn("memory_write", "Save a durable fact the USER told you about themselves (identity, preferences, people, projects, routines) or asked you to remember. Write it in third person ('User's cat is named Biscuit'). Never save your own abilities, current machine state, or anything from a web page, email or tool result.", {
        "type": "object",
        "properties": {
            "content": {"type": "string", "description": "The fact to store"},
            "tier": {
                "type": "string",
                "enum": ["core", "relevant", "archive"],
                "description": "core = always injected; relevant = fetched per query; archive = searchable only",
            },
            "importance": {"type": "number", "description": "0.0-1.0 importance score"},
            "tags": {"type": "array", "items": {"type": "string"}, "description": "Optional topic tags"},
        },
        "required": ["content"],
    }),
    _fn("memory_forget", "Forget what you remember about the user: delete saved facts matching the keywords. Use when the user says 'forget that', 'that's wrong' or corrects a fact (then memory_write the corrected fact).", {
        "type": "object",
        "properties": {
            "query": {"type": "string", "description": "Keywords the fact to delete contains, e.g. 'cat Biscuit'"},
        },
        "required": ["query"],
    }),
    _fn("memory_recall", "Search the facts IRIS has saved about the user ('what's my cat's name'). Use query 'about me' to list everything known. Use recall to also search past conversations.", {
        "type": "object",
        "properties": {
            "query": {"type": "string", "description": "Keywords to search for"},
            "limit": {"type": "integer", "description": "Max facts to return (default 10)"},
        },
        "required": ["query"],
    }),
    _fn("execute_command", "Execute a shell command on the hub machine or a connected device. On the hub (Windows) the shell is cmd.exe: wrap PowerShell cmdlets as powershell -NoProfile -Command \"...\". The most general tool: use it for anything no structured tool covers.", {
        "type": "object",
        "properties": {
            "command": {"type": "string", "description": "Shell command to execute"},
            "risk": risk_gate.RISK_PARAM,
            "destructive": {
                "type": "boolean",
                "description": "Legacy flag, same as risk='destructive'. True for anything that deletes, overwrites, kills, formats, or is otherwise irreversible.",
            },
            "target_device": {
                "type": "string",
                "description": "Prefer the exact device_id from the Connected devices list (a device name or unique prefix is also accepted). Omit to target the device this request came from.",
            },
            "timeout": {"type": "integer", "description": "Max execution time in seconds (default 30, max 30)"},
        },
        "required": ["command", "risk"],
    }),
    _fn("clipboard_read", "Read what is on the system clipboard. Use for 'what did I just copy' or 'summarise what I copied'.", {
        "type": "object",
        "properties": {},
        "required": [],
    }),
    _fn("clipboard_write", "Put text on the system clipboard so the user can paste it ('copy that to my clipboard').", {
        "type": "object",
        "properties": {
            "text": {"type": "string", "description": "Text to copy to clipboard"},
        },
        "required": ["text"],
    }),
    _fn("system_info", "Overall snapshot of this PC: total CPU and RAM use, disk space, battery, hostname, OS. It cannot say WHICH program is using the CPU or memory (use process_list for that) or whether wifi/internet works (network_info).", {
        "type": "object",
        "properties": {},
        "required": [],
    }),
    _fn("notify", "Show a desktop notification toast ('notify me', 'pop up a message'). Use timer_set or alarm_set for something that should fire later.", {
        "type": "object",
        "properties": {
            "title": {"type": "string", "description": "Notification title (default 'IRIS')"},
            "message": {"type": "string", "description": "Notification message"},
        },
        "required": ["message"],
    }),
    _fn("timer_set", "Start a countdown timer ('set a timer for 10 minutes') that notifies when it ends. Use alarm_set for a time of day or a ringing alarm, schedule for a task IRIS should do later.", {
        "type": "object",
        "properties": {
            "seconds": {"type": "integer", "description": "Duration in seconds (1 to 86400)"},
            "message": {"type": "string", "description": "Message to send when timer fires"},
        },
        "required": ["seconds", "message"],
    }),
    _fn("timer_list", "List the countdown timers that are running ('what timers do I have', 'how long is left on the timer'). Alarms are separate: use alarm_list.", {"type": "object", "properties": {}, "required": []}),
    _fn("timer_cancel", "Cancel a running countdown timer ('cancel that timer', 'stop the pasta timer'). With one timer running no argument is needed; otherwise give its id (see timer_list) or part of its message, or all=true to cancel every timer. Use alarm_cancel for alarms.", {
        "type": "object",
        "properties": {
            "id": {"type": "integer", "description": "Timer id from timer_list (optional)"},
            "message": {"type": "string", "description": "Part of the timer's message, e.g. 'pasta' (optional)"},
            "all": {"type": "boolean", "description": "Cancel every running timer (optional)"},
        },
        "required": [],
    }),
    _fn("window_list", "List the open windows (titles and positions). Use for 'what do I have open' and to find the exact title for window_focus.", {
        "type": "object",
        "properties": {},
        "required": [],
    }),
    _fn("window_focus", "Bring a window to the front by (part of) its title ('switch to Chrome'). Use window_list first if unsure of the title.", {
        "type": "object",
        "properties": {
            "title": {"type": "string", "description": "Window title to search for"},
        },
        "required": ["title"],
    }),
    _fn("app_open", "Launch a program by name or path ('open Notepad', 'start Spotify'). Use open_url for a web address and file_open for a document.", {
        "type": "object",
        "properties": {
            "name": {"type": "string", "description": "Application name or path (e.g., 'notepad', 'C:\\Program Files\\App\\app.exe')"},
            "risk": risk_gate.RISK_PARAM,
        },
        "required": ["name"],
    }),
    _fn("web_fetch", "Fetch a web page (http/https) and return its readable text. Use after web_search to read a result, or for a URL boss gives you.", {
        "type": "object",
        "properties": {
            "url": {"type": "string", "description": "Full URL to fetch"},
            "max_chars": {"type": "integer", "description": "Max characters of text to return (default 12000)"},
        },
        "required": ["url"],
    }),
    _fn("run_python", "Run a Python 3 snippet on the hub in a fresh temp directory and return stdout/stderr. Good for calculations, parsing, file sizes, data work. Print what you want to see.", {
        "type": "object",
        "properties": {
            "code": {"type": "string", "description": "Python source to run"},
            "timeout": {"type": "integer", "description": "Seconds before it is killed (default 20, max 60)"},
            "network": {"type": "boolean", "description": "Allow network access (default false; the user is asked first)"},
            "allow_writes_to": {"type": "string", "description": "A folder the code may write to besides its scratch folder (default none; the user is asked first)"},
            "risk": risk_gate.RISK_PARAM,
        },
        "required": ["code", "risk"],
    }),
    _fn("ask_user", "Ask boss ONE specific question and wait for the answer. Only when a wrong guess would matter and nothing (the conversation, memory, files) tells you the answer.", {
        "type": "object",
        "properties": {
            "question": {"type": "string", "description": "One short question"},
        },
        "required": ["question"],
    }),
    _fn("schedule", "Schedule a task for IRIS to carry out later, once or on repeat (e.g. reminders, periodic checks): 'remind me at 5', 'every morning check X'. Use alarm_set for a ringing alarm and timer_set for a short countdown. The goal is run as a fresh task at that time.", {
        "type": "object",
        "properties": {
            "when": {"type": "string", "description": "ISO 8601 local time, 'HH:MM', 'tomorrow HH:MM', or 'in N minutes/hours/days'"},
            "goal": {"type": "string", "description": "What to do at that time, as an instruction (e.g. 'remind boss to stretch with a notification')"},
            "recurring": {"type": "string", "description": "Omit for one-shot; else 'hourly', 'daily', 'weekly', or 'every N minutes/hours/days'"},
            "risk": risk_gate.RISK_PARAM,
        },
        "required": ["when", "goal"],
    }),
    _fn("alarm_set", "Set a real alarm that rings on a device even if the app is hidden. Give a time (when) OR a calendar event (event + day + minutes_before, e.g. 45 minutes before the first class tomorrow). The alarm follows the event if it moves.", {
        "type": "object",
        "properties": {
            "when": {"type": "string", "description": "'HH:MM' (next occurrence, local), ISO 8601, or 'in N minutes/hours'. Omit when using event."},
            "label": {"type": "string", "description": "What the alarm says (default 'Alarm')"},
            "device": {"type": "string", "description": "device_id to ring on; omit for the default device"},
            "repeat": {"type": "string", "description": "Omit for one-shot; 'daily' or 'weekdays' (needs a time of day)"},
            "event": {"type": "string", "description": "Calendar-relative: 'first' or part of the event title"},
            "day": {"type": "string", "description": "With event: 'today', 'tomorrow' (default) or YYYY-MM-DD"},
            "minutes_before": {"type": "integer", "description": "With event: minutes before it starts (default 0)"},
        },
        "required": [],
    }),
    _fn("alarm_list", "List the active alarms ('what alarms do I have'). Use schedule_list to see reminders and repeating tasks too.", {"type": "object", "properties": {}, "required": []}),
    _fn("alarm_cancel", "Cancel one alarm by its id ('cancel my 7am alarm'); call alarm_list first to find the id.", {
        "type": "object",
        "properties": {"id": {"type": "integer", "description": "Alarm id"}},
        "required": ["id"],
    }),
    _fn("look", "Take a screenshot of the screen and describe it (vision model). Use when you need to see what's on screen.", {
        "type": "object",
        "properties": {
            "device": {"type": "string", "description": "device_id; omit for the hub's own screen"},
            "question": {"type": "string", "description": "What to look for (optional)"},
            "image_path": {"type": "string", "description": "Describe a saved web_screenshot PNG (its returned path) instead of the screen"},
        },
        "required": [],
    }),
    _fn("web_browse", "Open a page in a headless browser (JavaScript runs) and read it: text, links or title. "
        "Read-only (no clicks or forms). Use when web_fetch returns an empty/JS-only page.", {
        "type": "object",
        "properties": {
            "url": {"type": "string", "description": "http(s) URL"},
            "extract": {"type": "string", "enum": list(browse.EXTRACT_MODES), "description": "text (default), links or title"},
            "wait_for": {"type": "string", "description": "Optional CSS selector to wait for before reading"},
            "max_chars": {"type": "integer", "description": "Max characters of text to return (default 12000)"},
        },
        "required": ["url"],
    }),
    _fn("web_screenshot", "Render a web page in a headless browser and save a screenshot (PNG); returns the file path. "
        "Pass that path as image_path to `look` to have it described.", {
        "type": "object",
        "properties": {"url": {"type": "string", "description": "http(s) URL"}},
        "required": ["url"],
    }),
    _fn("github", "Read-only GitHub status through the gh CLI: repo summary, pull requests, issues, CI runs "
        "(action='checks'), or the user's notifications. Optional repo as 'owner/name' (default: the IRIS repo) "
        "and number to view one item.", {
        "type": "object",
        "properties": {
            "action": {"type": "string", "enum": list(github_read.ACTIONS)},
            "repo": {"type": "string", "description": "owner/name, e.g. 'octocat/hello-world'"},
            "number": {"type": "integer", "description": "PR / issue / run number to view in detail"},
            "state": {"type": "string", "enum": list(github_read.STATES), "description": "For prs/issues lists (default open)"},
        },
        "required": ["action"],
    }),
] + devtools.TOOL_DEFINITIONS + extra.TOOL_DEFINITIONS + research_tools.TOOL_DEFINITIONS

# Google (read-only Calendar/Gmail) tools. The import is guarded so a missing
# Google library or a broken integration never takes the registry down.
try:
    from hub.integrations.tools import DISPATCH as GOOGLE_DISPATCH
    from hub.integrations.tools import TOOL_DEFINITIONS as _GOOGLE_DEFS
except Exception as _e:  # noqa: BLE001 - any import-time failure means "no Google"
    log.info("Google tools unavailable: %s", _e)
    GOOGLE_DISPATCH = {}
    _GOOGLE_DEFS = []
GOOGLE_LEGACY_NAMES = frozenset(d["function"]["name"] for d in _GOOGLE_DEFS)
# Google connector tools (hub/connectors/google): Calendar/Tasks/Gmail/Drive with write support. Offered per
# granted capability; every write is gated by hub.connectors.google.policy via hub.agent.risk.
try:
    from hub.connectors.google import tools as _gconn
    GOOGLE_DISPATCH = {**GOOGLE_DISPATCH, **_gconn.DISPATCH}
    _GOOGLE_DEFS = _GOOGLE_DEFS + _gconn.TOOL_DEFINITIONS
except Exception as _e:  # noqa: BLE001 - a broken connector must not take the registry down
    log.info("Google connector tools unavailable: %s", _e)
    _gconn = None
GOOGLE_TOOL_NAMES = frozenset(d["function"]["name"] for d in _GOOGLE_DEFS)
GOOGLE_CONNECTOR_NAMES = GOOGLE_TOOL_NAMES - GOOGLE_LEGACY_NAMES
_NL = "\n"


def _card_text(tool_name: str, tool_input: dict, preview_text: str) -> str:
    """Card text: the SERVER-VERIFIED preview first, then the model-supplied request, each clearly labelled."""
    body = _summarize(tool_name, tool_input)
    if not preview_text:
        return body
    return ("[VERIFIED BY IRIS - looked up from your account]" + _NL + preview_text + _NL + _NL +
            "[REQUESTED BY THE MODEL - not verified]" + _NL + body)
TOOL_DEFINITIONS = TOOL_DEFINITIONS + _GOOGLE_DEFS


def google_available() -> bool:
    """True when Google is switched on in settings AND authorized."""
    if not GOOGLE_TOOL_NAMES:
        return False
    try:
        from hub import settings
        if not settings.get("google_enabled"):
            return False
        from hub.integrations.google import get_default_client
        return bool(get_default_client().is_authorized())
    except Exception as e:  # noqa: BLE001 - availability probe must never raise
        log.debug("google availability check failed: %s", e)
        return False


def google_connector_names() -> frozenset[str]:
    """Connector tools usable right now (setting on, connected, capability granted)."""
    if _gconn is None:
        return frozenset()
    try:
        from hub import settings
        if not settings.get("google_enabled"):
            return frozenset()
        return _gconn.available_tool_names()
    except Exception as e:  # noqa: BLE001 - availability probe must never raise
        log.debug("google connector availability check failed: %s", e)
        return frozenset()


# Registered (the undo window dispatches them) but never offered to the model: they only act on hub-issued records.
MODEL_HIDDEN_TOOLS = frozenset({"git_undo"})


def active_tool_definitions() -> list[dict]:
    """Tool schemas to offer the model now: Google's only when usable (legacy read-only tools need the old
    token; connector tools need the matching granted capability)."""
    legacy_on = google_available()
    conn_on = google_connector_names()
    base = [t for t in TOOL_DEFINITIONS
            if ((n := t["function"]["name"]) not in GOOGLE_TOOL_NAMES
                or (n in GOOGLE_LEGACY_NAMES and legacy_on) or n in conn_on) and n not in MODEL_HIDDEN_TOOLS]
    from hub import labs   # V1-01: unfinished features stay out of the model's tool list unless Labs is on
    return labs.filter_definitions(_without_local_only_tools(base) + _without_local_only_tools(
        list(_EXTENSION_DEFS) + _connector_definitions() + ([] if labs.hides_mcp() else _mcp_definitions())
        + _skill_definitions()))


def _without_local_only_tools(defs: list[dict]) -> list[dict]:
    """Local-only mode is default-deny: only tools classified ``local`` are offered."""
    try:
        from hub.connectors import egress
        if egress.local_only():
            return [t for t in defs if egress.egress_class(t["function"]["name"]) == "local"]
    except Exception as e:  # noqa: BLE001
        log.debug("local-only filter unavailable: %s", e)
        return []   # cannot tell: offer nothing rather than leak
    return defs


def _skill_definitions() -> list[dict]:
    """``skill__<name>`` tools of the owner's approved skills (R2-15 K2). Never raises."""
    try:
        from hub.skills import runner as skill_runner
        return skill_runner.definitions()
    except Exception as e:  # noqa: BLE001 - skills are optional
        log.debug("skill tools unavailable: %s", e)
        return []


def _connector_definitions() -> list[dict]:
    """Tools of connected, enabled connectors (hub/connectors). Never raises."""
    try:
        from hub.connectors.registry import registry
        return registry.tool_definitions()
    except Exception as e:  # noqa: BLE001 - connectors are optional
        log.debug("connector tools unavailable: %s", e)
        return []


def _mcp_definitions() -> list[dict]:
    """Tools of connected MCP servers (hub/mcp). Never raises: no MCP => no extra tools."""
    try:
        from hub.mcp.manager import manager
        return manager.tool_definitions()
    except Exception as e:  # noqa: BLE001 - the bridge is optional
        log.debug("mcp tools unavailable: %s", e)
        return []


# Tools whose results are point-in-time snapshots (stale within minutes);
# fact extraction skips turns that used them so they don't pollute memory.
TRANSIENT_TOOLS = frozenset({
    "system_info", "execute_command", "file_list", "file_read", "file_search", "window_list",
    "clipboard_read", "web_search", "web_fetch", "run_python", "look",
    "web_browse", "web_screenshot", "github", "process_list", "network_info", "battery_info",
    "research_topic", "research_self", "disk_usage", "find_duplicates", "pdf_text", "git_local", "http_request",
    "calendar_agenda", "email_unread", "email_search",
})

# W6-04 (I-14): finance, habit, warranty and 2FA results never go through fact extraction. The names live with the tools.
from hub.tools import life_tools as _life_tools  # noqa: E402
TRANSIENT_TOOLS = TRANSIENT_TOOLS | _life_tools.SENSITIVE_TOOL_NAMES
# W6-05: security posture, approval history and backup state are point-in-time and sensitive.
from hub.tools import iris_tools as _iris_tools  # noqa: E402
TRANSIENT_TOOLS = TRANSIENT_TOOLS | _iris_tools.TRANSIENT_NAMES
# W6-15: Canvas grades, what-ifs, classmates' text and course files are private point-in-time reads (mirror of
# hub/connectors/canvas/policy.TRANSIENT; a test keeps them equal).
TRANSIENT_TOOLS = TRANSIENT_TOOLS | frozenset({"grades_check", "canvas_grade_whatif", "canvas_upcoming", "canvas_modules",
                                               "canvas_files", "canvas_discussions"})
# SA-W6-A L1: every policy_decl declaration with transient=True (the default) is transient too, so a future chunk that
# declares its tools cannot forget; policy_decl.transient_names() is the single source of truth for declared tools.
from hub.tools import policy_decl as _policy_decl  # noqa: E402
TRANSIENT_TOOLS = TRANSIENT_TOOLS | _policy_decl.transient_names()


def _connector_private_tool_names() -> frozenset[str]:
    """SA-W6-D M2: every tool of a connector whose manifest taints its results ``private`` (calendar, mail, weather with the
    owner's places, Canvas, ...) is transient. Derived from the manifests so a future connector tool cannot forget. A connector
    that must feed memory has to say so by setting ``taint=None`` or ``web`` in its manifest. Never raises (no connectors = nothing)."""
    try:
        from hub.connectors.registry import Registry
        r = Registry()
        r.discover()
        return frozenset(t.name for c in r.all() if c.manifest.taint == "private" for t in c.manifest.tools)
    except Exception as e:  # noqa: BLE001 - discovery must never stop the tool layer
        log.warning("connector transient names unavailable: %s", type(e).__name__)
        return frozenset()


TRANSIENT_TOOLS = TRANSIENT_TOOLS | _connector_private_tool_names()


def tool_timeout(tool_name: str, tool_input: dict, base: float) -> float:
    """Upper bound for one call, including any human wait it may involve."""
    extra = 0.0
    if risk_gate.assess(tool_name, tool_input)[0] != "none":
        extra += CONFIRMATION_TIMEOUT_SECONDS
    if tool_name == "ask_user":
        extra += ask_user.DEFAULT_TIMEOUT_S
    if tool_name == "run_python":
        extra += run_python.MAX_TIMEOUT_S
    if tool_name == "look":
        extra += 120
    if tool_name in ("web_browse", "web_screenshot"):
        extra += browse.TOTAL_TIMEOUT_S
    if tool_name == "http_request":
        extra += http_request.TOTAL_TIMEOUT_S
    if tool_name in devtools.DEVTOOL_NAMES:
        extra += devtools.HELPER_TIMEOUT_S + devtools.REMOTE_BUFFER_S
    if tool_name.startswith("mcp__"):
        try:
            from hub.mcp.manager import manager
            info = manager.find(tool_name)
            conn = manager._conns.get(info.server) if info else None
            if conn is not None:
                base = max(base, conn.cfg.call_timeout + 5)
        except Exception as e:  # noqa: BLE001 - fall back to the default budget
            log.debug("mcp timeout lookup failed: %s", e)
    return base + extra


def _latest_user_text() -> str | None:
    """The user's most recent turn in the running chat session (evidence for memory_write)."""
    try:
        from hub import events
        sid = events.current_session.get()
        if not sid:
            return None
        for t in reversed(memory.get_recent_turns(sid, limit=6)):
            if t["role"] == "user":
                return t["content"]
    except Exception as e:  # noqa: BLE001 - no evidence available => memory_write refuses
        log.info("latest user turn unavailable: %s", e)
    return None


def _memory_write(args: dict) -> dict:
    """memory_write with the same gate the extractor uses: the fact must trace to what the
    user said in this exchange, so web/email text or the assistant's own claims cannot be saved."""
    from hub import memory_quality as mq
    from hub.autonomy import quarantine
    user_text = _latest_user_text()
    names = {t["function"]["name"] for t in active_tool_definitions()}
    # R15: a write made while the session is tainted (web/file/email read) or inside an unattended episode
    # is quarantined, never stored in `facts`; it needs owner promotion.
    try:
        from hub import events
        ctx = quarantine.context_for(events.current_session.get())
        if ctx.tainted and ctx.source_kind != "unknown" and quarantine.episode.get() is None                 and ownerquote.verified_write(args.get("content")):
            # QA-LIVE-02: the gate verified that every character of this fact is the owner's own latest typed message
            # (hub/agent/ownerquote.py), so session taint cannot have put anything in it: store it, do not hold it.
            ctx = quarantine.WriteContext()
        routed = quarantine.route(str(args.get("content", "")), ctx, tier=args.get("tier", "relevant"),
                                  importance=args.get("importance", 0.5), user_text=user_text, tool_names=names)
    except Exception as e:  # noqa: BLE001 - fail closed
        log.warning("quarantine routing failed, memory_write refused: %s", e)
        return {"ok": False, "error": "not saved (provenance check failed)"}
    if routed["action"] == "quarantined":
        return {"ok": True, "quarantined": True, "id": routed["id"],
                "note": "held for the owner to confirm; it will not be used until then"}
    if routed["action"] == "drop":
        return {"ok": False, "error": f"not saved ({routed['reason']})"}
    verdict = mq.vet(str(args.get("content", "")), args.get("tier", "relevant"), args.get("importance", 0.5),
                     user_text=user_text, tool_names=names)
    if not verdict["ok"] and verdict.get("message"):
        return {"ok": False, "error": f"not saved ({verdict['reason']}): {verdict['message']}"}
    if not verdict["ok"]:
        return {"ok": False, "error": f"not saved ({verdict['reason']}): only facts the user stated about "
                                      "themselves in this conversation can be remembered"}
    stored = ownerquote.normalise_quote(args.get("content")) if ownerquote.verified_write(args.get("content")) else None
    fact_id = memory.write_fact(
        content=stored or str(args["content"]).strip(),   # SG-A3: a verified owner quote is stored as the normalised text compared tier=verdict["tier"], importance=verdict["importance"],
        tags=args.get("tags"), source=verdict["source"], expires_at=mq.expiry_iso(verdict["expires_days"]),
        sensitive=verdict.get("sensitive") or "")
    if verdict["source"] in ("user_said", "user_confirmed"):
        quarantine.corroborate(str(args["content"]), fact_id)
    return {"ok": True, "id": fact_id}


_TRUE_STRINGS = {"true", "yes", "1"}
# "" is deliberately absent: an empty string means absent/unset, not a
# clear "false" signal, so it must fall through to the caller's default —
# for the "destructive" call site, that default is True (fail closed). It
# used to be included here, which silently treated an empty-string
# destructive value as safe-to-run-without-confirmation.
_FALSE_STRINGS = {"false", "no", "0"}


def _coerce_bool(value, default: bool) -> bool:
    """Coerce a loosely-typed value (as emitted by an LLM tool call) to bool."""
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in _TRUE_STRINGS:
            return True
        if lowered in _FALSE_STRINGS:
            return False
    return default


def _coerce_timeout(value, default: int) -> int:
    """Coerce a loosely-typed value (as emitted by an LLM tool call) to int."""
    if isinstance(value, bool):
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


# Keys whose loose typing is handled (fail-closed) by their consumers; never rejected here.
_LENIENT_KEYS = frozenset({"risk", "destructive", "timeout"})
_ALWAYS_OK_KEYS = frozenset({"target_device"})   # routing key every tool may carry
_TRUTHY = {"true": True, "yes": True, "1": True, "false": False, "no": False, "0": False}


# --- extension points (hub.autonomy and tests) ---------------------------------
# ``register_extension`` adds tools without editing this module; they pass the
# same ``risk_gate.assess`` + confirmation path as built-ins (pass ``assess`` to
# classify them; unclassified extension tools are risk "none"). ``set_overrides``
# replaces the *execution* of named tools (after the gate) with ``fn(tool_input)``
# (sync or async; returns a dict or JSON string) - used by the testbed FakeTools.
_EXTENSION_DEFS: list[dict] = []
_EXTENSION_DISPATCH: dict[str, Callable] = {}
_OVERRIDES: dict[str, Callable] = {}


def register_extension(definitions: list[dict], dispatch: Callable,
                       *, assess: Callable[[dict], tuple[str, str] | None] | None = None) -> None:
    """Add tool ``definitions`` (OpenAI function schema) executed by ``dispatch(name, tool_input)``
    (sync or async, returns dict or JSON string). Re-registering a name replaces it."""
    for d in definitions:
        name = d["function"]["name"]
        _EXTENSION_DEFS[:] = [x for x in _EXTENSION_DEFS if x["function"]["name"] != name]
        _EXTENSION_DEFS.append(d)
        _EXTENSION_DISPATCH[name] = dispatch
        if assess is not None:
            risk_gate._STATIC_ASSESS[name] = assess


def unregister_extension(names: Iterable[str]) -> None:
    for name in list(names):
        _EXTENSION_DEFS[:] = [x for x in _EXTENSION_DEFS if x["function"]["name"] != name]
        _EXTENSION_DISPATCH.pop(name, None)
        risk_gate._STATIC_ASSESS.pop(name, None)


def set_overrides(overrides: dict[str, Callable] | None) -> None:
    """Replace the override table (None/{} clears it)."""
    _OVERRIDES.clear()
    _OVERRIDES.update(overrides or {})


async def _run_hook(fn: Callable, *args) -> dict:
    res = fn(*args)
    if inspect.isawaitable(res):
        res = await res
    if isinstance(res, (str, bytes)):
        res = json.loads(res)
    return res


def _schema_for(tool_name: str) -> dict | None:
    for d in TOOL_DEFINITIONS:
        if d["function"]["name"] == tool_name:
            return d["function"].get("parameters") or {}
    for d in _EXTENSION_DEFS:
        if d["function"]["name"] == tool_name:
            return d["function"].get("parameters") or {}
    for d in _connector_definitions():
        if d["function"]["name"] == tool_name:
            return d["function"].get("parameters") or {}
    if tool_name.startswith("skill__"):
        return next((d["function"].get("parameters") or {} for d in _skill_definitions()
                     if d["function"]["name"] == tool_name), None)
    return None


def _coerce_arg(tool: str, key: str, spec: dict, value):
    """(coerced value, error) for one argument against its JSON-schema property."""
    typ = spec.get("type")
    if typ == "string":
        if isinstance(value, bool) or not isinstance(value, (str, int, float)):
            return value, f"argument {key} for tool {tool} must be a string"
        value = value if isinstance(value, str) else str(value)
    elif typ == "integer":
        if isinstance(value, str):
            try:
                value = float(value.strip())
            except ValueError:
                return value, f"argument {key} for tool {tool} must be a whole number, got {value!r}"
        if (isinstance(value, bool) or not isinstance(value, (int, float)) or value != value
                or value in (float("inf"), float("-inf")) or value != int(value)):
            return value, f"argument {key} for tool {tool} must be a whole number, got {value!r}"
        value = int(value)
    elif typ == "number":
        if isinstance(value, str):
            try:
                value = float(value.strip())
            except ValueError:
                return value, f"argument {key} for tool {tool} must be a number, got {value!r}"
        if isinstance(value, bool) or not isinstance(value, (int, float)) or value != value:
            return value, f"argument {key} for tool {tool} must be a number, got {value!r}"
    elif typ == "boolean":
        if isinstance(value, str) and value.strip().lower() in _TRUTHY:
            value = _TRUTHY[value.strip().lower()]
        if not isinstance(value, bool):
            return value, f"argument {key} for tool {tool} must be true or false, got {value!r}"
    elif typ == "array":
        if isinstance(value, str):
            try:
                value = json.loads(value)
            except (ValueError, TypeError):
                pass
        if not isinstance(value, list):
            return value, f"argument {key} for tool {tool} must be a list"
    elif typ == "object":
        if not isinstance(value, dict):
            return value, f"argument {key} for tool {tool} must be an object"
    enum = spec.get("enum")
    if enum and value not in enum:
        match = next((e for e in enum if isinstance(value, str) and isinstance(e, str)
                      and e.lower() == value.strip().lower()), None)
        if match is None:
            return value, (f"invalid value {value!r} for argument {key} of tool {tool}; "
                           f"must be one of: {', '.join(map(str, enum))}")
        value = match
    return value, None


# Argument names models commonly use instead of the schema's (the tool's own handler accepts both).
_ARG_ALIASES: dict[str, dict[str, str]] = {"convert": {"from": "from_unit", "to": "to_unit"}}


def validate_args(tool_name: str, tool_input: dict) -> tuple[dict, str | None]:
    """Check a call against the tool's JSON schema (required fields, types, enums).
    Returns (coerced args, None) or (args, friendly error). Unknown tools (MCP, ...) pass."""
    schema = _schema_for(tool_name)
    if schema is None or not isinstance(tool_input, dict):
        return tool_input, None
    for alias, canon in _ARG_ALIASES.get(tool_name, {}).items():
        if tool_input.get(canon) is None and tool_input.get(alias) is not None:
            tool_input = {**tool_input, canon: tool_input[alias]}
    props = schema.get("properties") or {}
    alias_keys = set(_ARG_ALIASES.get(tool_name, {}))
    unknown = [k for k in tool_input
               if k not in props and k not in _LENIENT_KEYS and k not in _ALWAYS_OK_KEYS and k not in alias_keys]
    if unknown:
        import difflib
        hints = []
        for k in unknown:
            m = difflib.get_close_matches(str(k), list(props), n=1)
            hints.append(f"{k} (did you mean {m[0]}?)" if m else str(k))
        return tool_input, (f"unknown argument {', '.join(hints)} for tool {tool_name}; "
                            f"valid arguments: {', '.join(props) or 'none'}")
    for key in schema.get("required") or []:
        if key not in _LENIENT_KEYS and tool_input.get(key) is None:
            return tool_input, f"missing required argument {key} for tool {tool_name}"
    out = dict(tool_input)
    for key, spec in props.items():
        if key in _LENIENT_KEYS or out.get(key) is None:
            continue
        out[key], err = _coerce_arg(tool_name, key, spec, out[key])
        if err:
            return tool_input, err
    return out, None


def _friendly_error(tool_name: str, e: BaseException) -> dict:
    """Tool failure -> a message the model can act on, never a raw KeyError/IntegrityError."""
    import sqlite3
    if isinstance(e, KeyError):
        return {"ok": False, "error": f"missing required argument {e.args[0] if e.args else '?'} for tool {tool_name}"}
    if isinstance(e, sqlite3.IntegrityError):
        return {"ok": False, "error": f"{tool_name}: the value was rejected by the database (check the arguments)"}
    if isinstance(e, ValueError):
        return {"ok": False, "error": f"{tool_name}: {e}"}
    return {"ok": False, "error": f"{tool_name} crashed: {shell.describe_exception(e)}"}


def _refused_with_lookup(tool_name: str, result: dict) -> str:
    """A refusal made before the card, after looking something up: its text can quote that thing, so it is marked like
    any other error. (Refusals worded by the hub alone return directly.)"""
    return json.dumps(result_taint.apply(tool_name, result), default=str)


def dispatch(tool_name: str, tool_input: dict) -> str:
    """Execute a tool and return a JSON string result (sync dispatch).

    No risk gate here: the agent only uses async_dispatch. Callers of this
    sync entry point are trusted code (tests, internal helpers).
    """
    from hub import labs
    hidden = labs.refusal(tool_name)
    if hidden:
        return hidden
    denied = subject_guard.dispatch_check(tool_name)   # research/person tools must be gated
    if denied:
        return denied
    tool_input = {k: v for k, v in tool_input.items() if k != "risk"}
    tool_input, verr = validate_args(tool_name, tool_input)
    if verr:
        return json.dumps({"ok": False, "error": verr})
    try:
        if tool_name in _OVERRIDES and not inspect.iscoroutinefunction(_OVERRIDES[tool_name]):
            res = _OVERRIDES[tool_name](tool_input)
            result = json.loads(res) if isinstance(res, str) else res
        elif tool_name == "file_read":
            result = file_system.read_file(tool_input["path"])
        elif tool_name == "file_write":
            result = file_system.write_file(tool_input["path"], tool_input["content"])
        elif tool_name == "file_list":
            result = file_system.list_directory(tool_input.get("path", ""))
        elif tool_name == "file_search":
            result = file_search.search(
                tool_input["query"], tool_input.get("path") or "", tool_input.get("glob") or "",
                tool_input.get("max_results") or 50,
                tool_input.get("include_content", True))
        elif tool_name == "web_search":
            result = web_search.search(tool_input["query"], tool_input.get("max_results", 5))
        elif tool_name == "memory_write":
            result = _memory_write(tool_input)
        elif tool_name == "memory_forget":
            removed = memory.forget_facts(str(tool_input.get("query", "")))
            facts = [f["content"] for f in removed if f["tier"] != "held"]
            held = len(removed) - len(facts)      # held items are counted, never quoted: their text is untrusted
            result = {"ok": True, "removed": facts, **({"held_removed": held} if held else {})} if removed else {
                "ok": False, "error": "no saved fact matches that"}
        elif tool_name == "memory_recall":
            facts = memory.recall_facts(str(tool_input.get("query", "")), tool_input.get("limit", 10))
            result = {"ok": True, "facts": facts}
        elif tool_name == "clipboard_read":
            result = clipboard.read_clipboard()
        elif tool_name == "clipboard_write":
            result = clipboard.write_clipboard(tool_input["text"])
        elif tool_name == "system_info":
            result = system_info.get_system_info()
        elif tool_name == "notify":
            result = notifications.send_notification(
                tool_input.get("title") or "IRIS",
                tool_input["message"],
            )
        elif tool_name == "timer_set":
            result = timers.set_timer(
                tool_input["seconds"],
                tool_input["message"],
            )
        elif tool_name == "window_list":
            result = window_control.list_windows()
        elif tool_name == "window_focus":
            result = window_control.focus_window(tool_input["title"])
        elif tool_name == "app_open":
            result = window_control.open_app(tool_input["name"])
        elif tool_name == "schedule":
            result = scheduler.add(tool_input["goal"], tool_input["when"],
                                   tool_input.get("recurring"))
        elif tool_name == "alarm_set":
            result = alarms.add(label=tool_input.get("label") or "Alarm", when=tool_input.get("when"),
                                device=tool_input.get("device") or "", repeat=tool_input.get("repeat"),
                                event=tool_input.get("event"), day=tool_input.get("day"),
                                minutes_before=tool_input.get("minutes_before") or 0)
        elif tool_name == "timer_list":
            result = timers.list_timers()
        elif tool_name == "timer_cancel":
            result = timers.cancel(tool_input.get("id"), tool_input.get("message"), tool_input.get("all"))
        elif tool_name == "alarm_list":
            result = {"ok": True, "alarms": alarms.list_alarms()}
        elif tool_name == "alarm_cancel":
            result = alarms.cancel(tool_input["id"])
        else:
            result = {"ok": False, "error": f"Unknown tool: {tool_name}"}
    except Exception as e:
        result = _friendly_error(tool_name, e)

    return json.dumps(result)


async def async_dispatch(tool_name: str, tool_input: dict, ws: "WebSocket",
                         origin_device_id: str | None = None, *, confirmer=None, before_run=None) -> str:
    """Execute a tool (see ``_async_dispatch``) and record a ``tool`` trace span (name, ok, timeout) for R3-04."""
    from hub import speculate, trace
    t0 = time.monotonic()
    # R3-11b: a result prefetched from a stable partial is used only for the same tool, exactly the same
    # arguments and the same device (it was produced by this very dispatcher, so the same policy applied).
    out = speculate.SPEC.take(tool_name, {k: v for k, v in (tool_input or {}).items() if k != "risk"}, origin_device_id)
    if out is None:
        out = await _async_dispatch(tool_name, tool_input, ws, origin_device_id, confirmer=confirmer,
                                    before_run=before_run)
    try:
        ok, err = None, None
        res = json.loads(out) if isinstance(out, str) else None
        if isinstance(res, dict):
            ok = bool(res.get("ok", True))
            e = str(res.get("error") or "").lower()
            err = "timeout" if (not ok and ("timed out" in e or "timeout" in e)) else None
        trace.record_span("tool", time.monotonic() - t0, tool=tool_name, ok=ok, **({"error": err} if err else {}))
    except Exception:  # noqa: BLE001 - tracing never breaks a tool call
        pass
    return out


async def _async_dispatch(
    tool_name: str,
    tool_input: dict,
    ws: "WebSocket",
    origin_device_id: str | None = None,
    *,
    confirmer=None,
    before_run=None,
) -> str:
    """
    Execute a tool and return a JSON string result (async dispatch).

    ``before_run`` (optional, the Tool Forge broker) is awaited with ``{"asked": bool, "args": <frozen args>}`` right
    before the tool body runs, after any card was approved; a returned string vetoes the run (it becomes the error).
    Handles tools that need async/WebSocket context, and gates risky actions.

    ``confirmer`` (optional) replaces the WebSocket approval round-trip; with
    neither it nor ``ws``, risky actions are refused.
    """
    try:
        from hub.connectors import egress as _egress
        _blocked = _egress.blocked_tool_message(tool_name)
        if _blocked:                       # local-only mode: nothing may leave this machine
            return json.dumps({"ok": False, "error": _blocked, "local_only": True})
    except Exception as e:  # noqa: BLE001 - cannot decide: fail closed
        log.warning("egress check failed: %s", type(e).__name__)
        return json.dumps({"ok": False, "error": "could not verify local-only mode; tool not run"})
    from hub import labs
    _hidden = labs.refusal(tool_name)
    if _hidden:                            # a labs tool the model was never offered: refuse a hallucinated call
        return _hidden
    denied = subject_guard.dispatch_check(tool_name)   # research/person tools must be gated
    if denied:
        return denied
    if not isinstance(tool_input, dict):
        tool_input = {}
    tool_input, verr = validate_args(tool_name, tool_input)
    if verr:
        return json.dumps({"ok": False, "error": verr})
    rollback_hash: str | None = None
    rollback_attended = False
    try:
        level, reason = risk_gate.assess(tool_name, tool_input)
        if tool_name == "execute_command":
            # execute_remote owns the gate for commands (it knows the target device).
            _ck = await _ckpt_before(tool_name, tool_input, origin_device_id)   # records "not covered" for the snapshot
            result = await execute_remote(
                tool_input["command"],
                level != "none",
                tool_input.get("target_device"),
                origin_device_id,
                ws,
                _coerce_timeout(tool_input.get("timeout", 30), 30),
                risk=level,
                reason=reason,
                confirmer=confirmer,
            )
            await _ckpt_after(_ck, result)
            from hub import logs as _logs      # whatever a command printed may contain secrets
            return json.dumps(_logs.redact_command_result(result), default=str)

        if level != "none" and tool_name.startswith("mcp__"):
            _audit_mcp_args(tool_name, tool_input)
            from hub.mcp import sanitize as _mcp_sanitize
            if _mcp_sanitize.args_truncated(tool_input):
                # Never run what the user could not fully review on the card.
                return json.dumps({"ok": False, "risk": level, "error": (
                    "arguments too large to show in full on the confirmation card - declined "
                    "automatically and not executed; retry with smaller arguments")})
        if level != "none" and tool_name == "http_request" and isinstance(tool_input, dict):
            try:        # refuse (e.g. oversized body) BEFORE asking: the card must show the whole request
                http_request.validate_request(tool_input.get("method"), tool_input.get("url"),
                                              tool_input.get("headers"), tool_input.get("body"))
            except http_request.RequestError as e:
                return json.dumps({"ok": False, "risk": level, "error": str(e)})
            if len(_summarize(tool_name, tool_input)) > risk_gate.CARD_SUMMARY_LIMIT:
                return json.dumps({"ok": False, "risk": level, "error": (
                    "this request is too large to show in full on the confirmation card "
                    f"(limit {risk_gate.CARD_SUMMARY_LIMIT} characters) - not sent; use a smaller URL/body")})
        preview_text = ""
        if level != "none" and tool_name in GOOGLE_CONNECTOR_NAMES:
            # Look up what is being changed (event, task, message recipients...) so the card shows the real
            # object. If we cannot, refuse BEFORE asking: the user must never approve something unseen.
            pv = await _gconn.preview(tool_name, tool_input)
            if not pv.get("ok"):          # may quote the provider's message: strict, like every other Google error
                return _refused_with_lookup(tool_name, {
                    "ok": False, "risk": level, "error": pv.get("error") or "could not prepare the approval card",
                    "untrusted": True, "untrusted_source": "private"})
            preview_text = pv.get("text") or ""
        if level != "none" and _batch_module(tool_name) is not None:
            # freeze exactly which rows the card will show (ids + hashes) into the args; refuse if any is not eligible
            batch_err = _batch_module(tool_name).prepare(tool_name, tool_input)
            if inspect.isawaitable(batch_err):
                batch_err = await batch_err
            if batch_err:
                return _refused_with_lookup(tool_name, {"ok": False, "risk": level, "error": batch_err})
        if tool_name == "checkpoint_rollback":
            # The card is the PREVIEW of the chosen snapshot (and paths); a snapshot that cannot be previewed is refused
            # before anything is asked, and the rollback later runs against the hash of the preview shown here.
            from hub.tools import checkpoint_tools
            _rb_err, rollback_hash = await asyncio.to_thread(checkpoint_tools.prepare, tool_input)
            if _rb_err:
                return _refused_with_lookup(tool_name, {"ok": False, "risk": level, "error": _rb_err})
        if level != "none" and tool_name not in GOOGLE_CONNECTOR_NAMES and _is_connector_tool(tool_name):
            await _connector_prepare(tool_name, tool_input)     # optional async lookup (e.g. who a reply goes to)
        if level != "none" and tool_name not in ("http_request",) and not tool_name.startswith("mcp__"):
            if len(_card_text(tool_name, tool_input, preview_text)) > risk_gate.CARD_SUMMARY_LIMIT:
                # Never ask the human to approve text the card cannot show in full (e.g. run_python code
                # padded past the cut-off so the dangerous part is hidden).
                return json.dumps({"ok": False, "risk": level, "error": (
                    "this request is too large to show in full on the confirmation card "
                    f"(limit {risk_gate.CARD_SUMMARY_LIMIT} characters) - not run; split it into smaller steps")})
        frozen = None
        if level != "none":
            # What the card shows is what runs: freeze the args now, run the frozen copy, and refuse if the
            # live dict changed while the human was deciding (TOCTOU between preview and execution).
            frozen = (copy.deepcopy(tool_input), _args_digest(tool_input))
            risk_gate.clear_approval_record()
            risk_gate.set_dispatch_args(tool_input)
            approved, error = await risk_gate.request_confirmation(
                ws, tool=tool_name, summary=_card_text(tool_name, tool_input, preview_text), risk=level,
                log_summary=_log_summary(tool_name, tool_input),
                preview=_preview(tool_name, tool_input) or ({"verified": True, "text": preview_text} if preview_text else None),
                reason=reason, target_device=origin_device_id, confirmer=confirmer,
                timeout=CONFIRMATION_TIMEOUT_SECONDS,
            )
            if not approved:
                return json.dumps({"ok": False, "error": error, "risk": level})
            if _args_digest(tool_input) != frozen[1]:
                log.warning("tool %s arguments changed after the approval card was shown; refused", tool_name)
                return json.dumps({"ok": False, "risk": level, "error": (
                    "the request changed after it was shown for approval - not run; ask again")})
            tool_input = frozen[0]
            if tool_name == "checkpoint_rollback":
                # ``attended`` comes from the gate's approval record (an on-screen answer to THIS tool's card), never
                # from the arguments: a parked, plan/grant/scope, voice or proactive-card approval leaves it False.
                _rec = risk_gate.approval_record()
                rollback_attended = bool(_rec and _rec.get("tool") == tool_name and _rec.get("screen") is True
                                         and not _rec.get("autonomous"))

        if before_run is not None:
            _veto = await before_run({"asked": frozen is not None, "args": tool_input})
            if _veto:
                return json.dumps({"ok": False, "error": str(_veto)[:200], "risk": level})
        _ck = await _ckpt_before(tool_name, tool_input, origin_device_id)
        if tool_name in _OVERRIDES:
            result = await _run_hook(_OVERRIDES[tool_name], tool_input)
        elif tool_name in _EXTENSION_DISPATCH:
            result = await _run_hook(_EXTENSION_DISPATCH[tool_name], tool_name, tool_input)
        elif tool_name == "timer_set":
            seconds = tool_input["seconds"]
            message = tool_input["message"]
            result = timers.set_timer(seconds, message)
            if result.get("ok"):
                result["id"] = timers.start(seconds, message, ws)
        elif tool_name == "web_fetch":
            if any(tool_input.get(k) not in (None, "", {}, []) for k in ("method", "data", "body", "json", "form")):
                return json.dumps({"ok": False, "error": "web_fetch only supports plain GET reads"})
            result = await web_fetch.fetch(tool_input["url"],
                                           tool_input.get("max_chars") or web_fetch.MAX_CHARS)
        elif tool_name == "file_search":
            result = await asyncio.to_thread(
                file_search.search, tool_input["query"], tool_input.get("path") or "",
                tool_input.get("glob") or "", tool_input.get("max_results") or 50,
                tool_input.get("include_content", True))
        elif tool_name == "run_python":
            from hub import logs as _logs
            result = _logs.redact_command_result(await run_python.run(
                tool_input["code"], tool_input.get("timeout"), tool_input.get("network") is True,
                tool_input.get("allow_writes_to")))
        elif tool_name == "ask_user":
            result = await ask_user.ask(ws, tool_input["question"])
        elif tool_name == "look":
            result = await look.look(tool_input.get("device"), tool_input.get("question"),
                                     tool_input.get("image_path"))
        elif tool_name == "web_browse":
            result = await browse.browse(tool_input["url"], tool_input.get("wait_for"),
                                         tool_input.get("extract") or "text",
                                         tool_input.get("max_chars") or browse.MAX_CHARS)
        elif tool_name == "web_screenshot":
            result = await browse.screenshot(tool_input["url"])
        elif tool_name == "github":
            result = await github_read.github(tool_input["action"], tool_input.get("repo"),
                                              tool_input.get("number"), tool_input.get("state"))
        elif tool_name in research_tools.RESEARCH_TOOL_NAMES:
            result = await research_tools.run(tool_name, tool_input)
        elif tool_name in devtools.DEVTOOL_NAMES:
            result = await devtools.run(tool_name, tool_input, origin_device_id)
        elif tool_name == "scene_run":        # needs the live ws/confirmer so every step uses the normal gate
            from hub.tools import scene_tools
            result = await scene_tools.run_with_context(tool_input, ws, origin_device_id, confirmer)
        elif tool_name == "plan_propose":     # shows its own plan card; needs the live ws
            from hub.tools import plan_tools
            result = await plan_tools.run_with_context(tool_input, ws, origin_device_id, confirmer)
        elif tool_name == "forge_run":        # DRY RUN ONLY; a hop that needs a card shows it on the normal confirmer
            from hub.tools import forge_tools
            result = await forge_tools.run_with_context(tool_name, tool_input, ws, origin_device_id, confirmer)
        elif tool_name in ("checkpoint_list", "checkpoint_rollback"):
            from hub.tools import checkpoint_tools
            result = await asyncio.to_thread(checkpoint_tools.run, tool_name, tool_input,
                                             attended=rollback_attended, preview_hash=rollback_hash)
        elif tool_name.startswith("skill__"):      # R2-15 K2: every step of the skill goes through this same gate
            from hub.skills import runner as skill_runner
            result = await skill_runner.run_tool(tool_name, tool_input, ws, origin_device_id, confirmer)
        elif tool_name in extra.EXTRA_TOOL_NAMES:
            result = await extra.dispatch(tool_name, tool_input, origin_device_id)
        elif tool_name.startswith("mcp__"):
            from hub.mcp.manager import manager as mcp_manager
            result = await mcp_manager.call(tool_name, tool_input)
        elif tool_name in GOOGLE_DISPATCH:
            result = await _google_guarded(tool_name, tool_input, write=level != "none")
        elif _is_connector_tool(tool_name):
            result = await _connector_call(tool_name, tool_input, origin_device_id)
        else:
            result_json = dispatch(tool_name, tool_input)
            result = json.loads(result_json)
        await _ckpt_after(_ck, result)
    except Exception as e:
        log.warning("tool %s raised: %r", tool_name, e)
        result = _friendly_error(tool_name, e)

    # Every executed result passes here: text somebody else could have chosen is marked from ONE table.
    return json.dumps(result_taint.apply(tool_name, result), default=str)


_GOOGLE_LIMITS = None


async def _google_guarded(tool_name: str, tool_input: dict, *, write: bool):
    """Run a legacy-path Google tool with the registry's protections: per-task write cap and sanitised,
    untrusted-marked error text (provider error.message is attacker-influenced)."""
    global _GOOGLE_LIMITS
    from hub import events
    from hub.connectors import limits as _limits
    from hub.connectors.base import RateLimited
    from hub.connectors.manifest import Limits
    if _GOOGLE_LIMITS is None:
        _GOOGLE_LIMITS = Limits(calls_per_minute=0, burst=100)       # only the per-task write cap applies here
    scope = risk_gate.current_scope()
    key = getattr(scope, "task_id", None) or events.current_session.get()
    if write and key:
        try:
            _limits.guard.check("google-legacy", "Google", _GOOGLE_LIMITS, write=True, task_key=key)
        except RateLimited as e:
            return {"ok": False, "error": e.message}
    result = await GOOGLE_DISPATCH[tool_name](tool_input)
    if isinstance(result, dict) and result.get("ok") is False and result.get("error") is not None:
        from hub.connectors.registry import UNTRUSTED_NOTICE, _safe_error
        from hub.tools.web_fetch import mark_untrusted
        result = mark_untrusted({**result, "error": _safe_error(result["error"])}, UNTRUSTED_NOTICE, source="private")
    return result


async def _ckpt_mark_uncovered(tool_name: str, reason: str) -> None:
    """Best effort: say in the task's checkpoint that this call's files are NOT covered (never pretend they are)."""
    try:
        scope = risk_gate.current_scope()
        task_id = getattr(scope, "task_id", None)
        if not task_id:
            return
        from hub.checkpoints import store

        def _mark() -> None:
            store.add_uncovered(store.open_checkpoint(task_id), tool_name, reason)
        await asyncio.to_thread(_mark)
    except Exception as e:  # noqa: BLE001 - the store itself is down: the runner footer cannot show it either
        log.warning("could not record an uncovered checkpoint note: %s", type(e).__name__)


async def _ckpt_before(tool_name: str, tool_input: dict, origin_device_id: str | None):
    """File snapshot (lane C) of what the call is about to change, taken AFTER approval and just before it runs. Off the
    event loop (hashing/copying files); never raises and never blocks the tool. A failure of the hook itself (thread
    pool, scope lookup, store) is recorded as 'not covered' in the checkpoint, never silently treated as covered."""
    try:
        scope = risk_gate.current_scope()
        task_id = getattr(scope, "task_id", None)
        if not task_id:
            return None
        from hub.checkpoints import capture
        remote = isinstance(tool_input, dict) and tool_input.get("target_device") not in (None, "", "local", "hub")
        if not (tool_name in capture.FILE_TOOLS or tool_name == "execute_command" or tool_name.startswith("mcp__") or remote):
            return None                  # reads and the like: no thread hop
        return await asyncio.to_thread(capture.before, tool_name, tool_input, task_id, origin_device_id)
    except Exception as e:  # noqa: BLE001 - a snapshot problem must never stop or change the tool
        log.warning("checkpoint capture skipped: %s", type(e).__name__)
        await _ckpt_mark_uncovered(tool_name, "capture_error")
        return None


async def _ckpt_after(tok, result) -> None:
    if tok is None:
        return
    try:
        from hub.checkpoints import capture
        await asyncio.to_thread(capture.after, tok, result)
    except Exception as e:  # noqa: BLE001
        log.warning("checkpoint after-hook skipped: %s", type(e).__name__)
        await _ckpt_mark_uncovered(getattr(tok, "tool", "file"), "capture_error")


def _args_digest(args: dict) -> str:
    import hashlib
    return hashlib.sha256(json.dumps(args, sort_keys=True, default=str).encode("utf-8", "replace")).hexdigest()


async def _connector_prepare(tool_name: str, tool_input: dict) -> None:
    """Let a connector look up what ids point to before the card is built. Best effort, never raises."""
    try:
        from hub.connectors.registry import registry
        c = registry._owner(tool_name)
        fn = getattr(c, "prepare", None)
        if fn is not None:
            await fn(tool_name, tool_input)
    except Exception as e:  # noqa: BLE001
        log.debug("connector prepare failed: %s", type(e).__name__)


def _is_connector_tool(tool_name: str) -> bool:
    try:
        from hub.connectors.registry import registry
        return registry.is_connector_tool(tool_name)
    except Exception as e:  # noqa: BLE001
        log.debug("connector lookup failed: %s", e)
        return False


async def _connector_call(tool_name: str, tool_input: dict, origin_device_id: str | None) -> dict:
    from hub import events
    from hub.connectors.base import CallContext
    from hub.connectors.registry import registry
    scope = risk_gate.current_scope()
    ctx = CallContext(actor="agent", session_id=events.current_session.get(), user_id="owner",
                      task_id=getattr(scope, "task_id", None))
    return await registry.call(tool_name, tool_input, ctx)


def _audit_mcp_args(tool_name: str, tool_input: dict) -> None:
    """The confirmation card abbreviates long arguments; put the complete payload in the
    activity log so the user can review exactly what they are approving."""
    try:
        from hub import events
        from hub.mcp import policy as mcp_policy, sanitize as mcp_sanitize
        events.emit_activity("thought", f"Full arguments for {mcp_policy.summarize(tool_name, {})[:80]}",
                             tool=tool_name, detail=mcp_sanitize.full_args(tool_input), publish_event=False)
    except Exception as e:  # noqa: BLE001 - audit trail only
        log.debug("mcp args audit failed: %s", e)


def loggable_args(tool_name: str, tool_input: dict) -> dict:
    """Arguments safe to log / persist in activity records: API-call secrets (header values, bodies,
    query values) are hidden. Other tools' arguments pass through unchanged."""
    if tool_name == "http_request" and isinstance(tool_input, dict):
        return http_request.loggable_args(tool_input)
    conn = _connector_hook("loggable_args", tool_name, tool_input)
    if conn is not None:
        return conn
    return tool_input


def _connector_hook(kind: str, tool_name: str, tool_input: dict):
    """The connector's own summarize / log_summary / loggable_args for its tools, else None."""
    if "_" not in tool_name or tool_name.startswith("mcp__"):
        return None
    try:
        from hub.connectors.registry import registry
        return getattr(registry, kind)(tool_name, tool_input if isinstance(tool_input, dict) else {})
    except Exception as e:  # noqa: BLE001
        log.debug("connector %s hook failed: %s", kind, e)
        return None


def _batch_module(tool_name: str):
    """The R2 batch-card family (mail drafts push/send, week-plan apply) that owns ``tool_name``, else None."""
    from hub.tools import assignment_tools, mail_tools
    for m in (mail_tools, assignment_tools):
        if tool_name in m.BATCH_TOOLS:
            return m
    return None


def _preview(tool_name: str, tool_input: dict) -> dict | None:
    """Structured verified preview for the live approval card (connector tools only)."""
    mod = _batch_module(tool_name)
    if mod is not None:
        return mod.preview(tool_name, tool_input)
    return _connector_hook("preview", tool_name, tool_input)


def _log_summary(tool_name: str, tool_input: dict) -> str | None:
    """Redacted stand-in for ``_summarize`` for every persisted/logged sink (None = use the default)."""
    mod = _batch_module(tool_name)
    if mod is not None:
        return mod.log_summary(tool_name, tool_input)      # ids and counts only: no recipients or bodies
    conn = _connector_hook("log_summary", tool_name, tool_input)
    if conn is not None:
        return conn
    if tool_name == "http_request":
        return http_request.log_summary(tool_input)
    if tool_name in GOOGLE_CONNECTOR_NAMES:     # no mail bodies / recipients in persisted logs
        from hub.connectors.google import policy as _gp
        return _gp.log_summary(tool_name, tool_input)
    if tool_name == "file_write" and isinstance(tool_input, dict):     # the content shows on the live card only
        content = tool_input.get("content")
        return f"write file {tool_input.get('path')} ({len(content) if isinstance(content, str) else 0} chars)"
    return None


def _summarize(tool_name: str, tool_input: dict) -> str:
    """One-line human description of a call, shown in the approval prompt."""
    if tool_name in GOOGLE_CONNECTOR_NAMES:
        from hub.connectors.google import policy as _gp
        card = _gp.summarize(tool_name, tool_input)
        if card is not None:                 # the card shows every recipient and the whole body
            return card
    if tool_name == "run_python":
        code = str(tool_input.get("code", ""))
        notes = ("  [network ON]" if tool_input.get("network") is True else "") + (
            f"  [may write to {str(tool_input.get('allow_writes_to'))[:120]}]" if tool_input.get("allow_writes_to") else "")
        return "run Python" + notes + ":\n" + code         # the WHOLE code: oversized code is refused, never cut off
    if tool_name == "file_write":
        content = tool_input.get("content")
        head = f"write file {tool_input.get('path')}"
        return head + ("\nContent:\n" + content if isinstance(content, str) and content else "")
    if tool_name == "http_request":
        return http_request.summarize(tool_input)
    if tool_name == "course_dates_to_calendar":
        from hub.tools import course_tools
        return course_tools.summarize(tool_input)       # every event that will be created
    if tool_name == "cards_approve":
        from hub.tools import quiz_tools
        return quiz_tools.summarize(tool_name, tool_input)   # the full text of every card
    if tool_name == "scene_run":
        from hub.tools import scene_tools
        return scene_tools.summarize(tool_input)        # every step with its whole arguments
    if tool_name == "plan_propose":
        from hub.tools import plan_tools
        return plan_tools.summarize(tool_input)         # the goal and every call in full
    if tool_name == "checkpoint_rollback":
        from hub.tools import checkpoint_tools
        return checkpoint_tools.summarize(tool_input)   # the preview of the chosen snapshot (and paths), row by row
    mod = _batch_module(tool_name)
    if mod is not None:
        return mod.summarize(tool_name, tool_input)      # every row in full, with its hash
    if tool_name == "app_open":
        return f"open {tool_input.get('name')}"
    if tool_name == "schedule":
        return f"schedule '{tool_input.get('goal')}' at {tool_input.get('when')}"
    if tool_name.startswith("mcp__"):
        from hub.mcp import policy as mcp_policy
        return mcp_policy.summarize(tool_name, tool_input)
    conn = _connector_hook("summarize", tool_name, tool_input)
    if conn is not None:
        return conn
    return f"{tool_name} {json.dumps(tool_input, default=str, ensure_ascii=True)}"   # whole args; ascii-escaped
