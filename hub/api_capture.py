"""R2-02 quick capture REST: ``POST /api/capture``, ``GET /api/capture/inbox``, ``POST /api/capture/{id}/undo``.

Owner (admin scope) only. Same core as the ``capture`` tool; routing goes through the normal risk gate.
"""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from hub import api_auth
from hub.capture import route, store
from hub.tools import capture_tools

router = APIRouter(prefix="/api/capture", dependencies=[Depends(api_auth.require_admin_auth)])


class CaptureBody(BaseModel):
    text: str = Field(min_length=1, max_length=store.MAX_TEXT)
    source: str = "api"


@router.post("")
async def post_capture(body: CaptureBody) -> JSONResponse:
    if not body.text.strip():
        raise HTTPException(422, "text is empty")
    row = await capture_tools.capture_text(body.text, body.source if body.source in store.SOURCES else "api")
    return JSONResponse({"ok": row["status"] == "routed", "capture": row})


@router.get("/inbox")
async def get_inbox(limit: int = 50, status: str | None = None) -> JSONResponse:
    if status is not None and status not in store.STATUSES:
        raise HTTPException(422, "unknown status")
    rows = store.list_recent(limit, status)
    return JSONResponse({"captures": [capture_tools.public(r) for r in rows]})


@router.post("/{capture_id}/undo")
async def post_undo(capture_id: int) -> JSONResponse:
    try:
        row = await capture_tools.undo_capture(capture_id)
    except route.RouteError as e:
        raise HTTPException(404, str(e)) from e
    return JSONResponse({"ok": row["status"] == "undone", "capture": row})
