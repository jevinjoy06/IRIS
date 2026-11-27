"""Google Tasks: list, create, update, complete, delete (default list unless a list id is given)."""
from __future__ import annotations

import re
from datetime import date
from typing import Any

from hub.connectors.google import util
from hub.connectors.google.account import GoogleAccount
from hub.connectors.google.errors import ToolInputError

_LIST = re.compile(r"^[A-Za-z0-9_\-@]{1,128}$")
_TID = re.compile(r"^[A-Za-z0-9_\-]{1,256}$")


def list_id(args: dict) -> str:
    v = args.get("tasklist") or "@default"
    if not isinstance(v, str) or not _LIST.match(v):
        raise ToolInputError("'tasklist' is not a valid task list id.")
    return v


def task_id(args: dict) -> str:
    v = args.get("task_id")
    if not isinstance(v, str) or not _TID.match(v):
        raise ToolInputError("'task_id' is required (take it from gtasks_list).")
    return v


def _due(value: Any) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value.strip()):
        raise ToolInputError("'due' must be a date like 2026-11-20 (Google Tasks keeps dates only).")
    try:
        date.fromisoformat(value.strip())
    except ValueError as e:
        raise ToolInputError(f"'due' is not a real date: {value!r}.") from e
    return value.strip() + "T00:00:00.000Z"


def normalize(t: dict) -> dict:
    return {"id": t.get("id", ""), "title": util.cap(t.get("title") or "(no title)", 300),
            "notes": util.cap(t.get("notes") or "", 500) or None,
            "due": (t.get("due") or "")[:10] or None, "status": t.get("status", ""),
            "completed": t.get("status") == "completed"}


def list_tasks(acct: GoogleAccount, args: dict) -> list[dict]:
    limit = util.clamp(args.get("max"), 25, 1, 100)
    params = {"maxResults": min(100, limit), "showCompleted": "true" if args.get("show_completed") in (True, "true") else "false",
              "showHidden": "false"}
    items = acct.paged("tasks", f"/lists/{list_id(args)}/tasks", params=params, items_key="items", limit=limit,
                       capability="tasks_read")
    return [normalize(t) for t in items]


def get_task(acct: GoogleAccount, args: dict) -> dict:
    return acct.request("tasks", "GET", f"/lists/{list_id(args)}/tasks/{task_id(args)}", capability="tasks_read")


def create(acct: GoogleAccount, args: dict) -> dict:
    body: dict[str, Any] = {"title": util.no_control(util.as_text(args, "title", required=True, max_len=1024, single_line=True), "title")}
    if args.get("notes"):
        body["notes"] = util.as_text(args, "notes", max_len=8000)
    if args.get("due"):
        body["due"] = _due(args["due"])
    t = acct.request("tasks", "POST", f"/lists/{list_id(args)}/tasks", json_body=body, capability="tasks_write")
    return {"task": normalize(t)}


def update(acct: GoogleAccount, args: dict) -> dict:
    patch: dict[str, Any] = {}
    if args.get("title"):
        patch["title"] = util.no_control(util.as_text(args, "title", max_len=1024, single_line=True), "title")
    if args.get("notes") is not None:
        patch["notes"] = util.as_text(args, "notes", max_len=8000)
    if args.get("due"):
        patch["due"] = _due(args["due"])
    if not patch:
        raise ToolInputError("Nothing to change: give at least one of title, notes, due.")
    t = acct.request("tasks", "PATCH", f"/lists/{list_id(args)}/tasks/{task_id(args)}", json_body=patch,
                     capability="tasks_write")
    return {"task": normalize(t)}


def complete(acct: GoogleAccount, args: dict) -> dict:
    t = acct.request("tasks", "PATCH", f"/lists/{list_id(args)}/tasks/{task_id(args)}",
                     json_body={"status": "completed"}, capability="tasks_write")
    return {"task": normalize(t)}


def delete(acct: GoogleAccount, args: dict) -> dict:
    cur = get_task(acct, args)
    acct.request("tasks", "DELETE", f"/lists/{list_id(args)}/tasks/{task_id(args)}", capability="tasks_write")
    return {"deleted": {"id": cur.get("id"), "title": cur.get("title")}}
