"""What IRIS can actually do right now, derived from the live tool registry.

The model used to answer "what can you do" from imagination (reminders, "PC
settings", calendars that were never connected). ``capabilities_summary`` builds
the answer from registered tools and the Google connection state, so the prompt
can tell the model to quote it instead of inventing.
"""
from __future__ import annotations

import logging

log = logging.getLogger("iris.capabilities")

GOOGLE_SETUP_HINT = ("calendar and email need Google connected: open Connections and connect Google")

# (tools that enable it - any one is enough, plain-words phrase). Order = spoken order.
_GROUPS: list[tuple[frozenset[str], str]] = [
    (frozenset({"file_read", "file_list", "file_search", "file_write"}),
     "find, read and write files (including searching inside documents)"),
    (frozenset({"file_move", "file_copy", "file_rename", "file_delete", "zip_create", "zip_extract",
                "file_hash", "disk_usage", "find_duplicates"}),
     "move, copy, zip and delete files (deleting asks), check folder sizes, find duplicates"),
    (frozenset({"process_list", "process_stop", "network_info", "battery_info", "power_action", "set_setting",
                "screenshot_save"}),
     "see what uses CPU/memory, network and battery, stop programs or sleep (both ask), dark mode, screenshots"),
    (frozenset({"http_request"}), "call web APIs (writes ask)"),
    (frozenset({"docs_write", "pdf_text", "git_local"}),
     "write Word/Excel docs, read PDFs, check a git repo"),
    (frozenset({"app_open", "window_list", "window_focus"}), "open apps and switch windows"),
    (frozenset({"execute_command", "run_python"}), "run commands and Python on this PC and connected devices"),
    (frozenset({"web_fetch"}), "read web pages"),
    (frozenset({"memory_write", "memory_recall", "memory_forget"}), "remember things you tell me about yourself, and forget them on request"),
    (frozenset({"timer_set", "timer_cancel", "timer_list", "schedule", "alarm_set"}), "timers, alarms and scheduled tasks"),
    (frozenset({"system_info"}), "report CPU, memory, disk and GPU stats"),
    (frozenset({"clipboard_read", "clipboard_write", "notify"}), "use the clipboard and send notifications"),
    (frozenset({"look"}), "look at the screen"),
    (frozenset({"media_control", "volume"}), "control music playback and volume"),
    (frozenset({"open_url", "window_action", "lock_screen"}),
     "open links in the browser, manage windows and lock the screen (closing and locking ask)"),
    (frozenset({"web_browse", "web_screenshot"}), "read JavaScript-heavy web pages"),
    (frozenset({"calculate", "convert", "date_math", "timezone_convert", "math_cas"}),
     "exact math (including symbolic calculus and algebra), unit, date and time-zone conversions"),
    (frozenset({"github"}), "check GitHub pull requests, issues and CI runs (read-only)"),
]


def _active() -> tuple[set[str], bool]:
    from hub.tools import registry
    names = {t["function"]["name"] for t in registry.active_tool_definitions()}
    google = bool(registry.GOOGLE_TOOL_NAMES & names)
    return names, google


_GOOGLE_SEND_TOOLS = frozenset({"gmail_send", "gmail_reply"})
_GOOGLE_LEGACY = frozenset({"calendar_agenda", "email_unread", "email_search"})
# (tools - any one enables it, phrase). Google connector tools (hub/connectors/google/tools.py).
_GOOGLE_GROUPS: list[tuple[frozenset[str], str]] = [
    (frozenset({"gcal_create_event", "gcal_update_event", "gcal_delete_event"}),
     "create, change and delete Google Calendar events (always asks first; inviting people is a strict approval)"),
    (frozenset({"gcal_respond_invite"}), "answer calendar invitations (asks first)"),
    (frozenset({"gcal_find_free_time"}), "find free time in your calendar"),
    (frozenset({"gtasks_list", "gtasks_create"}), "manage Google Tasks (adding, changing and deleting ask first)"),
    (frozenset({"gmail_create_draft"}), "save email drafts (never sent without you)"),
    (frozenset({"gmail_send", "gmail_reply"}),
     "send or reply to email only after you approve the exact recipients and text"),
    (frozenset({"gmail_modify", "gmail_trash"}), "archive, label and trash mail (asks first)"),
    (frozenset({"gdrive_search", "gdrive_read"}), "search and read your Google Drive and Docs"),
    (frozenset({"gdrive_create_doc", "gdrive_append_doc", "gdrive_upload", "gdrive_share"}),
     "create Docs, upload small files and share files (asks first; sharing shows who gets access)"),
    (frozenset({"gcontacts_search"}), "look up a person in your Google Contacts (search only, no export)"),
]


