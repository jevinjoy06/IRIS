"""BR-06: see / clear the rolling summary of a conversation (owner auth; mounted behind the API auth dependency)."""
from __future__ import annotations

from fastapi import APIRouter
from fastapi.responses import JSONResponse

from hub import summarize

router = APIRouter(prefix="/api/conversations")


@router.get("/{session_id}/summary")
def get_summary(session_id: str) -> JSONResponse:
    if not 0 < len(session_id) <= 100:
        return JSONResponse({"error": "bad session id"}, status_code=400)
    got = summarize.get(session_id)
    return JSONResponse({"enabled": summarize.enabled(), "summary": got["summary"] if got else None,
                         "covered_turns": got["covered_turns"] if got else 0,
                         "updated_at": got["updated_at"] if got else None})


@router.delete("/{session_id}/summary")
def clear_summary(session_id: str) -> JSONResponse:
    if not 0 < len(session_id) <= 100:
        return JSONResponse({"error": "bad session id"}, status_code=400)
    return JSONResponse({"cleared": summarize.clear(session_id)})
