"""R2-18 ``GET /api/today``: the owner's day in one read-only call. Admin scope, same as the other owner views."""
from __future__ import annotations

from fastapi import APIRouter, Depends
from fastapi.responses import JSONResponse

from hub import api_auth, today

router = APIRouter(prefix="/api/today", dependencies=[Depends(api_auth.require_admin_auth)])


@router.get("")
async def get_today() -> JSONResponse:
    return JSONResponse(await today.build())