def google_phrases(names: set[str]) -> list[str]:
    """Plain-words Google abilities for the tools that are really available right now."""
    out: list[str] = []
    legacy = _GOOGLE_LEGACY & names
    writes = any(tools & names for tools, _ in _GOOGLE_GROUPS[:2] + _GOOGLE_GROUPS[4:7])
    if legacy or {"gcal_search_events", "gmail_search", "gmail_read"} & names:
        out.append("read your Google calendar and Gmail" + ("" if writes else " (read-only: it cannot send mail or create events)"))
    out.extend(phrase for tools, phrase in _GOOGLE_GROUPS if tools & names)
    return out


def capability_phrases(names: set[str]) -> list[str]:
    return [phrase for tools, phrase in _GROUPS if tools & names]


def capabilities_summary(tool_names: set[str] | None = None, google_connected: bool | None = None) -> str:
    """Compact plain-words capability list. Arguments exist for tests; by default the
    live registry and Google state are used."""
    try:
        if tool_names is None or google_connected is None:
            live_names, live_google = _active()
            tool_names = live_names if tool_names is None else tool_names
            google_connected = live_google if google_connected is None else google_connected
    except Exception as e:  # noqa: BLE001 - prompt building must never fail on this
        log.warning("capabilities probe failed: %s", e)
        return ""
    phrases = capability_phrases(tool_names)
    from hub.agent import webneed
    if webneed.available(tool_names):
        phrases.insert(3 if len(phrases) >= 3 else len(phrases), "look things up on the live web (web search)")
    if google_connected:
        phrases.extend(google_phrases(tool_names))
    lines = ["## What you can actually do (this is the COMPLETE list; when asked what you can do or "
             "whether you can do something, answer from it and never claim anything outside it). "
             "When asked what you can do, name just the three or four biggest things in one or two short sentences.",
             "- " + "; ".join(phrases) + "."]
    lines.append(webneed.status_line(tool_names))
    if not google_connected:
        lines.append("- Google is NOT connected, so you have no calendar or email access. Do NOT mention "
                     "them when listing what you can do. When boss asks about his calendar or email, say it "
                     "isn't hooked up yet (Google isn't connected) and offer to walk him through it. No commands "
                     "or file names unless he asks how.")
    try:
        from hub.mcp.manager import manager as _mcp
        mcp_lines = _mcp.summary_lines()
    except Exception as e:  # noqa: BLE001 - optional bridge
        log.debug("mcp summary unavailable: %s", e)
        mcp_lines = []
    if mcp_lines:
        lines.append("- Extra tools from external MCP servers (named mcp__server__tool; they may ask boss "
                     "to confirm): " + "; ".join(mcp_lines) + ".")
    try:
        from hub.connectors.registry import registry as _connectors
        conn_lines = _connectors.summary_lines()
        from hub.connectors import egress as _egress
        local_only = _egress.local_only()
    except Exception as e:  # noqa: BLE001 - optional
        log.debug("connector summary unavailable: %s", e)
        conn_lines, local_only = [], False
    if conn_lines:
        lines.append("- Connected accounts (their tools are named <provider>_<verb>; changes ask boss first): "
                     + "; ".join("connected: " + c for c in conn_lines) + ".")
    if local_only:
        lines.append("- Local-only mode is ON: nothing leaves this machine, so web search/fetch and all cloud "
                     "accounts are unavailable. Say so if asked for them.")
    can_send = bool(_GOOGLE_SEND_TOOLS & tool_names)
    lines.append("- You cannot: " + ("" if can_send else "send email or messages, ") +
                 "make purchases, or set a reminder other than through a timer, an alarm or a scheduled task."
                 + (" You can send email only through the Gmail tools, and every send asks boss first." if can_send else ""))
    return "\n".join(lines)
