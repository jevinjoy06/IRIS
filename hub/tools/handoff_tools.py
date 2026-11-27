"""R2-01 tools: ``handoff_to(device, include)`` and ``handoff_status`` (H1).

``handoff_to`` only records an offer for the owner's other device; nothing moves until that device accepts (the
accept card is the owner's confirmation, wired in H2). Egress: local (the owner's own devices over the hub).
"""
from __future__ import annotations

import logging

from hub import devices, handoff

log = logging.getLogger("iris.handoff")

TOOL_DEFINITIONS = [
    {"type": "function", "function": {
        "name": "handoff_to",
        "description": "Offer to continue what the user is doing on another of THEIR devices ('continue on my laptop'). "
                       "Include links (http/https), files under Documents/Downloads/Desktop (max 25 MB) and app names. "
                       "The other device shows an offer the user must accept; nothing opens until then.",
        "parameters": {"type": "object", "properties": {
            "device": {"type": "string", "description": "Target device id or name from the connected devices list"},
            "include": {"type": "array", "items": {"type": "string"}, "description":
                        "Items: 'https://...' link, a file path, or 'app:Notepad'. Up to 8."}},
            "required": ["device", "include"]}}},
    {"type": "function", "function": {
        "name": "handoff_status",
        "description": "Status of a handoff offer (pending / accepted / declined / expired), or the recent offers.",
        "parameters": {"type": "object", "properties": {
            "id": {"type": "string", "description": "Offer id; omit to list the latest"}}, "required": []}}},
]
HANDOFF_TOOL_NAMES = frozenset(d["function"]["name"] for d in TOOL_DEFINITIONS)


def _resolve(ref):
    return devices.resolve_device(ref)


RESOLVE = _resolve      # tests swap this for a fake resolver


def _public(offer: dict) -> dict:
    """What the model sees: file entries keep name/size/hash but not the full local path."""
    arts = [{k: v for k, v in a.items() if not (a["kind"] == "file" and k == "value")} for a in offer["artifacts"]]
    return {**offer, "artifacts": arts}


def _to(a: dict, origin: str | None) -> dict:
    if not origin:
        return {"ok": False, "error": "cannot tell which device this request came from"}
    target, err = RESOLVE(a.get("device"))
    if err or not target:
        return {"ok": False, "error": err or "unknown device"}
    inc = a.get("include")
    if not isinstance(inc, list):
        return {"ok": False, "error": "include must be a list of links, files or app names"}
    try:
        o = handoff.create_offer(origin, target, inc)
    except handoff.HandoffError as e:
        return {"ok": False, "error": str(e)}
    from hub import handoff_ws
    handoff_ws.schedule_offer(o)      # push the offer card to the other device (no-op outside the event loop)
    return {"ok": True, **_public(o), "note": "offer sent; the other device must accept it"}


def _status(a: dict) -> dict:
    oid = a.get("id")
    if oid:
        o = handoff.get(str(oid))
        return {"ok": True, "offer": _public(o)} if o else {"ok": False, "error": "no such handoff"}
    return {"ok": True, "offers": [_public(o) for o in handoff.recent(10)]}


def run(name: str, args: dict, origin_device_id: str | None = None) -> dict:
    a = args if isinstance(args, dict) else {}
    try:
        if name == "handoff_to":
            return _to(a, origin_device_id)
        if name == "handoff_status":
            return _status(a)
    except handoff.HandoffError as e:
        return {"ok": False, "error": str(e)}
    return {"ok": False, "error": f"unknown tool: {name}"}
