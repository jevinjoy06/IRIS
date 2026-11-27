"""REST for standing grants (``/api/autonomy/grants``); mounted by ``hub/autonomy/api.py``. Admin scope only.

    GET    /api/autonomy/grants[?all=1]   list (active only unless all=1)
    POST   /api/autonomy/grants           {domain, tool, scope_kind, scope, ttl_days?, max_uses_per_day?, device?, note?}
    POST   /api/autonomy/grants/plan      {task_id, steps:[{tool, scope_kind, scope}], ttl_minutes?, max_uses?, note?}
                                          approve a plan once: a task-bound, short-lived (<= 30 min) grant (P01b)
    DELETE /api/autonomy/grants/{id}      revoke (takes effect on the next gate call; also plan grants)

A grant for an always-confirm / home domain is 403; bad input is 422; unknown id 404. A REST caller is a human
(I3), so ``created_via`` is always ``ui`` and the context is untainted.
"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from hub.api_auth import require_autonomy_writer as require_admin_auth
from hub.autonomy import grants

router = APIRouter(prefix="/api/autonomy/grants", dependencies=[Depends(require_admin_auth)])


class GrantIn(BaseModel):
    domain: str = Field(max_length=80)
    tool: str = Field(max_length=100)
    scope_kind: str = Field(max_length=20)
    scope: dict[str, Any] = Field(default_factory=dict)
    ttl_days: float = Field(default=grants.DEFAULT_TTL_DAYS, gt=0, le=grants.MAX_TTL_DAYS)
    max_uses_per_day: int = Field(default=grants.DEFAULT_MAX_USES, ge=1, le=grants.MAX_USES_CAP)
    device: str = Field(default="*", max_length=64)
    note: str = Field(default="", max_length=300)


class PlanStepIn(BaseModel):
    model_config = {"extra": "forbid"}                 # auto_approve / risk / grant keys are a 422, never ignored
    tool: str = Field(max_length=100)
    scope_kind: str = Field(max_length=20)
    scope: dict[str, Any] = Field(default_factory=dict)


class PlanGrantIn(BaseModel):
    model_config = {"extra": "forbid"}
    task_id: str = Field(min_length=1, max_length=100)
    steps: list[PlanStepIn] = Field(min_length=1, max_length=grants.PLAN_MAX_STEPS)
    ttl_minutes: float = Field(default=grants.PLAN_MAX_TTL_MINUTES, gt=0, le=grants.PLAN_MAX_TTL_MINUTES)
    max_uses: int = Field(default=grants.PLAN_DEFAULT_MAX_USES, ge=1, le=grants.PLAN_MAX_USES_CAP)
    note: str = Field(default="", max_length=300)


def _who(request: Request) -> str:
    p = getattr(request.state, "principal", None)
    return str(getattr(p, "user_id", None) or "owner")


def _wrap(fn):
    try:
        return fn()
    except grants.NotFound as e:
        raise HTTPException(404, str(e)) from e
    except grants.GrantRefused as e:
        raise HTTPException(403, str(e)) from e
    except (grants.GrantError, ValueError) as e:
        raise HTTPException(422, str(e)) from e


@router.get("")
async def list_grants(all: bool = False) -> JSONResponse:
    return JSONResponse({"grants": _wrap(lambda: grants.list_grants(include_inactive=all))})


@router.post("")
async def create_grant(body: GrantIn, request: Request) -> JSONResponse:
    g = _wrap(lambda: grants.create(body.domain, body.tool, body.scope_kind, body.scope, created_via="ui",
                                    created_by=_who(request), ttl_days=body.ttl_days,
                                    max_uses_per_day=body.max_uses_per_day, device=body.device, note=body.note,
                                    provenance={"via": "rest"}))
    return JSONResponse({"grant": g}, status_code=201)


@router.post("/plan")
async def create_plan_grant(body: PlanGrantIn, request: Request) -> JSONResponse:
    """A REST caller is a human (I3), so the context is untainted and ``created_by`` is the admin principal."""
    g = _wrap(lambda: grants.create_plan(body.task_id, [s.model_dump() for s in body.steps], created_by=_who(request),
                                         ttl_minutes=body.ttl_minutes, max_uses=body.max_uses, note=body.note,
                                         provenance={"via": "rest"}))
    return JSONResponse({"grant": g}, status_code=201)


@router.delete("/{grant_id}")
async def revoke_grant(grant_id: str, request: Request) -> JSONResponse:
    return JSONResponse({"grant": _wrap(lambda: grants.revoke(grant_id, by=_who(request)))})
