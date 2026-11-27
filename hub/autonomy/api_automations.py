"""REST for trigger rules / automations (``/api/automations``); mounted by ``hub/autonomy/api.py``.

    GET    /api/automations[?status=]       list                                  (normal API auth)
    GET    /api/automations/{id}            rule                                  (normal API auth)
    GET    /api/automations/{id}/fires      recent fire rows                      (normal API auth)
    POST   /api/automations                 {rule spec, enabled?}                 admin; user-origin, untainted
    POST   /api/automations/{id}/enable     {confirm_name?}                       admin; tainted rule needs its typed name
    POST   /api/automations/{id}/disable                                          admin
    DELETE /api/automations/{id}                                                  admin

Writes are human actions (invariant I3). The REST body can never set ``taint``, ``origin`` or ``status``: a rule made
here is user-origin and untainted; rules proposed by the agent or from tainted context are created in code, as ``proposed``.
"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from hub.api_auth import require_autonomy_writer as require_admin_auth
from hub.autonomy import triggers

router = APIRouter(prefix="/api/automations")
_ADMIN = [Depends(require_admin_auth)]


class RuleIn(BaseModel):
    model_config = ConfigDict(extra="forbid")     # taint / origin / status are not settable here
    name: str = Field(max_length=triggers.MAX_NAME)
    source: str = Field(max_length=20)
    match: dict[str, Any] | None = None
    cron: str | None = Field(default=None, max_length=60)
    at: str | None = Field(default=None, max_length=40)
    threshold: dict[str, Any] | None = None
    conditions: list[dict[str, Any]] | None = None
    action: dict[str, Any]
    goal_template: dict[str, Any] | None = None
    limits: dict[str, Any] | None = None
    enabled: bool = True


class EnableIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    confirm_name: str | None = Field(default=None, max_length=triggers.MAX_NAME)


def _who(request: Request) -> str:
    p = getattr(request.state, "principal", None)
    return str(getattr(p, "user_id", None) or "owner")


def _wrap(fn):
    try:
        return fn()
    except triggers.NotFound as e:
        raise HTTPException(404, str(e)) from e
    except triggers.IllegalTransition as e:
        raise HTTPException(409, str(e)) from e
    except triggers.NeedsConfirmation as e:
        raise HTTPException(428, str(e)) from e
    except triggers.TriggerError as e:
        raise HTTPException(422, str(e)) from e


@router.get("")
async def list_rules(status: str | None = None) -> JSONResponse:
    return JSONResponse({"rules": _wrap(lambda: triggers.list_rules(status))})


@router.get("/{rule_id}")
async def get_rule(rule_id: str) -> JSONResponse:
    return JSONResponse({"rule": _wrap(lambda: triggers.get_rule(rule_id))})


@router.get("/{rule_id}/fires")
async def fires(rule_id: str, limit: int = 100) -> JSONResponse:
    _wrap(lambda: triggers.get_rule(rule_id))
    return JSONResponse({"fires": triggers.list_fires(rule_id, max(1, min(limit, 500)))})


@router.post("", dependencies=_ADMIN)
async def create_rule(body: RuleIn, request: Request) -> JSONResponse:
    spec = body.model_dump(exclude={"enabled"}, exclude_none=True)
    rule = _wrap(lambda: triggers.create_rule(spec, origin="user", created_via="rest", taint="none",
                                              provenance={"via": "rest", "by": _who(request)}, enabled=body.enabled))
    return JSONResponse({"rule": rule}, status_code=201)


@router.post("/{rule_id}/enable", dependencies=_ADMIN)
async def enable(rule_id: str, body: EnableIn | None = None) -> JSONResponse:
    name = body.confirm_name if body else None
    return JSONResponse({"rule": _wrap(lambda: triggers.set_status(rule_id, "enabled", confirm_name=name, reason="rest"))})


@router.post("/{rule_id}/disable", dependencies=_ADMIN)
async def disable(rule_id: str) -> JSONResponse:
    return JSONResponse({"rule": _wrap(lambda: triggers.set_status(rule_id, "disabled", reason="rest"))})


@router.delete("/{rule_id}", dependencies=_ADMIN)
async def delete(rule_id: str) -> JSONResponse:
    return JSONResponse({"rule": _wrap(lambda: triggers.set_status(rule_id, "deleted", reason="rest"))})
