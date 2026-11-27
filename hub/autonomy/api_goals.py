"""REST for the goal store (``/api/goals``); mounted by ``hub/autonomy/api.py``.

    GET    /api/goals[?status=]        list                      (normal API auth)
    GET    /api/goals/{id}             goal + notes + runs       (normal API auth)
    GET    /api/goals/{id}/notes       notes                     (normal API auth)
    POST   /api/goals                  {title, spec?, budget?, check_back?}   admin; user-origin, starts active
    PATCH  /api/goals/{id}             {status?, title?, spec?, budget?, next_run_at?}   admin
    POST   /api/goals/{id}/notes       {text}                    admin; adds a user note

``status`` in PATCH is one of active (resume / accept a proposal), paused, cancelled, done. A move the state machine
forbids is 409; bad input is 422; an unknown goal 404. Writes require the ``admin`` scope (a human action).
"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from hub.api_auth import require_autonomy_writer as require_admin_auth
from hub.autonomy import goals

router = APIRouter(prefix="/api/goals")
_ADMIN = [Depends(require_admin_auth)]
_PATCHABLE_STATUS = ("active", "paused", "cancelled", "done")


class GoalIn(BaseModel):
    title: str = Field(max_length=goals.MAX_TITLE)
    spec: str = Field(default="", max_length=goals.MAX_SPEC)
    budget: dict[str, Any] | None = None
    check_back: list[Any] | None = None


class GoalPatch(BaseModel):
    status: str | None = None
    title: str | None = Field(default=None, max_length=goals.MAX_TITLE)
    spec: str | None = Field(default=None, max_length=goals.MAX_SPEC)
    budget: dict[str, Any] | None = None
    next_run_at: str | None = None


class NoteIn(BaseModel):
    text: str = Field(max_length=goals.MAX_NOTE)


def _wrap(fn):
    try:
        return fn()
    except goals.NotFound as e:
        raise HTTPException(404, str(e)) from e
    except goals.IllegalTransition as e:
        raise HTTPException(409, str(e)) from e
    except (goals.GoalError, ValueError) as e:
        raise HTTPException(422, str(e)) from e


@router.get("")
async def list_goals(status: str | None = None) -> JSONResponse:
    return JSONResponse({"goals": _wrap(lambda: goals.list_goals(status))})


@router.get("/{goal_id}")
async def get_goal(goal_id: str) -> JSONResponse:
    g = _wrap(lambda: goals.get(goal_id))
    return JSONResponse({"goal": g, "notes": goals.list_notes(goal_id), "runs": goals.list_runs(goal_id)})


@router.get("/{goal_id}/notes")
async def get_notes(goal_id: str) -> JSONResponse:
    _wrap(lambda: goals.get(goal_id))
    return JSONResponse({"notes": goals.list_notes(goal_id)})


@router.post("", dependencies=_ADMIN)
async def create_goal(body: GoalIn) -> JSONResponse:
    g = _wrap(lambda: goals.create(body.title, body.spec, origin="user", initiator="user", taint="none",
                                   budget=body.budget, check_back=body.check_back, provenance={"via": "rest"}))
    return JSONResponse({"goal": g}, status_code=201)


@router.patch("/{goal_id}", dependencies=_ADMIN)
async def patch_goal(goal_id: str, body: GoalPatch) -> JSONResponse:
    def run() -> dict:
        if body.status is not None:
            if body.status not in _PATCHABLE_STATUS:
                raise goals.GoalError(f"status must be one of {list(_PATCHABLE_STATUS)}")
            goals.transition(goal_id, body.status, actor="user", reason="rest")
        if body.title is None and body.spec is None and body.budget is None and body.next_run_at is None:
            return goals.get(goal_id)   # a pure status change (the goal may now be terminal, so no edit call)
        return goals.update(goal_id, title=body.title, spec=body.spec, budget=body.budget, next_run_at=body.next_run_at)
    return JSONResponse({"goal": _wrap(run)})


@router.post("/{goal_id}/clear-taint", dependencies=_ADMIN)
async def clear_goal_taint(goal_id: str, request: Request) -> JSONResponse:
    """Owner-only: the goal stops being treated as having seen untrusted content (R18 UI hook: a 'trust this goal' button)."""
    try:
        return JSONResponse({"goal": goals.clear_taint(goal_id, actor=f"user:{getattr(request.state.principal, 'user_id', None) or 'owner'}")})
    except goals.NotFound:
        raise HTTPException(404, "no such goal") from None


@router.post("/{goal_id}/notes", dependencies=_ADMIN, status_code=201)
async def add_note(goal_id: str, body: NoteIn) -> JSONResponse:
    return JSONResponse({"note": _wrap(lambda: goals.add_note(goal_id, "user", body.text))}, status_code=201)
