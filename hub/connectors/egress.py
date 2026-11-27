"""Data egress: which things send data off this machine, and the switches that stop them.

* ``connectors_enabled()``: global kill switch (setting ``connectors_enabled``, env ``IRIS_CONNECTORS=0``).
* ``local_only()``: LOCAL-ONLY MODE (setting ``local_only_mode``, env ``IRIS_LOCAL_ONLY=1``). Disables every
  cloud connector, the built-in cloud tools (Google calendar/mail, GitHub) and all web egress
  (web_search, web_fetch, web_browse, web_screenshot, http_request).
Everything here fails closed on a doubt it can detect and never raises.
"""
from __future__ import annotations

import logging
import os

from hub.connectors.manifest import Manifest

log = logging.getLogger("iris.connectors.egress")

# Egress class of EVERY built-in tool (hub/tools/registry.py TOOL_DEFINITIONS + the Google tools):
#   local         never sends data off this machine on its own
#   cloud         talks to an outside service (web, Google, GitHub)
#   network-opens hands a URL to the user's browser / OS (open_url)
# Local-only mode is DEFAULT-DENY: a tool runs only when its class is ``local``. A tool that is missing from
# this table (a new built-in, a remote MCP tool, anything unknown) counts as cloud and is blocked.
# tests/test_connectors_core.py fails when a registered built-in tool has no entry here.
# Known limit: execute_command / run_python are ``local`` (IRIS itself sends nothing) but a command the user
# approves can reach the network; those stay behind their confirmation cards.
BUILTIN_EGRESS: dict[str, str] = {
    **{t: "local" for t in (
        "app_open", "ask_user", "battery_info", "calculate", "math_cas", "clipboard_read", "clipboard_write", "convert",
        "date_math", "disk_usage", "docs_write", "execute_command", "file_copy", "file_delete", "file_hash",
        "file_list", "file_move", "file_read", "file_rename", "file_search", "file_write", "find_duplicates",
        "git_local", "lock_screen", "look", "media_control", "memory_forget", "memory_recall", "memory_write",
        "network_info", "notify", "pdf_text", "power_action", "process_list", "process_stop", "run_python",
        "schedule", "alarm_set", "alarm_list", "alarm_cancel", "timer_list", "timer_cancel", "screenshot_save", "set_setting", "system_info", "timer_set", "timezone_convert", "volume", "watch_process",
        "plan_propose", "checkpoint_list", "checkpoint_rollback",   # lane P3 / C4: local plan card, local snapshot store
        "watch_add", "watch_list", "watch_remove",   # register/list/remove only; the hub/watch checker enforces egress itself
        "window_action", "window_focus", "window_list", "zip_create", "zip_extract",
        "explain_action",   # R16: reads the local journal/audit log only
        # goal loop (R08, F-INV-1): in-memory episode collector / local goal-state change; neither contacts anything
        "goal_checkpoint", "goal_control",
        # study (NF-01/03/04): local DB, vault and device only
        "course_info", "course_add_syllabus", "course_save_syllabus", "study_start", "study_stop", "study_report",
        "cards_import", "cards_draft", "cards_review", "cards_approve", "quiz_start", "quiz_step", "quiz_stop",
        # scenes (NF-08): local store; each step is egress-checked on its own when it is dispatched
        "scene_draft_from_text", "scene_list", "scene_run",
        # handoff (R2-01): offers between the owner's own devices over the hub
        "handoff_to", "handoff_status",
        # lecture summary (R2-04): local fast model over the owner's own notes
        "lecture_summarize",
        # quick capture (R2-02): vault by default; each cloud step is a connector call checked on its own
        "capture", "capture_list",
        # mail drafts (R2-03 M2): the local draft store
        "mail_draft_create", "mail_drafts_list", "mail_draft_discard",
        # assignments (R2-05 A2): the local assignment store
        "assignments_list", "assignment_update",
        # what am I looking at (R2-07 L2): the vision model runs on the hub; the frame lives in RAM only
        "screen_explain",
        # machine health (R2-09 D2): read-only probes on the owner's own device
        "machine_health")},
    **{t: "cloud" for t in (
        "web_search", "web_fetch", "web_browse", "web_screenshot", "http_request", "github",
        "calendar_agenda", "email_unread", "email_search",
        "course_dates_to_calendar",   # creates Google Calendar events
        "research_topic", "research_self",
        "mail_draft_reply", "mail_drafts_push", "mail_batch_send",   # R2-03 M2: read the inbox / write Gmail
        "plan_week", "plan_week_apply")},                            # R2-05 A2: read free/busy, write calendar events   # gated public-source research (hub/research/engine.py)
    "open_url": "network-opens",
    # live view: the viewer (the client), not the hub, contacts the provider; the list is a local catalog read
    "live_view": "cloud", "live_cams_list": "local",
    # live ingest: the HUB fetches frames from the provider (cloud); the catalog list is local. watch_feed is cloud as a
    # whole (local-only mode also ends every running watch).
    "list_feeds": "local", "snapshot_feed": "cloud", "describe_feed": "cloud", "watch_feed": "cloud",
}
# Kept for callers that want the groups.
WEB_EGRESS_TOOLS = frozenset({"web_search", "web_fetch", "web_browse", "web_screenshot", "http_request"})
LEGACY_CLOUD_TOOLS = frozenset({"calendar_agenda", "email_unread", "email_search", "github"})

