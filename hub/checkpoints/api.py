"""REST for file snapshots; mounted by ``hub/autonomy/api.py`` (so behind ``auth.require_api_auth``).

    GET    /api/checkpoints?limit=         list (api auth)
    GET    /api/checkpoints/{id}           entries + live preview + preview_hash (api auth)
    POST   /api/checkpoints/{id}/rollback  {paths?, force?, preview_hash}   writer scope; the one-click, attended
    POST   /api/checkpoints/{id}/pin       {days<=30}                       writer scope
    DELETE /api/checkpoints/{id}           discard early                    writer scope
    DELETE /api/checkpoints                clear all snapshots              writer scope

A REST caller holding a writer credential is the owner acting on screen, so the rollback runs ``attended``. The
rollback needs the ``preview_hash`` from the GET: the owner approves exactly the preview they saw (409 otherwise).
"""
from __future__ import annotations

import asyncio

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from hub import events
from hub.api_auth import require_admin_auth, require_autonomy_writer
from hub.checkpoints import rollback, store

router = APIRouter(prefix="/api/checkpoints")


class RollbackIn(BaseModel):
    preview_hash: str = Field(min_length=64, max_length=64)
    paths: list[str] | None = Field(default=None, max_length=rollback.MAX_PATHS)
    force: list[str] = Field(default_factory=list, max_length=rollback.MAX_PATHS)


class PinIn(BaseModel):
    days: int = Field(default=store.PIN_MAX_DAYS, ge=1, le=store.PIN_MAX_DAYS)


def _public(cp: dict) -> dict:
    return {k: cp[k] for k in ("id", "status", "kind", "created_at", "closed_at", "expires_at", "pinned", "bytes",
                               "entries", "uncovered", "parent_id")}


def _bad_id(cp_id: str) -> None:
    try:
        store.valid_id(cp_id)
    except store.StoreError:
        raise HTTPException(404, "no such snapshot") from None


@router.get("", dependencies=[Depends(require_admin_auth)])
async def list_all(limit: int = 20) -> JSONResponse:
    rows = await asyncio.to_thread(store.list_checkpoints, limit)
    return JSONResponse({"checkpoints": [_public(r) for r in rows], "store_bytes": await asyncio.to_thread(store.store_bytes),
                         "enabled": store.enabled()})


@router.get("/{cp_id}", dependencies=[Depends(require_admin_auth)])
async def one(cp_id: str) -> JSONResponse:
    _bad_id(cp_id)
    try:
        pv = await asyncio.to_thread(rollback.preview, cp_id)
    except rollback.RollbackError as e:
        raise HTTPException(404, str(e)) from None
    return JSONResponse(pv)


@router.post("/{cp_id}/rollback", dependencies=[Depends(require_autonomy_writer)])
async def do_rollback(cp_id: str, body: RollbackIn) -> JSONResponse:
    _bad_id(cp_id)
    try:
        res = await asyncio.to_thread(rollback.run, cp_id, body.paths, body.force,
                                      preview_hash=body.preview_hash, attended=True)
    except rollback.PreviewChanged as e:
        raise HTTPException(409, str(e)) from None
    except rollback.RollbackRefused as e:
        raise HTTPException(403, str(e)) from None
    except rollback.RollbackError as e:
        raise HTTPException(409, str(e)) from None
    events.emit_activity("signal", f"Rolled back {res['restored'] + res['removed']} file(s)",
                         data={"event": "checkpoint_rolled_back", "checkpoint_id": cp_id, "restored": res["restored"], "removed": res["removed"]})
    return JSONResponse(res)


@router.post("/{cp_id}/pin", dependencies=[Depends(require_autonomy_writer)])
async def do_pin(cp_id: str, body: PinIn) -> JSONResponse:
    _bad_id(cp_id)
    if await asyncio.to_thread(store.get, cp_id) is None:
        raise HTTPException(404, "no such snapshot")
    await asyncio.to_thread(store.pin, cp_id, body.days)
    return JSONResponse({"ok": True, "id": cp_id, "days": body.days})


@router.delete("/{cp_id}", dependencies=[Depends(require_autonomy_writer)])
async def do_discard(cp_id: str) -> JSONResponse:
    _bad_id(cp_id)
    if not await asyncio.to_thread(store.discard, cp_id):
        raise HTTPException(404, "no such snapshot")
    return JSONResponse({"ok": True})


@router.delete("", dependencies=[Depends(require_autonomy_writer)])
async def clear_all() -> JSONResponse:
    return JSONResponse({"ok": True, "cleared": await asyncio.to_thread(store.clear_all)})
