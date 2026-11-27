"""Risk policy for MCP tools (called from hub/agent/risk.py and registry.py).

Fail closed: an MCP tool needs confirmation unless the live registry knows it AND
the user marked it ``readonly`` in hub/mcp.json. Anything unknown, offline,
denied, or any error while deciding => gated.
"""
from __future__ import annotations

import logging

from hub.mcp import sanitize

log = logging.getLogger("iris.mcp")

GATED_RISK = "outbound"   # "sends/does something via an outside service"


def is_mcp_tool(name: object) -> bool:
    return isinstance(name, str) and name.startswith("mcp__")


def _find(name: str):
    try:
        from hub.mcp.manager import manager
        return manager.find(name)
    except Exception as e:  # noqa: BLE001 - any doubt means gated
        log.debug("mcp lookup failed for %s: %s", name, e)
        return None


def is_readonly(name: str) -> bool:
    info = _find(name)
    return bool(info and info.readonly and not info.blocked)


def assess(name: str, args: dict) -> tuple[str, str]:
    """(risk, reason) for an MCP tool call."""
    info = _find(name)
    if info and info.readonly and not info.blocked:
        return "none", ""
    who = f"{info.server} / {info.raw_name}" if info else "unregistered tool"
    reason = f"third-party MCP tool ({who}) - runs only with your approval"
    if sanitize.args_truncated(args):
        reason += "; some arguments are too long to show in full - review them in the activity log first"
    return GATED_RISK, reason


def call_taint_source(name: str) -> str | None:
    """'private' when merely CALLING this tool means untrusted third-party text (its
    description, schema) already shaped the model's choice: any tool of an untrusted
    server, and any tool we do not recognise. None for trusted-readonly allow-listed tools."""
    info = _find(name)
    return None if info is not None and info.source != "private" else "private"


def summarize(name: str, args: dict) -> str:
    """Confirmation-card text: server + tool + sanitized args."""
    info = _find(name)
    # Server and tool names come from the config / the server's own registry entry,
    # never from the model's arguments.
    if info:
        head = f"MCP {sanitize.clean_text(info.server, 32)} > {sanitize.clean_text(info.raw_name, 64)}"
    else:
        head = "MCP (unregistered tool)"
    a = sanitize.args_summary(args)
    return f"{head}({a})" if a else f"{head}()"
