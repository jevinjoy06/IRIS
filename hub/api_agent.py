"""REST routes for the agent layer (activity, tasks, procedures, models, settings,
schedules).

Kept in its own APIRouter so server.py only needs one ``include_router`` line,
and so auth can be applied to the whole group at include time.
"""
from __future__ import annotations

import logging
import re
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import JSONResponse

from hub import api_auth, auth, memory, models, scheduler, settings
from hub.agent import procedures

log = logging.getLogger("iris.api_agent")
router = APIRouter(prefix="/api")


@router.get("/activity")
async def list_activity(limit: int = Query(100, ge=1, le=1000),
                        task_id: str | None = Query(None, max_length=64)) -> JSONResponse:
    """Most recent activity events first (contract ``activity.event`` shape)."""
    return JSONResponse(memory.list_activity(limit=limit, task_id=task_id))


@router.get("/tasks")
async def list_tasks(limit: int = Query(50, ge=1, le=500)) -> JSONResponse:
    """Tasks derived from the activity stream, newest first."""
    from hub.agent import runner
    running = set(runner.running_tasks())
    tasks = memory.list_tasks(limit=limit)
    for t in tasks:
        if t["task_id"] in running:
            t["status"] = "running"
    return JSONResponse(tasks)


@router.get("/procedures")
async def list_procedures(limit: int = Query(200, ge=1, le=1000)) -> JSONResponse:
    return JSONResponse(procedures.list_procedures(limit=limit))


@router.delete("/procedures/{procedure_id}")
async def delete_procedure(procedure_id: int) -> JSONResponse:
    if not procedures.delete(procedure_id):
        return JSONResponse({"error": "Procedure not found"}, status_code=404)
    return JSONResponse({"success": True})


@router.get("/models")
async def model_health() -> JSONResponse:
    return JSONResponse(await models.health())


@router.get("/settings")
async def get_settings() -> JSONResponse:
    return JSONResponse(settings.get_all())


@router.patch("/settings")
async def patch_settings(body: dict[str, Any], request: Request) -> JSONResponse:
    api_auth.require_admin_for(request, settings.admin_keys(body))  # privilege-widening keys: admin only
    try:
        conf = settings.update(body)
    except KeyError as e:
        return JSONResponse({"error": f"unknown setting {e}"}, status_code=422)
    except ValueError as e:
        return JSONResponse({"error": str(e)}, status_code=422)
    if "labs_enabled" in body:    # V1-01: turning Labs off stops running MCP servers now (watches re-check each tick)
        from hub.mcp.manager import manager as _mcp
        await _mcp.reload()
    return JSONResponse(conf)


@router.get("/schedules")
async def list_schedules(include_disabled: bool = False) -> JSONResponse:
    return JSONResponse(scheduler.list_schedules(include_disabled=include_disabled))


@router.delete("/schedules/{schedule_id}")
async def delete_schedule(schedule_id: int) -> JSONResponse:
    if not scheduler.delete(schedule_id):
        return JSONResponse({"error": "Schedule not found"}, status_code=404)
    return JSONResponse({"success": True})


# ---- one aggregate list of everything IRIS does on its own, with pause / resume ----------------------------------

SCHEDULED_LIMIT = 500
_ID_RE = re.compile(r"[0-9]{1,18}")       # ASCII digits only: "\u00b2".isdigit() is True, and huge ints overflow SQLite


def _sched_rows(limit: int | None = None) -> list[dict]:
    out = []
    for s in scheduler.list_schedules(limit=limit):    # enabled rows: a finished one-off is not "scheduled"
        repeating = bool(s.get("interval_s"))
        paused = bool(s.get("paused"))
        prot = bool(s.get("protected"))
        out.append({"kind": "schedule", "id": str(s["id"]), "type": "repeating" if repeating else "one_off",
                    "title": s["goal"], "next_run": None if paused else s["next_run"], "interval_s": s.get("interval_s"),
                    "last_run": s.get("last_run"), "paused": paused, "protected": prot,
                    "protection_paused": prot and paused,
                    "can_pause": repeating and not paused, "can_resume": repeating and paused})
    return out


