"""W6-19: built-in skill library (``hub/skills/library/<name>.json``).

Library skills are ordinary R2-15 manifests shipped with IRIS, and they get NO trust from being shipped:

* They appear in ``loader.scan()`` as ``pending`` until the owner approves the exact SHA-256 in the Skills screen
  (one-time approval, same pin table, same ``confirm_name``). Editing a library file puts it back to pending.
* Steps may only use the curated ``ALLOWED_TOOLS`` below (existing tools, every one still gated as usual at run
  time); a tool outside it, a path root, an outbound/spend tool or anything beyond the manifest schema makes the
  file ``invalid`` (refused, never offered, never approvable).
* IRIS may OFFER them (``offers()``); nothing here approves, enables or runs anything.
"""
from __future__ import annotations

import logging
from pathlib import Path

log = logging.getLogger("iris.skills")

LIBRARY_DIR = Path(__file__).resolve().parent / "library"
MAX_LIBRARY = 30
# Existing tools only (cross-checked against tests/fixtures/tool_inventory_golden.json). No send/post/pay tools:
# nothing here is outbound or spend, and writers (notes_*, habit_log, bookmark_save, study_start, timers) keep the
# gate the risk table already gives them.
ALLOWED_TOOLS = frozenset({
    "canvas_upcoming", "calendar_conflicts", "calendar_agenda", "study_start", "study_report", "timer_set",
    "alarm_set", "contact_card", "mail_thread_summary", "bookmark_save", "web_fetch", "recipe_find",
    "notes_create", "notes_append", "notes_daily_append", "notes_search", "notes_read", "habit_log",
    "habit_status", "todo_all",
})
_REFUSED_RISK = ("outbound", "spend")


def library_dir() -> Path:
    return LIBRARY_DIR


def extra_checks(manifest: dict) -> None:
    """Library-only rules on top of ``manifest.validate``; raises ManifestError."""
    from hub.agent import risk
    from hub.skills import manifest as mf
    if manifest["permissions"]["paths"]:
        raise mf.ManifestError("library skills cannot declare file folders")
    for i, st in enumerate(manifest["steps"], 1):
        if st["tool"] not in ALLOWED_TOOLS:
            raise mf.ManifestError(f"step {i}: {st['tool']} is not allowed in a built-in skill")
        try:
            level = str(risk.assess(st["tool"], {})[0])
        except Exception as e:  # noqa: BLE001 - cannot classify: refuse (fail closed)
            raise mf.ManifestError(f"step {i}: could not classify {st['tool']} ({type(e).__name__})") from None
        if level in _REFUSED_RISK:
            raise mf.ManifestError(f"step {i}: {st['tool']} sends or spends and cannot be a built-in skill step")


def entries(root: Path | None = None) -> list[tuple[str, Path]]:
    """(skill name, file) for each plain ``*.json`` directly in the library folder. Never raises."""
    from hub.skills import loader
    base = Path(root) if root else LIBRARY_DIR
    try:
        if not base.is_dir() or loader._is_link(base):
            return []
        files = sorted(p for p in base.iterdir() if p.suffix == ".json" and not p.name.startswith((".", "_"))
                       and p.is_file() and not loader._is_link(p))
    except OSError as e:
        log.warning("skill library unreadable: %s", type(e).__name__)
        return []
    return [(p.stem, p) for p in files[:MAX_LIBRARY]]


def offers(**kw) -> list[dict]:
    """Library skills that are valid but not yet approved, for IRIS to suggest in conversation.

    Each row: name, title, description, phrases, permissions (plain words), ask (a sentence IRIS can say). Approval
    is never done here or by any tool: the owner approves in the Skills screen (REST, admin, typed name)."""
    from hub.skills import loader, manifest as mf
    out = []
    for s in loader.scan(**kw):
        if s.get("source") != "library" or s["status"] != "pending" or not s["manifest"]:
            continue
        m = s["manifest"]
        out.append({"name": s["name"], "title": m["title"], "description": m["description"], "phrases": m["phrases"],
                    "permissions": mf.describe_permissions(m),
                    "ask": f"Want me to set up {m['title'].lower()}? {m['description']} It needs your one-time "
                           f"approval in the Skills screen first."})
    return out
