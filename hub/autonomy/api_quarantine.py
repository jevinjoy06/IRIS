"""REST for the memory quarantine (``/api/quarantine``); mounted by ``hub/autonomy/api.py``.

    GET  /api/quarantine[?status=]     list (default: quarantined)   normal API auth
    POST /api/quarantine/{id}/promote  -> fact, source=user_confirmed   admin (a human action, invariant I3)
    POST /api/quarantine/{id}/discard                                   admin

Content is returned as plain JSON text; clients must render it fenced as inert text (it came from an untrusted source).
"""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import JSONResponse

from hub.api_auth import require_autonomy_writer as require_admin_auth
from hub.autonomy import quarantine

router = APIRouter(prefix="/api/quarantine")
_ADMIN = [Depends(require_admin_auth)]


@router.get("", dependencies=_ADMIN)
async def list_items(status: str = "quarantined") -> JSONResponse:
    try:
        items = quarantine.list_items(None if status == "all" else status)
    except ValueError as e:
        raise HTTPException(422, str(e)) from e
    return JSONResponse({"items": items, "count": quarantine.count()})


def _decide(fn, item_id: int):
    try:
        return fn(item_id)
    except quarantine.NotFound as e:
        raise HTTPException(404, str(e)) from e
    except quarantine.NotPending as e:
        raise HTTPException(409, str(e)) from e


@router.post("/{item_id}/promote", dependencies=_ADMIN)
async def promote(item_id: int) -> JSONResponse:
    return JSONResponse({"ok": True, "fact_id": _decide(quarantine.promote, item_id)})


@router.post("/{item_id}/discard", dependencies=_ADMIN)
async def discard(item_id: int) -> JSONResponse:
    _decide(quarantine.discard, item_id)
    return JSONResponse({"ok": True})
