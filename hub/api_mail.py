"""R2-03 M3: REST for the Mail view. Owner only (``admin`` scope).

* ``GET  /api/mail/triage``                 unified Gmail + Outlook inbox in buckets (urgent / needs_reply / fyi / bulk).
  Read-only. Deterministic by default; ``?model=true`` adds the fast-role label (no tools; it can never hide an urgent
  thread). Local-only mode contacts no provider and says so in ``notes``. Thread text is third-party: ``untrusted``.
* ``GET  /api/mail/drafts``                 saved reply drafts (previews only).
* ``POST /api/mail/drafts/{id}/discard``    drop a draft the owner does not want. Sending is NEVER done here: it only
  happens through the batch confirm card, which freezes the rows first.
"""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import JSONResponse

from hub import api_auth
from hub.mail import drafts, triage, unify

router = APIRouter(prefix="/api/mail", dependencies=[Depends(api_auth.require_admin_auth)])


@router.get("/triage")
async def get_triage(limit: int = Query(60, ge=1, le=unify.MAX_THREADS), model: bool = False) -> JSONResponse:
    got = await unify.fetch_unified(limit=limit)
    out = await triage.triage(got["threads"], use_model=model)
    out["notes"] = got["notes"]
    return JSONResponse(out)


@router.get("/drafts")
def list_drafts(status: str | None = None, limit: int = Query(50, ge=1, le=200)) -> JSONResponse:
    if status is not None and status not in ("draft", "pushed", "sent", "failed", "discarded"):
        raise HTTPException(422, "unknown status")
    return JSONResponse({"drafts": [drafts.public(d) for d in drafts.list_drafts(status, limit)]})


@router.post("/drafts/{draft_id}/discard")
def discard_draft(draft_id: str) -> JSONResponse:
    res = drafts.discard(draft_id)
    if not res.get("ok"):
        raise HTTPException(404, res.get("error") or "no such draft")
    return JSONResponse(res)
