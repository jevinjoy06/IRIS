"""Read-only REST status for ME-04 memory upkeep (counts and run ids only, never memory text). Included by server.py with
the API auth dependency. There is deliberately no write route: the switches are the ``memory_upkeep_*`` settings (admin)
and the CLI ``python -m hub memory upkeep``."""
from __future__ import annotations

from fastapi import APIRouter
from fastapi.responses import JSONResponse

from hub import memory_upkeep

router = APIRouter(prefix="/api")


@router.get("/memory/upkeep/status")
async def upkeep_status() -> JSONResponse:
    return JSONResponse(memory_upkeep.status())
