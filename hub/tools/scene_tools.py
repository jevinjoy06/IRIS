"""NF-08 scene tools: ``scene_draft_from_text`` (draft only), ``scene_list``, ``scene_run``.

The model can only DRAFT a scene; the owner approves it in the Scenes view. ``scene_run`` runs an approved scene
step by step through the normal gate (see hub/scenes/runner.py). Egress class: local (each step is checked on its
own, so local-only mode still blocks a cloud step). Dispatched with the live ws/confirmer from registry.async_dispatch;
the plain ``run`` below (no ws, no confirmer) is the unattended, read-only-only path.
"""
from __future__ import annotations

import json

from hub.scenes import runner, store

TOOL_DEFINITIONS = [
    {"type": "function", "function": {
        "name": "scene_draft_from_text",
        "description": "Save a DRAFT routine ('lab mode', 'good night') the user described: a name and an ordered list of "
                       "steps, each an existing tool with its arguments. It does nothing until the user approves it in the "
                       "Scenes view. Never claim a drafted scene is active.",
        "parameters": {"type": "object", "properties": {
            "name": {"type": "string", "description": "Short scene name, e.g. 'lab mode'"},
            "steps": {"type": "array", "description": "Ordered steps, each {tool, args}",
                      "items": {"type": "object"}},
            "phrase": {"type": "string", "description": "Exact words that trigger it (default: the name)"},
        }, "required": ["name", "steps"]}}},
    {"type": "function", "function": {
        "name": "scene_list",
        "description": "List the user's saved scenes (routines) and whether each is active or still a draft.",
        "parameters": {"type": "object", "properties": {}, "required": []}}},
    {"type": "function", "function": {
        "name": "scene_run",
        "description": "Run one of the user's approved scenes by name ('lab mode'). Each step goes through the normal "
                       "safety checks; risky steps ask the user first. Stops at the first step that fails.",
        "parameters": {"type": "object", "properties": {
            "name": {"type": "string", "description": "The scene name"},
        }, "required": ["name"]}}},
]
SCENE_TOOL_NAMES = frozenset(d["function"]["name"] for d in TOOL_DEFINITIONS)


def summarize(args: dict) -> str:
    """Full text for the approval card: every step with its whole arguments (what is shown is what runs)."""
    s = store.get(args.get("name"))
    if s is None:
        return f"run scene {str(args.get('name'))[:40]!r} (not found)"
    lines = [f"run scene '{s['title']}' ({len(s['steps'])} steps):"]
    for i, st in enumerate(s["steps"], 1):
        lines.append(f"{i}. {st['tool']} {json.dumps(st['args'], ensure_ascii=True, default=str)}")
    return "\n".join(lines)


def _draft(args: dict) -> dict:
    try:
        s = store.save_draft(args.get("name"), args.get("steps"), args.get("phrase"))
    except store.SceneError as e:
        return {"ok": False, "error": str(e)}
    return {"ok": True, "status": "draft", "name": s["name"], "steps": len(s["steps"]),
            "note": "Draft saved. It will not run until the user approves it in the Scenes view."}


def _list() -> dict:
    return {"ok": True, "scenes": [{"name": s["name"], "status": s["status"], "phrase": s["phrase"],
                                    "steps": [st["tool"] for st in s["steps"]]} for s in store.list_scenes()]}


async def run_with_context(args: dict, ws=None, device: str | None = None, confirmer=None) -> dict:
    return await runner.run_scene(args.get("name"), ws=ws, confirmer=confirmer, device=device)


async def run(name: str, args: dict, origin_device_id: str | None = None) -> dict:
    if name == "scene_draft_from_text":
        return _draft(args)
    if name == "scene_list":
        return _list()
    if name == "scene_run":                       # no ws / confirmer here: unattended, read-only steps only
        return await runner.run_scene(args.get("name"), device=origin_device_id, unattended=True)
    return {"ok": False, "error": f"unknown tool: {name}"}
