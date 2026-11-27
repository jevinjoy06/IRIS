"""``live_view`` and ``live_cams_list``: open a public live stream in IRIS's own in-app player (view only).

The hub only picks a catalog entry and tells the owner's client to play it (a ``live_view`` signal on the event bus).
The hub never contacts the provider, never fetches or samples the video, and no model ever sees a frame
(hub/livecams, docs/LIVE-VIEW.md). User-triggered only: a call with no origin device (scheduled, proactive,
autonomous) is refused. Egress class: cloud (the viewer, not the hub, contacts the provider), so local-only mode refuses.
"""
from __future__ import annotations

import logging

from hub import events, livecams

log = logging.getLogger("iris.livecams")

ACTIONS = ("open", "add", "close", "next", "prev")
TOOL_DEFINITIONS = [
    {"type": "function", "function": {
        "name": "live_view",
        "description": "Show a PUBLIC live camera/stream in IRIS's own in-app viewer (view only). Use for 'show me Times "
                       "Square', 'pull up the ISS live feed', 'live cams in New York'. action: open (default), add (add "
                       "another tile to the wall), close, next, prev. IRIS never records or analyzes the stream and cannot "
                       "describe what is on it; user-requested only.",
        "parameters": {"type": "object", "properties": {
            "query": {"type": "string", "description": "Place, name or tag, e.g. 'times square', 'iss', 'penguins'"},
            "action": {"type": "string", "enum": list(ACTIONS)}},
            "required": []}}},
    {"type": "function", "function": {
        "name": "live_cams_list",
        "description": "List the public live streams that can be opened in the viewer (names and places); use list_feeds for the ones IRIS can analyse. Use for 'show me a penguin cam'. Names and places, optionally filtered by a word like a "
                       "city or topic. Read-only.",
        "parameters": {"type": "object", "properties": {
            "filter": {"type": "string", "description": "Optional place/name/tag filter"}}, "required": []}}},
]
LIVE_TOOL_NAMES = frozenset({"live_view", "live_cams_list"})


def _brief(e: dict) -> dict:
    return {"id": e["id"], "name": e["name"], "place": e["place"], "region": e["region"], "provider": e["provider"]}


def _local_only() -> bool:
    from hub.connectors import egress
    return egress.local_only()


async def run(name: str, args: dict, origin_device_id: str | None = None) -> dict:
    args = args if isinstance(args, dict) else {}
    if name == "live_cams_list":
        flt = args.get("filter")
        ents = livecams.list_entries(flt if isinstance(flt, str) else "")
        return {"ok": True, "count": len(ents), "cams": [_brief(e) for e in ents[:50]]}
    if name != "live_view":
        return {"ok": False, "error": f"unknown live tool {name}"}
    if not origin_device_id:
        return {"ok": False, "error": "Live view is only opened when you ask for it: a scheduled, proactive or "
                                      "autonomous task cannot start one."}
    action = args.get("action") or "open"
    if action not in ACTIONS:
        return {"ok": False, "error": f"action must be one of {', '.join(ACTIONS)}"}
    if action in ("close", "next", "prev"):
        events.publish("signals", {"type": "live_view", "action": action, "device": origin_device_id})
        return {"ok": True, "action": action}
    from hub.connectors import egress
    if _local_only():
        return {"ok": False, "error": egress.LOCAL_ONLY_MESSAGE}
    query = args.get("query")
    if not isinstance(query, str) or not query.strip():
        return {"ok": False, "error": "say which place or camera to show (try live_cams_list)"}
    found = livecams.match(query)
    if not found:
        return {"ok": False, "error": f"no live stream matches {query.strip()[:60]!r}; use live_cams_list to see what is available"}
    best = found[0]
    livecams.record_open(best["id"])
    events.publish("signals", {"type": "live_view", "action": action, "device": origin_device_id,
                               "entry": livecams.public_fields(best)})
    return {"ok": True, "action": action, "opened": _brief(best), "others": [_brief(e) for e in found[1:4]],
            "note": "Playing in the IRIS viewer. IRIS cannot see or describe the stream."}
