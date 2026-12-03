"""R3-07b: the facts the last answer of a conversation used, for the UI "memory" chip. IDs and provenance come
from ``memory.turn_facts`` (archived, expired and quality-suspect facts are already dropped); the text goes
through the same allow-pattern/redaction as the spoken receipt, so a secret-looking fact shows as a neutral
phrase. Any signed-in client (the router is mounted behind the API auth dependency), but the text of a sensitive
fact goes only to the owner (``api_auth.can_read_sensitive``)."""
from __future__ import annotations

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from hub import api_auth, memory
from hub.agent import receipts

router = APIRouter(prefix="/api/conversations")

MAX_CHIPS = 8


@router.get("/{session_id}/facts_used")
def facts_used(session_id: str, request: Request) -> JSONResponse:
    if not 0 < len(session_id) <= 100:
        return JSONResponse({"error": "bad session id"}, status_code=400)
    try:
        rows = memory.turn_facts(session_id)[:MAX_CHIPS]
    except Exception:  # noqa: BLE001 - a chip is a nicety: no chip, never an error page
        rows = []
    owner = api_auth.can_read_sensitive(getattr(request.state, "principal", None))
    return JSONResponse({"facts_used": [_chip(f, owner) for f in rows]})


def _chip(f: dict, owner: bool) -> dict:
    hidden = not owner and memory.is_sensitive(f)
    chip = {"id": int(f["id"]), "provenance": receipts._provenance(f),
            "text": memory.SENSITIVE_HIDDEN if hidden else receipts._speakable(f.get("content"))}
    return {**chip, "redacted": True} if hidden else chip
