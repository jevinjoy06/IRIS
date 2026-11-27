"""REST routes for scenes (owner-defined routines). Owner only (``admin`` scope): the Scenes view lists, drafts,
approves and deletes. Approval is deliberately NOT available to the model: ``scene_draft_from_text`` only drafts.
Running a scene happens through the ``scene_run`` tool (attended, gated); there is no run route here.
"""
from __future__ import annotations

from fastapi import APIRouter, Depends
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from hub import api_auth
from hub.scenes import store

router = APIRouter(prefix="/api/scenes", dependencies=[Depends(api_auth.require_admin_auth)])


class DraftBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(..., min_length=1, max_length=store.MAX_NAME)
    steps: list[dict] = Field(..., min_length=1, max_length=store.MAX_STEPS)
    phrase: str | None = Field(None, max_length=80)


def _public(s: dict) -> dict:
    return {k: s[k] for k in ("name", "title", "phrase", "status", "steps", "last_run", "last_status",
                              "needs_review", "updated")}


@router.get("")
def list_scenes() -> JSONResponse:
    return JSONResponse({"scenes": [_public(s) for s in store.list_scenes()]})


@router.post("")
def save_draft(body: DraftBody) -> JSONResponse:
    try:
        return JSONResponse(_public(store.save_draft(body.name, body.steps, body.phrase)))
    except store.SceneError as e:
        return JSONResponse({"error": str(e)}, status_code=400)


@router.post("/{name}/approve")
def approve(name: str) -> JSONResponse:
    try:
        return JSONResponse(_public(store.approve(name)))
    except store.SceneError as e:
        return JSONResponse({"error": str(e)}, status_code=404 if "no such" in str(e) else 400)


@router.delete("/{name}")
def delete(name: str) -> JSONResponse:
    if not store.delete(name):
        return JSONResponse({"error": "no such scene"}, status_code=404)
    return JSONResponse({"ok": True})
