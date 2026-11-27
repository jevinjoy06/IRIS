"""Read-only REST status for ME-01 semantic memory. Included by server.py with the API auth dependency, like api_proactive.

Never returns memory text; counts, model id and a reason string only. There is deliberately no write route: the only switch is
the ``semantic_memory_enabled`` setting.
"""
from __future__ import annotations

from fastapi import APIRouter
from fastapi.responses import JSONResponse

from hub import semantic

router = APIRouter(prefix="/api")


@router.get("/semantic/status")
async def semantic_status() -> JSONResponse:
    return JSONResponse(semantic.status())
