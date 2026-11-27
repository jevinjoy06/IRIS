"""REST for approvals (``/api/approvals``); mounted by ``hub/autonomy/api.py`` (one include line, hand-off to R17).

    GET  /api/approvals[?status=&limit=]     list                    admin
    GET  /api/approvals/{id}                 one                     admin
    POST /api/approvals/{id}/decide          {approve: bool}         admin; a human answer (I3)

Admin only on every route (a card carries args and provenance). ``approve`` must be literally ``true`` to approve.
Unknown id 404; already decided / not pending 409; expired 410; bad input 422.
"""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, StrictBool

from hub.api_auth import require_autonomy_writer as require_admin_auth
from hub.autonomy import approvals

router = APIRouter(prefix="/api/approvals", dependencies=[Depends(require_admin_auth)])


class DecideIn(BaseModel):
    approve: StrictBool


def decider_id(principal: object) -> str:
    """Stable decided_by label from an authenticated principal."""
    uid = getattr(principal, "user_id", None) or getattr(principal, "via", None) or "admin"
    return f"user:{uid}"


@router.get("")
async def list_approvals(status: str | None = None, limit: int = 100) -> JSONResponse:
    try:
        return JSONResponse({"approvals": approvals.list_approvals(status, limit)})
    except ValueError as e:
        raise HTTPException(422, str(e)) from e


@router.get("/{approval_id}")
async def get_approval(approval_id: str) -> JSONResponse:
    try:
        return JSONResponse({"approval": approvals.get(approval_id)})
    except approvals.NotFound as e:
        raise HTTPException(404, str(e)) from e


@router.post("/{approval_id}/decide")
async def decide(approval_id: str, body: DecideIn, request: Request) -> JSONResponse:
    principal = getattr(request.state, "principal", None)
    try:
        row = approvals.decide(approval_id, body.approve is True, decider_id(principal))
    except approvals.NotFound as e:
        raise HTTPException(404, str(e)) from e
    except approvals.IllegalState as e:
        raise HTTPException(409, str(e)) from e
    except approvals.Refused as e:
        raise HTTPException(410, str(e)) from e
    except ValueError as e:
        raise HTTPException(422, str(e)) from e
    return JSONResponse({"approval": row})
