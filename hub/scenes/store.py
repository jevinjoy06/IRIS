"""Scene storage (hub DB table ``scenes``) and save-time validation.

* A model (``scene_draft_from_text``) can only create or replace a DRAFT. ``approve`` is an owner action (the
  Scenes view / ``/api/scenes/{name}/approve``); editing an active scene sends it back to draft.
* Steps are validated when saved: the tool must exist, must not be a scene tool or ``ask_user``, the arguments must
  pass the tool's schema, and a model-supplied ``risk`` is refused (the gate assesses risk itself).
* ``steps_hash`` / ``ran_hash`` track whether the owner has seen this exact list run before: the first run after
  any change is previewed in full on a confirmation card (see ``hub.scenes.runner`` and ``risk._STATIC_ASSESS``).
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
import sqlite3
import time

from hub import memory

log = logging.getLogger("iris.scenes")

MAX_STEPS = 12
MAX_ARGS_CHARS = 2000
MAX_NAME = 40
FORBIDDEN_TOOLS = frozenset({"ask_user", "scene_run", "scene_draft_from_text", "scene_list"})

_SCHEMA = """CREATE TABLE IF NOT EXISTS scenes (
    id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL UNIQUE, title TEXT NOT NULL, phrase TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'draft', steps TEXT NOT NULL, steps_hash TEXT NOT NULL, ran_hash TEXT,
    created REAL NOT NULL, updated REAL NOT NULL, last_run REAL, last_status TEXT)"""


class SceneError(ValueError):
    """A refused scene operation; the message is safe to show the owner."""


def _conn() -> sqlite3.Connection:
    c = memory._connect()
    c.execute(_SCHEMA)
    return c


def normalize(text: object) -> str:
    """Lower-case, punctuation-free, single-spaced: the key for names and spoken phrases."""
    t = re.sub(r"[^\w\s]", " ", str(text or "").lower().replace("_", " "))
    return " ".join(t.split())


def known_tools() -> frozenset[str]:
    from hub.tools import registry
    names = {t["function"]["name"] for t in registry.TOOL_DEFINITIONS}
    try:
        names |= {t["function"]["name"] for t in registry._connector_definitions()}
    except Exception as e:  # noqa: BLE001 - connectors are optional
        log.debug("connector tool names unavailable: %s", e)
    return frozenset(names)


def validate_steps(steps: object, tools: frozenset[str] | None = None) -> list[dict]:
    """The cleaned steps, or SceneError. Rejects unknown tools at save time."""
    if not isinstance(steps, list) or not steps:
        raise SceneError("a scene needs at least one step")
    if len(steps) > MAX_STEPS:
        raise SceneError(f"a scene can have at most {MAX_STEPS} steps")
    from hub.tools import registry
    tools = known_tools() if tools is None else tools
    clean = []
    for i, st in enumerate(steps, 1):
        if not isinstance(st, dict) or set(st) - {"tool", "args"}:
            raise SceneError(f"step {i}: each step is {{tool, args}}")
        tool, args = st.get("tool"), st.get("args", {})
        if not isinstance(tool, str) or tool not in tools:
            raise SceneError(f"step {i}: unknown tool {str(tool)[:40]!r}")
        if tool in FORBIDDEN_TOOLS or tool.startswith("scene_"):
            raise SceneError(f"step {i}: {tool} cannot be used inside a scene")
        if not isinstance(args, dict):
            raise SceneError(f"step {i}: args must be an object")
        if "risk" in args:
            raise SceneError(f"step {i}: do not set 'risk'; the safety gate decides what needs confirming")
        if len(json.dumps(args, default=str)) > MAX_ARGS_CHARS:
            raise SceneError(f"step {i}: arguments are too large")
        args, err = registry.validate_args(tool, dict(args))
        if err:
            raise SceneError(f"step {i}: {err}")
        clean.append({"tool": tool, "args": args})
    return clean


def _hash(steps: list[dict]) -> str:
    return hashlib.sha256(json.dumps(steps, sort_keys=True, default=str).encode()).hexdigest()


def _row(r: sqlite3.Row | None) -> dict | None:
    if r is None:
        return None
    d = dict(r)
    d["steps"] = json.loads(d["steps"])
    d["needs_review"] = d["steps_hash"] != d["ran_hash"]
    return d


def get(name: object) -> dict | None:
    key = normalize(name)
    if not key:
        return None
    with _conn() as c:
        return _row(c.execute("SELECT * FROM scenes WHERE name=?", (key,)).fetchone())


def list_scenes(status: str | None = None) -> list[dict]:
    with _conn() as c:
        rows = c.execute("SELECT * FROM scenes" + (" WHERE status=?" if status else "") + " ORDER BY name",
                         (status,) if status else ()).fetchall()
    return [_row(r) for r in rows]


def save_draft(name: object, steps: object, phrase: object = None, *, tools: frozenset[str] | None = None) -> dict:
    """Create or replace a scene as a DRAFT (an existing active scene goes back to draft until re-approved)."""
    key = normalize(name)
    if not key or len(key) > MAX_NAME:
        raise SceneError(f"give the scene a short name (up to {MAX_NAME} characters)")
    spoken = normalize(phrase) or key
    clean = validate_steps(steps, tools)
    now = time.time()
    with _conn() as c:
        clash = c.execute("SELECT name FROM scenes WHERE phrase=? AND name<>?", (spoken, key)).fetchone()
        if clash:
            raise SceneError(f"the phrase {spoken!r} already triggers the scene {clash['name']!r}")
        if c.execute("SELECT 1 FROM scenes WHERE name=?", (key,)).fetchone():
            c.execute("UPDATE scenes SET title=?, phrase=?, status='draft', steps=?, steps_hash=?, updated=? "
                      "WHERE name=?", (str(name).strip()[:MAX_NAME], spoken, json.dumps(clean), _hash(clean), now, key))
        else:
            c.execute("INSERT INTO scenes (name, title, phrase, status, steps, steps_hash, created, updated) "
                      "VALUES (?,?,?,?,?,?,?,?)",
                      (key, str(name).strip()[:MAX_NAME], spoken, "draft", json.dumps(clean), _hash(clean), now, now))
    return get(key)


def approve(name: object) -> dict:
    """Owner action: activate a draft (re-validating its steps first)."""
    s = get(name)
    if s is None:
        raise SceneError("no such scene")
    validate_steps(s["steps"])
    with _conn() as c:
        c.execute("UPDATE scenes SET status='active', updated=? WHERE name=?", (time.time(), s["name"]))
    return get(s["name"])


def delete(name: object) -> bool:
    with _conn() as c:
        return c.execute("DELETE FROM scenes WHERE name=?", (normalize(name),)).rowcount > 0


def match_phrase(text: object) -> dict | None:
    """The ACTIVE scene whose spoken phrase equals ``text`` exactly (after normalizing). For the fast path: no
    model involved, so a stray sentence can never trigger a scene. Drafts never match."""
    key = normalize(text)
    if not key:
        return None
    with _conn() as c:
        return _row(c.execute("SELECT * FROM scenes WHERE phrase=? AND status='active'", (key,)).fetchone())


def mark_ran(name: object, ok: bool, now: float | None = None) -> None:
    with _conn() as c:
        c.execute("UPDATE scenes SET last_run=?, last_status=?, ran_hash=steps_hash WHERE name=?",
                  (time.time() if now is None else now, "ok" if ok else "failed", normalize(name)))


def assess_run(args: dict) -> tuple[str, str] | None:
    """Risk of ``scene_run`` itself, for hub.agent.risk: the first run of a scene (or of a changed one) asks, with
    the full step list on the card. Any doubt (unknown scene, store error) asks too."""
    try:
        s = get(args.get("name"))
    except Exception as e:  # noqa: BLE001 - fail closed
        log.warning("scene lookup failed: %s", type(e).__name__)
        return "destructive", "could not check this scene; review it before it runs"
    if s is None or s["needs_review"]:
        return "destructive", "first run of this scene (or its steps changed): review every step"
    return None
