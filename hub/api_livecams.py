"""REST for the live view picker (docs/LIVE-VIEW.md). Owner (``admin`` scope) only.

* ``GET  /api/livecams``         catalog metadata for the in-app player + the origins its frames/media may load.
* ``POST /api/livecams/custom``  add an owner stream entry. ``confirm_host`` must equal the entry's host (the UI shows a
  confirmation card first); until then the entry is stored but not offered and its host is not in the CSP.
The hub serves metadata only: it never fetches or relays a public stream.
"""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from hub import api_auth, livecams

router = APIRouter(prefix="/api/livecams", dependencies=[Depends(api_auth.require_admin_auth)])


class CustomEntry(BaseModel):
    entry: dict
    confirm_host: str | None = None


@router.get("")
def get_catalog() -> dict:
    ents = livecams.catalog()
    return {"cams": [livecams.public_fields(e) for e in ents], "origins": livecams.origins(ents)}


@router.post("/custom")
def add_custom(body: CustomEntry) -> dict:
    try:
        res = livecams.add_owner_entry(body.entry)
        if res["needs_confirmation"]:
            if body.confirm_host != res["host"]:
                return {**res, "active": False, "message": f"Confirm the host {res['host']} to turn this entry on."}
            livecams.confirm_host(res["host"])
    except livecams.CatalogError as e:
        raise HTTPException(status_code=422, detail=str(e)) from e
    return {**res, "active": True}
