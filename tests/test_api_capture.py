"""R2-02 Q2: capture API + tools. Temp DB, temp vault, fake `call`; no network, no real accounts."""
import asyncio

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from hub import api_auth
from hub.agent import risk
from hub.api_capture import router
from hub.capture import store
from hub.connectors import egress
from hub.connectors.notes import vault
from hub.tools import capture_tools, extra


@pytest.fixture(autouse=True)
def _env(temp_db, tmp_path, monkeypatch):
    v = tmp_path / "notes" / "vault"
    v.mkdir(parents=True)
    monkeypatch.setattr(vault, "CONFIG_PATH", tmp_path / "notes_vault.json")
    vault.save_config({"vault": str(v), "standing_write_folders": [], "daily_folder": "Daily"})
    monkeypatch.delenv("IRIS_NOTES_VAULT", raising=False)
    monkeypatch.setattr(egress, "local_only", lambda: False)
    monkeypatch.setattr(capture_tools, "available_providers", lambda: set())   # vault only unless a test says so
    vault._recent_writes.clear()
    yield v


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
    assert c.post("/api/capture", json={"text": "x"}).status_code == 403
    assert c.get("/api/capture/inbox").status_code == 403
    assert c.post("/api/capture/1/undo").status_code == 403


def test_post_inbox_undo_roundtrip(_env):
    c = _app()
    r = c.post("/api/capture", json={"text": "lab report due thu 5pm"}).json()
    assert r["ok"] and r["capture"]["kind"] == "task" and r["capture"]["target"] == "vault"
    cid = r["capture"]["id"]
    inbox = c.get("/api/capture/inbox").json()["captures"]
    assert [x["id"] for x in inbox] == [cid] and inbox[0]["status"] == "routed"
    assert f"^cap{cid}" in (_env / "Inbox" / "Captures.md").read_text(encoding="utf-8")
    u = c.post(f"/api/capture/{cid}/undo").json()
    assert u["ok"] and u["capture"]["status"] == "undone"
    assert f"^cap{cid}" not in (_env / "Inbox" / "Captures.md").read_text(encoding="utf-8")


def test_validation():
    c = _app()
    assert c.post("/api/capture", json={"text": ""}).status_code == 422
    assert c.post("/api/capture", json={"text": "   "}).status_code == 422
    assert c.post("/api/capture", json={"text": "x" * 1001}).status_code == 422
    assert c.get("/api/capture/inbox?status=bogus").status_code == 422
    assert c.post("/api/capture/999/undo").status_code == 404


def test_unknown_source_is_api():
    c = _app()
    r = c.post("/api/capture", json={"text": "buy milk", "source": "evil"}).json()
    assert r["capture"]["source"] == "api"


def test_cloud_failure_keeps_text_and_reports():
    async def refuse(tool, args):
        return {"ok": False, "error": "needs confirmation"}
    row = asyncio.run(capture_tools.capture_text("buy milk tomorrow", call=refuse, available={"google"}))
    assert row["status"] == "failed" and "needs confirmation" in row["error"]
    assert store.get(row["id"])["text"] == "buy milk tomorrow"


def test_local_only_stays_in_vault(monkeypatch):
    monkeypatch.setattr(egress, "local_only", lambda: True)
    seen = []

    async def call(tool, args):
        seen.append(tool)
        return {"ok": True}
    row = asyncio.run(capture_tools.capture_text("buy milk tomorrow", call=call, available={"google", "microsoft"}))
    assert row["target"] == "vault" and seen == []


def test_attendee_event_never_invites():
    seen = []

    async def call(tool, args):
        seen.append(tool)
        return {"ok": True}
    row = asyncio.run(capture_tools.capture_text("lunch with sam@example.com fri 12pm", call=call,
                                                 available={"google"}))
    assert row["target"] == "vault" and seen == []


def test_tools_run_and_registered():
    out = asyncio.run(capture_tools.run("capture", {"text": "idea: robot arm"}))
    assert out["ok"] and out["capture"]["kind"] == "note"
    assert asyncio.run(capture_tools.run("capture", {"text": " "}))["ok"] is False
    lst = asyncio.run(capture_tools.run("capture_list", {"limit": "bad"}))
    assert lst["ok"] and len(lst["captures"]) == 1
    assert {"capture", "capture_list"} <= extra.EXTRA_TOOL_NAMES
    assert risk.assess("capture_list", {})[0] == "none"
    assert egress.BUILTIN_EGRESS["capture"] == "local"
