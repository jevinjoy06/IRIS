"""R16 tool: ``explain_action(ref)``, read-only. Answers "why did you do that?" about an autonomous action from the
journal / approvals / grants / audit log (see ``hub.autonomy.explain``). The text is assembled only from allow-listed
tokens, so hostile tool arguments recorded in the journal cannot come back through this tool. No egress, no writes."""
from __future__ import annotations

from hub.autonomy import explain

TOOL_DEFINITIONS = [
    {"type": "function", "function": {
        "name": "explain_action",
        "description": "Explain why IRIS took an autonomous action: what it did, what started it, what allowed it, "
                       "and whether it can be undone. ref: 'last' (default), 'journal:<id>', 'audit:<seq>' or a nudge id.",
        "parameters": {"type": "object", "properties": {
            "ref": {"type": "string", "description": "'last', 'journal:12', 'audit:340' or a nudge id"}},
            "required": []}}},
]
AUTONOMY_TOOL_NAMES = frozenset(d["function"]["name"] for d in TOOL_DEFINITIONS)


def run(name: str, args: dict, origin_device_id: str | None = None) -> dict:
    if name != "explain_action":
        return {"ok": False, "error": f"unknown tool: {name}"}
    ref = args.get("ref") if isinstance(args, dict) else None
    out = explain.explain(ref if isinstance(ref, str) and ref.strip() else "last", device=origin_device_id)
    return {"ok": out["ok"], "text": out["text"], "ref": out["ref"], "facts": out["facts"]}