LOCAL_ONLY_MESSAGE = ("Blocked by local-only mode: IRIS will not send anything off this machine. "
                      "Turn it off in Settings > Connectors (or unset IRIS_LOCAL_ONLY) to use this.")


def _env_flag(name: str) -> bool | None:
    v = os.environ.get(name)
    if v is None or v == "":
        return None
    return v.strip().lower() in ("1", "true", "yes", "on")


def _setting(key: str, default: bool) -> bool:
    try:
        from hub import settings
        return bool(settings.get(key))
    except Exception as e:  # noqa: BLE001 - settings unavailable: use the safe default
        log.debug("setting %s unreadable: %s", key, e)
        return default


# Google connector tools (hub/connectors/google/policy.py): every one talks to googleapis.com.
from hub.connectors.google.policy import ALL_TOOLS as _GOOGLE_TOOLS  # noqa: E402

BUILTIN_EGRESS.update({t: "cloud" for t in _GOOGLE_TOOLS})


# City conditions connector (hub/connectors/city): public TxDOT / NWS / Code Maroon / transit-schedule reads.
# Declared here too so local-only mode blocks them even if the connector registry is unavailable.
# tests/test_connector_city.py pins this set to the connector's manifest tools.
CONNECTOR_CLOUD_TOOLS = frozenset({"city_conditions", "city_weather", "city_next_bus", "weather_now", "weather_forecast"})


def connectors_enabled() -> bool:
    env = _env_flag("IRIS_CONNECTORS")
    if env is False:
        return False
    return _setting("connectors_enabled", True)


# --- staging egress lock (ENV-06) -------------------------------------------------------------------------
# ``IRIS_EGRESS_ALLOW`` is a comma list of hosts the process may contact ("127.0.0.1,localhost"). Unset means
# unrestricted EXCEPT in the staging runtime, which defaults to loopback only (fail closed: staging must never
# reach a real account or API even if its .env lost the line). ``*`` lifts the lock explicitly.
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


class EgressBlocked(RuntimeError):
    """An outbound request was refused by the egress lock. The message names the host, never a secret."""


def egress_allow() -> frozenset[str] | None:
    """The allowed host set, or None when egress is unrestricted."""
    raw = os.environ.get("IRIS_EGRESS_ALLOW")
    if raw is None or not raw.strip():
        try:
            from hub import paths
            return LOOPBACK_HOSTS if paths.is_staging() else None
        except Exception:  # noqa: BLE001 - doubt: unrestricted would be the unsafe answer only in staging
            return None
    hosts = frozenset(h.strip().lower() for h in raw.split(",") if h.strip())
    return None if "*" in hosts else hosts


