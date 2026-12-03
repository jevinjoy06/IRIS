"""REST routes for the Privacy center (NF-26). Owner only: every route except ``POST /mic_event`` needs the
``admin`` scope (an agent or plain client token gets 403). ``export`` carries sensitive text, so it also needs
``api_auth.require_sensitive_read`` (the owner). Included by server.py with the normal API auth.

``mic_event`` is the one write a voice client may make (client scope): wake time, device, transcript LENGTH and
whether a turn ran. Audio and text are never accepted or stored.
"""
from __future__ import annotations

import logging
import time

from fastapi import APIRouter, Depends, Query, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from hub import api_auth
from hub.privacy import egress, export, forget, inventory

log = logging.getLogger("iris.api_privacy")

router = APIRouter(prefix="/api/privacy")
_ADMIN = [Depends(api_auth.require_admin_auth)]


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ForgetBody(_Strict):
    minutes: int = Field(..., ge=1, le=forget.MAX_MINUTES)


class WipeBody(_Strict):
    confirm: str = Field(..., max_length=40)
    backup: bool = True


class MicEventBody(_Strict):
    device: str = Field("", max_length=80)
    transcript_len: int = Field(0, ge=0, le=100000)
    turn_ran: bool = False
    off_record: bool = False


def _refuse(e: Exception, status: int = 400) -> JSONResponse:
    return JSONResponse({"error": str(e)}, status_code=status)


@router.get("/inventory", dependencies=_ADMIN)
def get_inventory() -> JSONResponse:
    return JSONResponse(inventory.snapshot())


@router.get("/egress", dependencies=_ADMIN)
def get_egress(limit: int = Query(200, ge=1, le=1000), since_s: float = Query(0, ge=0)) -> JSONResponse:
    since = time.time() - since_s if since_s else 0.0
    return JSONResponse({"summary": egress.summary(since), "events": egress.ledger(limit, since)})


@router.get("/mic", dependencies=_ADMIN)
def get_mic(limit: int = Query(100, ge=1, le=1000)) -> JSONResponse:
    return JSONResponse({"events": inventory.mic_log(limit)})


@router.post("/mic_event")
def post_mic_event(body: MicEventBody) -> JSONResponse:
    ok = inventory.record_mic_event(body.device, body.transcript_len, body.turn_ran, body.off_record)
    return JSONResponse({"ok": ok}, status_code=200 if ok else 500)


@router.post("/forget", dependencies=_ADMIN)
def post_forget(body: ForgetBody) -> JSONResponse:
    try:
        return JSONResponse(forget.forget_last(body.minutes))
    except forget.PrivacyError as e:
        return _refuse(e)


@router.post("/export", dependencies=[Depends(api_auth.require_sensitive_read)])   # carries sensitive text
def post_export() -> Response:
    """The export zip, built in memory and returned; nothing is left on disk."""
    return Response(export.build_zip(), media_type="application/zip",
                    headers={"Content-Disposition": 'attachment; filename="iris-export.zip"',
                             "Cache-Control": "no-store"})


@router.post("/wipe", dependencies=_ADMIN)
def post_wipe(body: WipeBody) -> JSONResponse:
    try:
        return JSONResponse(forget.wipe(body.confirm, backup=body.backup))
    except forget.PrivacyError as e:
        return _refuse(e)