def _watch_rows() -> list[dict]:
    try:
        from hub.watch import store as watch_store
        rows = watch_store.list_watches()
    except Exception:  # noqa: BLE001 - Labs off / table missing: the other kinds still list
        return []
    out = []
    for w in rows:
        st = w.get("status")
        out.append({"kind": "watch", "id": str(w["id"]), "type": "watch", "title": w.get("label") or "Watch",
                    "next_run": w.get("next_check_at") if st == "active" else None, "last_result": w.get("last_change_at"),
                    "paused": st == "paused", "can_pause": st in ("active", "error"), "can_resume": st in ("paused", "error")})
    return out


def _automation_rows() -> list[dict]:
    try:
        from hub.autonomy import triggers
        rows = triggers.list_rules()
    except Exception:  # noqa: BLE001
        return []
    out = []
    for r in rows:
        st = r.get("status")
        clean = r.get("taint", "none") == "none"      # a tainted rule needs its typed name: that stays in its own tab
        out.append({"kind": "automation", "id": str(r["id"]), "type": "automation", "title": r.get("name") or "Automation",
                    "next_run": None, "paused": st in ("disabled", "tripped"),
                    "can_pause": st == "enabled", "can_resume": st in ("disabled", "tripped") and clean})
    return out


def _alarm_rows() -> list[dict]:
    try:
        from hub import alarms
        rows = alarms.list_alarms()
    except Exception:  # noqa: BLE001
        return []
    return [{"kind": "alarm", "id": str(a["id"]), "type": "alarm", "title": a.get("label") or "Alarm",
             "next_run": a.get("fire_at"), "paused": False, "can_pause": False, "can_resume": False} for a in rows]


def _principal(request: Request):
    return getattr(request.state, "principal", None)


def _apply_principal(rows: list[dict], principal) -> list[dict]:
    """Per-principal flags: only the autonomy writer may pause/resume anything; only the OWNER may pause a protected row."""
    writer = api_auth.can_write_autonomy(principal)
    owner = writer and getattr(principal, "kind", "") == "owner"
    for r in rows:
        if not writer:
            r["can_pause"] = r["can_resume"] = False
        elif r.get("protected") and not owner:
            r["can_pause"] = False
    return rows


def _all_rows(principal=None, limit: int | None = None) -> tuple[list[dict], bool]:
    limit = limit or SCHEDULED_LIMIT
    rows = _sched_rows(limit + 1) + _watch_rows() + _automation_rows() + _alarm_rows()
    truncated = len(rows) > limit
    return _apply_principal(rows[:limit], principal), truncated


@router.get("/scheduled", dependencies=[Depends(auth.require_api_auth)])
async def list_scheduled(request: Request) -> JSONResponse:
    """Everything scheduled, one list: ``{items: [{kind, id, type, title, next_run, paused, can_pause, can_resume}],
    truncated, protection_paused}``. ``kind`` + ``id`` address the row for pause/resume; unknown rows are never invented.
    The ``can_*`` flags are computed for the calling principal. At most ``SCHEDULED_LIMIT`` rows."""
    rows, truncated = _all_rows(_principal(request))
    return JSONResponse({"items": rows, "truncated": truncated,
                         "protection_paused": any(r.get("protection_paused") for r in rows)})