def egress_locked() -> bool:
    return egress_allow() is not None


def host_allowed(url: str) -> bool:
    allow = egress_allow()
    if allow is None:
        return True
    from urllib.parse import urlparse
    try:
        host = (urlparse(url).hostname or "").lower()
    except ValueError:
        return False
    return bool(host) and host in allow


def check_url(url: str) -> None:
    """Raise EgressBlocked unless ``url`` may be contacted under the current lock. Call before every outbound request."""
    if not host_allowed(url):
        from urllib.parse import urlparse
        try:
            host = urlparse(url).hostname or "?"
        except ValueError:
            host = "?"
        raise EgressBlocked(f"egress to {host} is blocked: IRIS_EGRESS_ALLOW does not list it (staging is loopback only)")


def local_only() -> bool:
    if _env_flag("IRIS_LOCAL_ONLY"):
        return True
    if egress_locked():     # a locked-down process may only use local tools and connectors
        return True
    return _setting("local_only_mode", False)


def egress_class(tool: str) -> str:
    """local | cloud | network-opens for any tool name. Unknown / unclassified => cloud (default-deny)."""
    if not isinstance(tool, str):
        return "cloud"
    cls = BUILTIN_EGRESS.get(tool)
    if cls is not None:
        return cls
    if tool in CONNECTOR_CLOUD_TOOLS:
        return "cloud"
    try:
        from hub.forge import is_forge_name
        if is_forge_name(tool):      # Tool Forge (any spelling): cloud until the bridge (F3-a) supplies the manifest egress (doubt = cloud)
            return "cloud"
        if tool.startswith("skill__"):      # R2-15 K2: the approved manifest's declared egress (doubt = cloud)
            from hub.skills import runner as skill_runner
            return skill_runner.egress_of(tool)
        if tool.startswith("mcp__"):
            from hub.mcp.manager import manager
            info = manager.find(tool)
            conn = manager._conns.get(info.server) if info else None
            ok = conn is not None and conn.cfg.transport == "stdio" and conn.cfg.egress == "local"
            return "local" if ok else "cloud"
        from hub.connectors.registry import registry
        m = registry.manifest_for_tool(tool)
        if m is not None:
            return "cloud" if m.is_cloud else "local"
        # W0-a: a family's declared class, consulted after the built-in table and the connector manifests
        from hub.tools import policy_decl
        decl = policy_decl.get(tool)
        if decl is not None and decl.egress in ("local", "cloud", "network-opens"):
            return decl.egress
    except Exception as e:  # noqa: BLE001 - doubt means cloud
        log.debug("egress class lookup failed for %s: %s", tool, e)
    return "cloud"


def blocked_tool_message(tool: str) -> str | None:
    """THE single local-only gate (called first in async_dispatch and when listing tools): a refusal message
    unless the tool is classified ``local``. None when the mode is off or the tool is local."""
    if not local_only():
        return None
    if egress_class(tool) == "local":
        return None
    return f"{tool} is unavailable. {LOCAL_ONLY_MESSAGE}"


def cloud_blocked(m: Manifest) -> str | None:
    """Why this connector may not run right now because of egress policy, or None."""
    if m.is_cloud and local_only():
        return LOCAL_ONLY_MESSAGE
    return None


def disclosure(m: Manifest) -> str:
    """The sentence shown on the Connect screen and the connector card."""
    if not m.is_cloud:
        return "Stays on this machine. " + (m.egress.disclosure or "")
    return f"Sends to {m.provider}: {m.egress.disclosure} The model itself runs locally."


def effective_egress(manifests) -> dict:
    """What can leave the machine right now (for doctor and /api/connectors)."""
    lo = local_only()
    return {
        "local_only": lo,
        "connectors_enabled": connectors_enabled(),
        "web_tools": [] if lo else sorted(WEB_EGRESS_TOOLS),
        "cloud_connectors": [] if lo else [m.id for m in manifests if m.is_cloud],
    }
