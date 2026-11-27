"""Courses / Cards REST routes: admin only; draft review changes only drafts. Temp DB, no model."""
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from hub import api_auth
from hub.api_study import router
from hub.study import cards, courses


@pytest.fixture(autouse=True)
def _db(temp_db):
    yield


def _app(admin=True):
    app = FastAPI()
    app.include_router(router)
    scopes = frozenset({"client", "admin"} if admin else {"client"})

    @app.middleware("http")
    async def _principal(request, call_next):
        request.state.principal = api_auth.Principal("u", "owner", scopes, "legacy")
        return await call_next(request)
    return TestClient(app)


def test_admin_only():
    c = _app(admin=False)
    assert c.get("/api/study/courses").status_code == 403
    assert c.get("/api/study/cards").status_code == 403
    assert c.post("/api/study/cards/review", json={"action": "approve", "ids": [1]}).status_code == 403


def test_courses_listing():
    courses.add_course("CS101", "Intro")
    r = _app().get("/api/study/courses").json()
    assert r["courses"][0]["code"] == "CS101" and r["courses"][0]["facts"] == []
    assert "total_minutes" in r["week"]


def test_review_cards():
    cards.add_cards("bio", [("a", "b"), ("c", "d")], origin="model")
    c = _app()
    drafts = c.get("/api/study/cards").json()["drafts"]
    assert len(drafts) == 2
    assert c.post("/api/study/cards/review", json={"action": "approve", "ids": [drafts[0]["id"]]}).json()["changed"] == 1
    assert c.post("/api/study/cards/review", json={"action": "reject", "ids": [drafts[1]["id"]]}).json()["changed"] == 1
    assert c.get("/api/study/cards").json()["drafts"] == []
    assert c.post("/api/study/cards/review", json={"action": "nuke", "ids": [1]}).status_code == 422
