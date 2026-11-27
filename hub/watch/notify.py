"""Notifying the owner of a change through the attention router.

Only the owner-visible label and deterministic numbers go into the nudge (title/body/speech). Page text never does:
the client fetches the excerpt over REST and renders it fenced. The bus event carries counts and a fixed taint.
"""
from __future__ import annotations

import logging

from hub import events
from hub.autonomy import attention

log = logging.getLogger("iris.watch")

_VALUE = {"interrupt": "high", "card": "med", "digest": "low"}


def counts_line(kind: str, added: int, removed: int, number: float | None = None, cond_type: str = "") -> str:
    if number is not None and cond_type.startswith("number_"):
        return f"price now {number:g}"
    if kind == "feed":
        return f"{added} new posts"
    if kind == "folder":
        return f"{added} new or changed files, {removed} removed" if removed else f"{added} new files"
    if added == 0 and removed == 0:
        return "changed"
    return f"{added} lines added, {removed} removed"


def taint_of(kind: str) -> str:
    """Decided by kind, never from content: every watched source is third-party data."""
    return "low"


def notify_change(w: dict, change_id: int, added: int, removed: int, number: float | None = None) -> attention.Route | None:
    cond_type = (w.get("condition") or {}).get("type", "")
    line = counts_line(w["kind"], added, removed, number, cond_type)
    tainted = w.get("created_taint", "none") != "none"
    tier = w.get("notify") or "card"
    n = attention.Nudge(
        title=f"Changed: {w['label']}", body=line, kind="watch", key=f"watch:{w['id']}", tier=tier,
        value=_VALUE.get(tier, "med"), tainted=tainted, source="watch",
        speech="" if tainted else f"Your watch on {w['label']} changed", why="a watch you set up found a change")
    route = None
    try:
        route = attention.submit(n)
    except Exception:  # noqa: BLE001 - a notification failure must not lose the recorded change
        log.warning("watch nudge failed for %s", w["id"], exc_info=True)
    events.publish("signals", {"kind": "watch.changed", "watch_id": w["id"], "watch_kind": w["kind"],
                               "change_id": change_id, "counts": {"added": added, "removed": removed},
                               "taint": taint_of(w["kind"])})
    events.publish("activity", {"kind": "watch_changed", "id": w["id"], "watch_kind": w["kind"],
                                "display": w["target_display"], "counts": {"added": added, "removed": removed}})
    return route


def notify_state(verb: str, w: dict) -> None:
    """watch_error / watch_paused: label-only card plus an activity-topic event."""
    try:
        attention.submit(attention.Nudge(
            title=f"Watch {verb}: {w['label']}", body="check the Watches list", kind="watch", key=f"watch-{verb}:{w['id']}",
            tier="card", value="med", severity="warn", tainted=True, source="watch"))
    except Exception:  # noqa: BLE001
        log.warning("watch state nudge failed for %s", w["id"], exc_info=True)
    events.publish("activity", {"kind": f"watch_{verb}", "id": w["id"], "watch_kind": w["kind"],
                                "display": w["target_display"]})
