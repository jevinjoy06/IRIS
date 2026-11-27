"""R2-05 A2 tools: ``assignments_list``, ``assignment_update``, ``plan_week`` (preview only) and ``plan_week_apply``.

``plan_week`` stores a plan and shows it; it changes nothing outside the hub DB. ``plan_week_apply`` adds the planned
blocks to the owner's Google Calendar as "[IRIS study] ..." events (no guests, nobody is notified) after ONE batch
approval card that lists every event; the plan hash is frozen into the approval and re-checked, rows the owner
unticks are not created, and a replay never creates an event twice. Egress: list/update local; plan/apply cloud
(they use the calendar). Not for proactive/scheduled use: the gate asks under autonomy.
"""
from __future__ import annotations

import logging
import time
from datetime import datetime

from hub.connectors.google import util
from hub.study import assignments, blocks

log = logging.getLogger("iris.study")

TOOL_DEFINITIONS = [
    {"type": "function", "function": {
        "name": "assignments_list",
        "description": "The user's open assignments (feeds, courses, tasks, manual) by due date.",
        "parameters": {"type": "object", "properties": {
            "days": {"type": "integer", "description": "Only those due within this many days (default 30)"}},
            "required": []}}},
    {"type": "function", "function": {
        "name": "assignment_update",
        "description": "Mark an assignment done/dismissed/open or change its due date or title.",
        "parameters": {"type": "object", "properties": {
            "id": {"type": "integer"}, "status": {"type": "string", "enum": list(assignments.STATUSES)},
            "due": {"type": "string", "description": "ISO date/time"}, "title": {"type": "string"}},
            "required": ["id"]}}},
    {"type": "function", "function": {
        "name": "plan_week",
        "description": "Preview a study plan for the coming week: study blocks for open assignments placed in free "
                       "calendar time (not in class, meetings or quiet hours). Changes nothing; show it to the user "
                       "and, if they like it, call plan_week_apply with the returned plan_id.",
        "parameters": {"type": "object", "properties": {
            "days": {"type": "integer", "description": "Planning horizon, 1-14 (default 7)"}}, "required": []}}},
    {"type": "function", "function": {
        "name": "plan_week_apply",
        "description": "Add a previewed plan's blocks to the user's Google Calendar. ONE approval card lists every "
                       "event with a tick box; only ticked ones are created. No guests are invited.",
        "parameters": {"type": "object", "properties": {"plan_id": {"type": "string"}}, "required": ["plan_id"]}}},
]
ASSIGNMENT_TOOL_NAMES = frozenset(d["function"]["name"] for d in TOOL_DEFINITIONS)
BATCH_TOOLS = frozenset({"plan_week_apply"})


async def _busy_default(t0: float, t1: float) -> list[tuple[float, float]]:
    import asyncio
    from datetime import timezone
    from hub.connectors.google import gcal
    from hub.connectors.google.account import get_default_account
    acct = get_default_account()
    got = await asyncio.to_thread(gcal.busy_intervals, acct, datetime.fromtimestamp(t0, timezone.utc),
                                  datetime.fromtimestamp(t1, timezone.utc))
    return [(s.timestamp(), e.timestamp()) for s, e in got]


async def _create_default(args: dict) -> dict:
    from hub.connectors.google import tools as gt
    return await gt.call("gcal_create_event", args)


BUSY = _busy_default            # tests swap these for fakes
CREATE = _create_default
NOW = time.time


def _quiet() -> str:
    try:
        from hub import settings
        return str(settings.get("quiet_hours") or "")
    except Exception as e:  # noqa: BLE001 - settings unreadable: assume ordinary sleeping hours
        log.debug("quiet_hours unreadable: %s", e)
        return "23:00-07:30"


def _human(b: dict) -> dict:
    s, e = datetime.fromtimestamp(b["start"]), datetime.fromtimestamp(b["end"])
    return {"id": b["bid"], "assignment_id": b["assignment_id"], "title": b["title"], "course": b["course"],
            "when": f"{s:%a %d %b %H:%M}-{e:%H:%M}", "minutes": b["minutes"]}


def _list(a: dict) -> dict:
    days = a.get("days") if isinstance(a.get("days"), int) and not isinstance(a.get("days"), bool) else 30
    rows = assignments.list_open(now=NOW(), days=max(1, min(days, 365)))
    return {"ok": True, "assignments": [{"id": r["id"], "title": r["title"], "course": r["course"], "due": r["due"],
                                         "source": r["source"]} for r in rows][:100],
            "untrusted": True, "untrusted_source": "private"}


def _update(a: dict) -> dict:
    aid = a.get("id")
    if not isinstance(aid, int) or isinstance(aid, bool):
        return {"ok": False, "error": "id must be the assignment number"}
    return assignments.update(aid, status=a.get("status"), due=a.get("due"), title=a.get("title"), now=NOW())