def _record_pause(principal, kind: str, item_id: str, action: str, protected: bool) -> None:
    """Journal + announce every pause/resume (never raises: the change already happened)."""
    pk = getattr(principal, "kind", "") or "unknown"
    gid = getattr(principal, "grant_id", None) or ""
    try:
        from hub.autonomy import audit
        audit.record("user", f"scheduled:{action}", kind, item_id, initiator="rest", source="api/scheduled",
                     grant_id=gid, detail={"principal_kind": pk, "grant_id": gid, "target": f"{kind}:{item_id}",
                                           "protected": protected})
    except Exception:  # noqa: BLE001 - the journal must not undo the change, but say so
        log.warning("scheduled %s audit write failed for %s:%s", action, kind, item_id, exc_info=True)
    try:
        from hub import events
        note = " (protection paused)" if protected and action == "pause" else ""
        events.emit_activity("signal", f"{kind.capitalize()} {action}d{note}",
                             data={"event": "scheduled_" + action, "kind": kind, "id": item_id, "by": pk,
                                   "protected": protected})
    except Exception:  # noqa: BLE001
        log.warning("scheduled %s activity event failed", action, exc_info=True)


def _scheduled_action(request: Request, kind: str, item_id: str, action: str, confirm: bool = False) -> dict:
    principal = _principal(request)
    # Pause is NOT harmless (a paused health/soak/update check alerts nobody): same writer as /api/watches and
    # /api/automations for pause AND resume, every kind.
    if not api_auth.can_write_autonomy(principal):
        raise HTTPException(403, "This credential cannot pause or resume scheduled items")
    if kind not in ("schedule", "watch", "automation"):
        raise HTTPException(404, "Unknown kind")
    if kind == "schedule":
        if not _ID_RE.fullmatch(item_id):
            raise HTTPException(404, "Not found")
    elif not (item_id.isascii() and item_id.isprintable() and 0 < len(item_id) <= 64):
        raise HTTPException(404, "Not found")
    from hub.autonomy import triggers
    from hub.watch import store as watch_store
    protected = False
    try:
        if kind == "schedule":
            sid = int(item_id)
            if action == "pause":
                row = next((s for s in scheduler.list_schedules(include_disabled=True) if s["id"] == sid), None)
                protected = bool(row and row.get("protected"))
                if protected:
                    if getattr(principal, "kind", "") != "owner":
                        raise HTTPException(403, "Only the owner can pause a protected schedule")
                    if not confirm:
                        raise HTTPException(428, "Pausing a protected schedule needs confirm=true")
                out = scheduler.pause(sid)
            else:
                out = scheduler.resume(sid)
                protected = bool(out.get("protected"))
        elif kind == "watch":
            out = watch_store.set_status(item_id, action, via=getattr(principal, "kind", "") or "ui")
        else:
            out = triggers.set_status(item_id, "disabled" if action == "pause" else "enabled", reason="rest")
    except (LookupError, watch_store.NotFound, triggers.NotFound) as e:
        raise HTTPException(404, "Not found") from e
    except triggers.NeedsConfirmation as e:
        raise HTTPException(428, str(e)) from e
    except (scheduler.ScheduleError, watch_store.WatchError, triggers.TriggerError) as e:
        raise HTTPException(409, str(e)) from e
    _record_pause(principal, kind, item_id, action, protected)
    return out


@router.post("/scheduled/{kind}/{item_id}/{action}", dependencies=[Depends(auth.require_api_auth)])
async def scheduled_action(kind: str, item_id: str, action: str, request: Request) -> JSONResponse:
    if action not in ("pause", "resume"):
        raise HTTPException(404, "Unknown action")
    confirm = False
    try:
        body = await request.json()
        confirm = isinstance(body, dict) and body.get("confirm") is True
    except ValueError:                      # no / non-JSON body: confirm stays False
        pass
    _scheduled_action(request, kind, item_id, action, confirm)
    # only the touched kind is rebuilt (not the whole aggregate)
    rows = {"schedule": _sched_rows, "watch": _watch_rows, "automation": _automation_rows}[kind]()
    row = next((r for r in _apply_principal(rows, _principal(request)) if r["id"] == item_id), None)
    return JSONResponse({"success": True, "item": row,
                         "protection_paused": bool(row and row.get("protection_paused"))})
