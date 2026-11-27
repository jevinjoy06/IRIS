"""REST for the autonomy panel (mounted by ``hub/autonomy/api.py``).

    GET   /api/autonomy/state          dial (effective + caps), pause status, active grants   client scope
    PATCH /api/autonomy/dial           {domain, level, device?}                               admin
    POST  /api/autonomy/pause          {reason?}                                              admin
    POST  /api/autonomy/resume                                                                admin
    GET   /api/audit[?limit=&since=]   newest first                                           admin
    GET   /api/audit/verify            hash-chain check                                       admin

Writes need the ``admin`` scope and are refused (403) for credentials that identify as a web, phone or shortcut
client even if their scope says admin (I3: only an authenticated admin human changes safety state). The dial is
validated by ``domains.parse_dial`` (unknown domain / bad level / risky above L2 = 422, never clamped). Lowering,
pausing and raising all take effect on the next gate call (I10): the dial is read from settings each time.
"""
from __future__ import annotations

import re
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from hub import settings
from hub.api_auth import require_admin_auth, require_autonomy_writer
from hub.autonomy import audit, domains, grants, killswitch

router = APIRouter()

# One shared dependency (hub.api_auth): admin scope AND an allow-listed credential kind (owner / local_owner /
# admin_client), decided from the grant at authentication time, never from the device-chosen name.
require_autonomy_admin = require_autonomy_writer


def _who(request: Request) -> str:
    p = getattr(request.state, "principal", None)
    return str(getattr(p, "user_id", None) or getattr(p, "via", None) or "owner")


def _dial_overrides() -> dict[str, int]:
    try:
        return domains.parse_dial(settings.get("autonomy_dial"))
    except ValueError:
        return {}


def _names(ov: dict[str, int]) -> dict[str, str]:
    return {k: domains.LEVEL_NAMES[v] for k, v in ov.items()}


def _domain_rows(ov: dict[str, int]) -> list[dict]:
    rows = []
    for name in sorted(domains.BASE_DOMAINS):
        risky = name in domains.ALWAYS_CONFIRM_DOMAINS
        rows.append({"id": name, "level": domains.LEVEL_NAMES[domains.effective_level(ov, name)],
                     "default": domains.LEVEL_NAMES[domains.DEFAULT_DIAL.get(name, 1)],
                     "max": f"L{domains.MAX_RISKY_LEVEL if risky else 3}", "risky": risky})
    return rows


def _executor_state() -> dict:
    import os
    from hub.autonomy import executor
    return {"enabled": bool(settings.get("autonomy_executor_enabled")),
            "by_env": os.environ.get(executor.ENV_ENABLE, "0") == "1"}


def state() -> dict:
    ov = _dial_overrides()
    return {"paused": killswitch.status(), "domains": _domain_rows(ov), "overrides": _names(ov),
            "grants": grants.list_grants(include_inactive=False), "executor": _executor_state()}


class ExecutorIn(BaseModel):
    enabled: bool


class DialIn(BaseModel):
    domain: str = Field(min_length=1, max_length=80)
    level: str = Field(min_length=2, max_length=2)
    device: str | None = Field(default=None, max_length=64)


class PauseIn(BaseModel):
    reason: str = Field(default="", max_length=200)


@router.get("/api/autonomy/state")
async def get_state() -> JSONResponse:
    return JSONResponse(state())


@router.patch("/api/autonomy/dial", dependencies=[Depends(require_autonomy_admin)])
async def patch_dial(body: DialIn, request: Request) -> JSONResponse:
    if body.device is not None and not domains._DEVICE_RE.fullmatch(body.device):
        raise HTTPException(422, "bad device")
    key = body.domain if not body.device else f"{body.domain}@{body.device}"
    ov = _dial_overrides()
    try:
        new = domains.parse_dial({**_names(ov), key: body.level})
    except ValueError as e:
        raise HTTPException(422, str(e)) from e
    old = domains.effective_level(ov, body.domain, body.device)
    settings.update({"autonomy_dial": domains.dump_dial(new)})
    audit.record("user", "dial_change", "autonomy", key, source=f"rest:{_who(request)}", level=body.level.upper(),
                 detail={"from": domains.LEVEL_NAMES[old], "to": body.level.upper()})
    return JSONResponse(state())


@router.patch("/api/autonomy/executor", dependencies=[Depends(require_autonomy_admin)])
async def patch_executor(body: ExecutorIn, request: Request) -> JSONResponse:
    """Admin only. Turns the unattended goal executor on/off for the NEXT hub start (it is never hot-started)."""
    old = bool(settings.get("autonomy_executor_enabled"))
    settings.update({"autonomy_executor_enabled": body.enabled})
    audit.record("user", "executor_flag", "autonomy", "goal_executor", source=f"rest:{_who(request)}",
                 detail={"from": old, "to": body.enabled})
    return JSONResponse(state())


@router.post("/api/autonomy/schedules/{schedule_id}/clear-taint", dependencies=[Depends(require_autonomy_admin)])
async def clear_schedule_taint(schedule_id: int, request: Request) -> JSONResponse:
    from hub import scheduler
    if not scheduler.clear_taint(schedule_id):
        raise HTTPException(404, "no such schedule")
    audit.record("user", "schedule_taint_clear", "autonomy", str(schedule_id), source=f"rest:{_who(request)}")
    return JSONResponse({"ok": True})


@router.post("/api/autonomy/pause", dependencies=[Depends(require_autonomy_admin)])
async def pause(request: Request, body: PauseIn | None = None) -> JSONResponse:
    killswitch.pause("user", (body.reason if body else "") or "paused from the panel", f"rest:{_who(request)}")
    return JSONResponse(state())


@router.post("/api/autonomy/resume", dependencies=[Depends(require_autonomy_admin)])
async def resume(request: Request) -> JSONResponse:
    killswitch.resume("user", "resumed from the panel", f"rest:{_who(request)}")
    return JSONResponse(state())


@router.get("/api/audit", dependencies=[Depends(require_admin_auth)])
async def get_audit(limit: int = 50, since: str | None = None) -> JSONResponse:
    if not 1 <= limit <= 500:
        raise HTTPException(422, "limit must be 1..500")
    return JSONResponse({"rows": audit.recent(limit, since)})


@router.get("/api/audit/verify", dependencies=[Depends(require_admin_auth)])
async def verify_audit() -> JSONResponse:
    return JSONResponse(audit.verify().as_dict())
