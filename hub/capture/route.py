"""Route a stored capture to its home, and undo it.

Targets: ``vault`` (Inbox note, always available, local), ``google_tasks`` (gtasks_create), ``ms_todo``
(ms_todo_create), ``google_event`` (gcal_create_event) and ``ms_event`` (ms_cal_create, never with attendees).

* ``call(tool, args) -> dict`` is injected. Production wiring (Q2) sends it through ``registry.async_dispatch`` so the
  normal risk gate, taint and audit apply; this module never imports a connector.
* Local-only mode keeps everything in the vault: a cloud target is never chosen (and never called) while it is on.
* An event is only ever created WITHOUT attendees. A capture that names an email address stays in the vault, because
  inviting someone is an outbound message with its own confirm gate and is not a quick capture.
* The vault write is a single line ending ``^cap<id>`` (an Obsidian block id), which is how undo finds it again.
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta
from typing import Awaitable, Callable, Iterable

from hub.capture import store
from hub.connectors import egress
from hub.connectors.notes import vault as notes_vault

log = logging.getLogger("iris.capture")

INBOX_PATH = "Inbox/Captures.md"
INBOX_HEADER = "# Captures\n\n"
CLOUD_TARGETS = ("google_tasks", "ms_todo", "google_event", "ms_event")
EVENT_MINUTES = 60

Call = Callable[[str, dict], Awaitable[dict]]


class RouteError(Exception):
    """Expected failure; the message is safe to show the owner."""


def choose_target(cap: dict, available: Iterable[str] = (), local_only: bool | None = None) -> str:
    """Pick a target for a capture row. ``available`` is a subset of {'google', 'microsoft'}."""
    avail = set(available)
    lo = egress.local_only() if local_only is None else local_only
    if lo or not avail or cap.get("kind") == "note":
        return "vault"
    kind = cap.get("kind")
    if kind == "event":
        if cap.get("has_attendees"):
            return "vault"  # inviting people is an outbound message with its own gate, not a quick capture
        if cap.get("due") and not cap.get("all_day"):
            return "google_event" if "google" in avail else "ms_event" if "microsoft" in avail else "vault"
    return _task_target(avail)


def _task_target(avail: set[str]) -> str:
    return "google_tasks" if "google" in avail else "ms_todo" if "microsoft" in avail else "vault"


def _vault_line(cap: dict) -> str:
    title = " ".join(str(cap["title"]).split())
    due = ""
    if cap.get("due"):
        d = cap["due"]
        due = f" (due {d[:10]})" if cap.get("all_day") else f" (due {d[:10]} {d[11:16]})"
        if cap.get("kind") == "event":
            due = due.replace("due", "event", 1)
    box = "- " if cap.get("kind") == "note" else "- [ ] "
    return f"{box}{title}{due} ^cap{cap['id']}"


def _write_vault(cap: dict) -> dict:
    line = _vault_line(cap)
    _, p, _ = notes_vault.resolve(INBOX_PATH, must_exist=False)
    if p.is_file():
        notes_vault.append(INBOX_PATH, line)
    else:
        notes_vault.create(INBOX_PATH, INBOX_HEADER + line)
    return {"path": INBOX_PATH, "marker": f"^cap{cap['id']}"}


def _check(res: object, what: str) -> dict:
    if not isinstance(res, dict) or res.get("ok") is False or res.get("error"):
        msg = res.get("error") if isinstance(res, dict) else None
        raise RouteError(f"{what} failed: {str(msg or 'no answer')[:160]}")
    return res


async def _write_cloud(cap: dict, target: str, call: Call) -> dict:
    title, due = cap["title"], cap.get("due")
    if target in ("google_tasks", "ms_todo"):
        args = {"title": title}
        if due:
            args["due"] = due[:10]
        tool = "gtasks_create" if target == "google_tasks" else "ms_todo_create"
        res = _check(await call(tool, args), tool)
        ref = (res.get("task") or {}).get("id") if target == "google_tasks" else res.get("id")
        out = {"tool": tool, "id": ref}
        if target == "ms_todo" and res.get("list_id"):
            out["list_id"] = res["list_id"]
        return out
    # events: never any attendees
    start = datetime.fromisoformat(due)
    end = (start + timedelta(minutes=EVENT_MINUTES)).isoformat()
    if target == "google_event":
        res = _check(await call("gcal_create_event", {"title": title, "start": due, "end": end}), "gcal_create_event")
        return {"tool": "gcal_create_event", "id": (res.get("event") or {}).get("id")}
    res = _check(await call("ms_cal_create", {"subject": title, "start": due, "end": end}), "ms_cal_create")
    return {"tool": "ms_cal_create", "id": res.get("id")}


async def route(capture_id: int, *, call: Call | None = None, available: Iterable[str] = (),
                local_only: bool | None = None) -> dict:
    """Route one stored capture; returns the updated row (status routed, or failed with ``error``)."""
    cap = store.get(capture_id)
    if cap is None:
        raise RouteError("no such capture")
    if cap["status"] == "routed":
        return cap
    target = choose_target(cap, available if call else (), local_only)
    try:
        if target == "vault":
            ref = _write_vault(cap)
        else:
            ref = await _write_cloud(cap, target, call)  # type: ignore[arg-type]
    except (RouteError, notes_vault.NotesError, OSError, ValueError, KeyError) as e:
        log.info("capture %s not routed to %s: %s", capture_id, target, e)
        return store.set_status(capture_id, "failed", target=target, error=str(e))
    return store.set_status(capture_id, "routed", target=target, result=ref)


async def undo(capture_id: int, *, call: Call | None = None) -> dict:
    """Take a routed capture back out of where it went. The row stays (status undone) so Inbox can show it."""
    cap = store.get(capture_id)
    if cap is None:
        raise RouteError("no such capture")
    if cap["status"] == "undone":
        return cap
    if cap["status"] != "routed" or not cap.get("result"):
        return store.set_status(capture_id, "undone", result=cap.get("result"))
    ref, target = cap["result"], cap["target"]
    try:
        if target == "vault":
            _remove_vault_line(ref["marker"])
        else:
            if call is None:
                raise RouteError("undo needs the connector; try again when it is connected")
            await _undo_cloud(target, ref, call)
    except (RouteError, notes_vault.NotesError, OSError, KeyError) as e:
        log.info("capture %s undo failed: %s", capture_id, e)
        return store.set_status(capture_id, "routed", result=ref, error=f"undo failed: {e}")
    return store.set_status(capture_id, "undone", result=ref)


def _remove_vault_line(marker: str) -> None:
    root, p, parts = notes_vault.resolve(INBOX_PATH, must_exist=True)
    lines = p.read_text(encoding="utf-8", errors="replace").split("\n")
    keep = [ln for ln in lines if not ln.rstrip().endswith(" " + marker)]
    if len(keep) == len(lines):
        return  # already gone (the owner edited the note): nothing to undo
    notes_vault.update(INBOX_PATH, "\n".join(keep))


async def _undo_cloud(target: str, ref: dict, call: Call) -> None:
    if not ref.get("id"):
        raise RouteError("nothing to undo: the service did not return an id")
    if target == "google_tasks":
        _check(await call("gtasks_delete", {"task_id": ref["id"]}), "gtasks_delete")
    elif target == "ms_todo":
        args = {"id": ref["id"]}
        if ref.get("list_id"):
            args["list_id"] = ref["list_id"]
        _check(await call("ms_todo_delete", args), "ms_todo_delete")
    elif target == "google_event":
        _check(await call("gcal_delete_event", {"event_id": ref["id"], "notify_guests": False}), "gcal_delete_event")
    elif target == "ms_event":
        _check(await call("ms_cal_delete", {"id": ref["id"]}), "ms_cal_delete")
    else:
        raise RouteError(f"unknown target {target!r}")
