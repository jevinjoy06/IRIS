"""R2-05 A3: assignment REST routes (list / add / update). Admin only, temp DB, no network."""
import time

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from hub import api_auth
from hub.api_study import router
from hub.study import assignments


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


def _iso(days):
    return time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime(time.time() + days * 86400))


def test_admin_only():
    c = _app(admin=False)
    assert c.get("/api/study/assignments").status_code == 403
    assert c.post("/api/study/assignments", json={"title": "x", "due": _iso(1)}).status_code == 403
    assert c.post("/api/study/assignments/1", json={"status": "done"}).status_code == 403


def test_add_list_update_roundtrip():
    c = _app()
    a = c.post("/api/study/assignments", json={"title": "Lab report 4", "course": "CHEM", "due": _iso(2)}).json()
    assert a["ok"] and a["created"]
    rows = c.get("/api/study/assignments").json()["assignments"]
    assert [r["title"] for r in rows] == ["Lab report 4"] and rows[0]["source"] == "manual"
    assert c.post(f"/api/study/assignments/{a['id']}", json={"status": "done"}).json() == {"ok": True}
    assert c.get("/api/study/assignments").json()["assignments"] == []
    assert c.post(f"/api/study/assignments/{a['id']}", json={"status": "open"}).json()["ok"]
    assert len(c.get("/api/study/assignments").json()["assignments"]) == 1


def test_same_assignment_twice_is_not_duplicated():
    c = _app()
    due = _iso(2)
    first = c.post("/api/study/assignments", json={"title": "Essay", "course": "ENG", "due": due}).json()
    again = c.post("/api/study/assignments", json={"title": "essay", "course": "eng", "due": due}).json()
    assert first["id"] == again["id"] and again["created"] is False


def test_days_window_limits_the_list():
    c = _app()
    c.post("/api/study/assignments", json={"title": "Soon", "due": _iso(1)})
    c.post("/api/study/assignments", json={"title": "Later", "due": _iso(30)})
    soon = c.get("/api/study/assignments?days=7").json()["assignments"]
    assert [r["title"] for r in soon] == ["Soon"]
    assert c.get("/api/study/assignments?days=0").status_code == 422


def test_bad_input_is_rejected():
    c = _app()
    assert c.post("/api/study/assignments", json={"title": "x", "due": "not a date at all"}).status_code == 422
    assert c.post("/api/study/assignments", json={"title": "", "due": _iso(1)}).status_code == 422
    assert c.post("/api/study/assignments", json={"title": "x", "due": _iso(1), "extra": 1}).status_code == 422
    assert c.post("/api/study/assignments/1", json={"status": "deleted"}).status_code == 422
    assert c.post("/api/study/assignments/999", json={"status": "done"}).status_code == 404
    assert assignments.list_open() == []
