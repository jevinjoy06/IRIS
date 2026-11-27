"""R2-02 Q2 tools: ``capture`` (jot a note/task/event from a line of words) and ``capture_list``.

Shared core ``capture_text`` is also what ``POST /api/capture`` uses. Routing goes through ``registry.async_dispatch``
with no websocket and no confirmer, so the normal risk gate applies: a capture only ever creates things the gate lets
through unasked (vault line, task, event WITHOUT attendees); anything it would have to ask about is refused and the
row stays as ``failed`` with the text kept. Local-only mode keeps every capture in the vault.
"""
from __future__ import annotations

import json
import logging

from hub.capture import parse as cparse
from hub.capture import route, store

log = logging.getLogger("iris.capture")

TOOL_DEFINITIONS = [
    {"type": "function", "function": {
        "name": "capture",
        "description": "Quick-capture one thing the user said ('remind me to email Sam Friday 3pm', 'idea: ...'). "
                       "Sorts it into a note, task or event, files it (notes Inbox, Google Tasks or Microsoft To Do, "
                       "or a calendar event without guests) and returns where it went. Undoable from the Inbox.",
        "parameters": {"type": "object", "properties": {
            "text": {"type": "string", "description": "The user's words, as they said them (max 1000 chars)"}},
            "required": ["text"]}}},
    {"type": "function", "function": {
        "name": "capture_list",
        "description": "Recent quick captures and whether each was filed, failed or undone. Use for 'what did I capture today' or when a capture seems to have gone missing.",
        "parameters": {"type": "object", "properties": {
            "limit": {"type": "integer", "description": "How many (default 10, max 50)"}}, "required": []}}},
]
CAPTURE_TOOL_NAMES = frozenset(d["function"]["name"] for d in TOOL_DEFINITIONS)


def available_providers() -> set[str]:
    """Which task/calendar accounts are signed in. Never raises; a doubt means 'not available'."""
    out: set[str] = set()
    try:
        from hub.connectors.google.account import get_default_account
        if get_default_account().is_connected():
            out.add("google")
    except Exception as e:  # noqa: BLE001 - optional connector
        log.debug("google availability check failed: %s", type(e).__name__)
    try:
        from hub.connectors.registry import registry
        if registry.usable("microsoft"):
            out.add("microsoft")
    except Exception as e:  # noqa: BLE001 - optional connector
        log.debug("microsoft availability check failed: %s", type(e).__name__)
    return out


def make_call(origin: str | None = None):
    async def call(tool: str, args: dict) -> dict:
        from hub.tools import registry
        raw = await registry.async_dispatch(tool, args, None, origin)   # no ws/confirmer: risky actions refused
        try:
            res = json.loads(raw)
        except ValueError:
            return {"ok": False, "error": "unreadable tool result"}
        return res if isinstance(res, dict) else {"ok": False, "error": "unexpected tool result"}
    return call


def public(row: dict | None) -> dict | None:
    if row is None:
        return None
    return {k: row.get(k) for k in ("id", "created", "text", "kind", "title", "due", "all_day", "status", "target",
                                    "error", "source")}


async def capture_text(text: str, source: str = "typed", *, origin: str | None = None, call=None, available=None,
                       fallback=None) -> dict:
    """Parse, store and route one capture. Returns the public row. Raises ValueError on empty text."""
    parsed = cparse.parse(text, fallback=fallback)
    row = store.add(text, parsed, source)
    avail = available_providers() if available is None else available
    row = await route.route(row["id"], call=call or make_call(origin), available=avail)
    return public(row)


async def undo_capture(capture_id: int, *, origin: str | None = None, call=None) -> dict:
    return public(await route.undo(capture_id, call=call or make_call(origin)))


async def run(name: str, args: dict, origin_device_id: str | None = None) -> dict:
    a = args if isinstance(args, dict) else {}
    try:
        if name == "capture":
            text = a.get("text")
            if not isinstance(text, str) or not text.strip():
                return {"ok": False, "error": "text is required"}
            row = await capture_text(text, "tool", origin=origin_device_id)
            return {"ok": row["status"] == "routed", "capture": row}
        if name == "capture_list":
            try:
                limit = int(a.get("limit") or 10)
            except (TypeError, ValueError):
                limit = 10
            return {"ok": True, "captures": [public(r) for r in store.list_recent(min(max(limit, 1), 50))]}
    except (ValueError, route.RouteError) as e:
        return {"ok": False, "error": str(e)}
    return {"ok": False, "error": f"unknown tool: {name}"}
