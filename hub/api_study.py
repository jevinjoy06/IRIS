"""Read-mostly REST routes for the Courses and Cards views. Owner only (``admin`` scope).

Courses are read-only here. Draft flashcards are reviewed by the owner: approving (draft -> active) or rejecting
(delete) is an explicit owner click on an admin-scoped route, the REST twin of the ``cards_approve`` tool gate.
The model can never reach these routes.
"""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from hub import api_auth
from hub.study import assignments, cards, courses, sessions

router = APIRouter(prefix="/api/study", dependencies=[Depends(api_auth.require_admin_auth)])


class ReviewBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: str = Field(..., pattern="^(approve|reject)$")
    ids: list[int] = Field(..., min_length=1, max_length=200)


@router.get("/courses")
def list_courses() -> JSONResponse:
    out = [{**c, "facts": courses.get_facts(c["id"])} for c in courses.list_courses()]
    return JSONResponse({"courses": out, "week": sessions.weekly_totals()})


@router.get("/cards")
def list_cards() -> JSONResponse:
    return JSONResponse({"decks": cards.deck_counts(), "drafts": cards.list_drafts()})


@router.post("/cards/review")
def review(body: ReviewBody) -> JSONResponse:
    n = cards.approve(body.ids) if body.action == "approve" else cards.reject(body.ids)
    return JSONResponse({"ok": True, "changed": n})


class AssignmentBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    title: str = Field(..., min_length=1, max_length=160)
    course: str = Field("", max_length=60)
    due: str = Field(..., min_length=8, max_length=40)       # ISO 8601; a zone-less value is read as UTC, so send an offset
    notes: str = Field("", max_length=500)


class AssignmentUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    status: str | None = Field(None, pattern="^(open|done|dismissed)$")
    due: str | None = Field(None, min_length=8, max_length=40)
    title: str | None = Field(None, min_length=1, max_length=160)


@router.get("/assignments")
def list_assignments(days: int | None = Query(None, ge=1, le=366)) -> JSONResponse:
    return JSONResponse({"assignments": assignments.list_open(days=days)})


@router.post("/assignments")
def add_assignment(body: AssignmentBody) -> JSONResponse:
    res = assignments.add_manual(body.title, body.course, body.due, notes=body.notes)
    if not res.get("ok"):
        raise HTTPException(422, res.get("error") or "not valid")
    return JSONResponse(res)


@router.post("/assignments/{aid}")
def update_assignment(aid: int, body: AssignmentUpdate) -> JSONResponse:
    # The owner's own click on an admin-scoped route (the REST twin of the assignment_update tool); local data only.
    res = assignments.update(aid, status=body.status, due=body.due, title=body.title)
    if not res.get("ok"):
        raise HTTPException(404 if "no assignment" in str(res.get("error")) else 422, res.get("error") or "not valid")
    return JSONResponse(res)