async def _plan(a: dict) -> dict:
    now = NOW()
    days = a.get("days") if isinstance(a.get("days"), int) and not isinstance(a.get("days"), bool) else 7
    days = max(1, min(days, 14))
    todo = assignments.list_open(now=now, days=days + 7)
    if not todo:
        return {"ok": True, "plan_id": None, "blocks": [], "unplaced": [], "note": "no open assignments in range"}
    try:
        busy = await BUSY(now, now + days * 86400)
    except Exception as e:  # noqa: BLE001 - no calendar means we cannot promise free time
        log.info("free/busy unavailable: %s", type(e).__name__)
        return {"ok": False, "error": "could not read your calendar (is Google connected?); no plan made"}
    res = blocks.plan_blocks(todo, busy, now, ledger=blocks.ledger_from_db(), quiet_hours=_quiet(), days=days)
    if not res["blocks"]:
        return {"ok": True, "plan_id": None, "blocks": [], "unplaced": res["unplaced"],
                "note": "no free time found before the deadlines"}
    saved = blocks.save_plan(res["blocks"], now=now)
    return {"ok": True, "plan_id": saved["id"], "hash": saved["hash"][:12], "blocks": [_human(b) for b in res["blocks"]],
            "unplaced": res["unplaced"], "note": "preview only; nothing is on the calendar yet",
            "untrusted": True, "untrusted_source": "private"}


# --------------------------------------------------------------------------- apply: batch gate hooks
def prepare(tool: str, args: dict) -> str | None:
    if tool != "plan_week_apply":
        return None
    p = blocks.get_plan(str(args.get("plan_id") or ""))
    if p is None:
        return "no such plan; call plan_week first"
    if not p["intact"]:
        return "that plan was altered after it was made; make a new one"
    todo = [b for b in p["blocks"] if b["bid"] not in p["created_ids"]]
    if not todo:
        return "every block of that plan is already on the calendar"
    args["frozen"] = {"plan_id": p["id"], "hash": p["hash"], "blocks": [b["bid"] for b in todo]}
    return None


def _todo(args: dict) -> list[dict]:
    fz = args.get("frozen") or {}
    p = blocks.get_plan(str(fz.get("plan_id") or ""))
    keep = set(fz.get("blocks") or [])
    return [b for b in (p["blocks"] if p else []) if b["bid"] in keep]


def summarize(tool: str, args: dict) -> str:
    rows = _todo(args)
    parts = [f"Add {len(rows)} study block{'s' if len(rows) != 1 else ''} to your Google Calendar "
             f"(no guests, nobody is notified). One approval; untick any you do not want."]
    for i, b in enumerate(rows, 1):
        h = _human(b)
        parts.append(f"--- [{i}] {h['id']}  {h['when']} ({h['minutes']} min)\n"
                     f"Title: {util.oneline(blocks.TITLE_PREFIX + b['title'], 300)}"
                     + (f"\nCourse: {util.oneline(b['course'], 80)}" if b["course"] else ""))
    return "\n".join(parts)


def preview(tool: str, args: dict) -> dict | None:
    rows = _todo(args)
    fz = args.get("frozen") or {}
    return {"verified": True, "kind": "plan_batch", "action": "calendar", "plan_hash": str(fz.get("hash"))[:12],
            "rows": [{"id": b["bid"], "title": blocks.TITLE_PREFIX + b["title"], "when": _human(b)["when"],
                      "minutes": b["minutes"]} for b in rows]} if rows else None


def log_summary(tool: str, args: dict) -> str:
    return f"{tool} {len((args.get('frozen') or {}).get('blocks') or [])} block(s)"


async def _apply(a: dict) -> dict:
    from hub.agent import risk
    fz = a.get("frozen")
    if not isinstance(fz, dict) or not fz.get("plan_id"):
        return {"ok": False, "error": "plan_week_apply runs only after the approval card; nothing was done"}
    p = blocks.get_plan(str(fz["plan_id"]))
    if p is None or not p["intact"] or p["hash"] != fz.get("hash"):
        return {"ok": False, "error": "the plan changed after you approved it; nothing was added"}
    ticked = risk.approved_rows()
    frozen_ids = [b for b in fz.get("blocks") or [] if isinstance(b, str)]
    chosen = frozen_ids if ticked is None else [b for b in frozen_ids if b in set(ticked)]
    results, created = [], 0
    for b in p["blocks"]:
        if b["bid"] not in chosen:
            continue
        if b["bid"] in p["created_ids"]:
            results.append({"id": b["bid"], "ok": True, "note": "already on the calendar"})
            continue
        s, e = datetime.fromtimestamp(b["start"]).astimezone(), datetime.fromtimestamp(b["end"]).astimezone()
        try:
            r = await CREATE({"title": blocks.TITLE_PREFIX + b["title"], "start": s.isoformat(), "end": e.isoformat(),
                              "description": (f"Study block for {b['course']}. " if b["course"] else "") +
                                             "Planned by IRIS; move or delete it freely."})
        except Exception as ex:  # noqa: BLE001 - one event failing must not stop the rest
            r = {"ok": False, "error": type(ex).__name__}
        if r.get("ok"):
            blocks.mark_created(p["id"], b["bid"])
            created += 1
            results.append({"id": b["bid"], "ok": True})
        else:
            results.append({"id": b["bid"], "ok": False, "error": str(r.get("error") or "calendar refused it")[:160]})
    return {"ok": all(x["ok"] for x in results), "created": created, "results": results,
            "not_ticked": [b for b in frozen_ids if b not in chosen]}


async def run(name: str, args: dict, origin_device_id: str | None = None) -> dict:
    a = args if isinstance(args, dict) else {}
    try:
        if name == "assignments_list":
            return _list(a)
        if name == "assignment_update":
            return _update(a)
        if name == "plan_week":
            return await _plan(a)
        if name == "plan_week_apply":
            return await _apply(a)
    except Exception as e:  # noqa: BLE001 - a clean error for the model, never a crash
        log.warning("%s failed: %s", name, type(e).__name__)
        return {"ok": False, "error": f"{name} failed ({type(e).__name__})"}
    return {"ok": False, "error": f"unknown tool: {name}"}
