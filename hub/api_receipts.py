"""R3-07b: the facts the last answer of a conversation used, for the UI "memory" chip. IDs and provenance come
from ``memory.turn_facts`` (archived, expired and quality-suspect facts are already dropped); the text goes
through the same allow-pattern/redaction as the spoken receipt, so a secret-looking fact shows as a neutral
phrase. Owner auth only (the router is mounted behind the API auth dependency)."""
from __future__ import annotations

from fastapi import APIRouter
from fastapi.responses import JSONResponse

from hub import memory
from hub.agent import receipts

router = APIRouter(prefix="/api/conversations")

MAX_CHIPS = 8


@router.get("/{session_id}/facts_used")
def facts_used(session_id: str) -> JSONResponse:
    if not 0 < len(session_id) <= 100:
        return JSONResponse({"error": "bad session id"}, status_code=400)
    try:
        rows = memory.turn_facts(session_id)[:MAX_CHIPS]
    except Exception:  # noqa: BLE001 - a chip is a nicety: no chip, never an error page
        rows = []
    return JSONResponse({"facts_used": [
        {"id": int(f["id"]), "text": receipts._speakable(f.get("content")), "provenance": receipts._provenance(f)}
        for f in rows]})
