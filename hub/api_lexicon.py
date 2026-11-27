"""REST for the personal lexicon's pronunciations (R3-10b "say it like this"). Reads need the ordinary API token
(the voice client fetches them); writes are owner actions and need the admin scope. Owner-typed text only."""
from __future__ import annotations

from fastapi import APIRouter, Depends
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from hub import api_auth, lexicon

router = APIRouter(prefix="/api/lexicon")


class SpokenBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    written: str = Field(..., min_length=2, max_length=80)
    spoken: str = Field("", max_length=lexicon.MAX_SPOKEN)   # empty clears the override


@router.get("/pronunciations")
def pronunciations() -> JSONResponse:
    return JSONResponse({"pronunciations": lexicon.pronunciations()})


@router.get("")
def entries() -> JSONResponse:
    return JSONResponse({"entries": lexicon.entries()})


@router.put("/pronunciations", dependencies=[Depends(api_auth.require_admin_auth)])
def put_pronunciation(body: SpokenBody) -> JSONResponse:
    if not lexicon.set_spoken(body.written, body.spoken):
        return JSONResponse({"error": "could not store that pronunciation"}, status_code=400)
    return JSONResponse({"ok": True, "pronunciations": lexicon.pronunciations()})
