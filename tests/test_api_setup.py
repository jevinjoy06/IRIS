"""R2-12 W1: first-run setup API. Doctor and Ollama are faked; temp DB; no network."""
import json

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from hub import api_auth, api_setup, memory
from hub.connectors import egress
from hub.doctor import Check


@pytest.fixture(autouse=True)
def _env(temp_db, monkeypatch):
    monkeypatch.setattr(egress, "local_only", lambda: False)
    monkeypatch.setattr(api_setup, "allowed_models", lambda: {"qwen3:8b", "llama3.1:8b"})
    monkeypatch.setattr(api_setup.doctor, "load_env", lambda root: {})
    monkeypatch.setattr(api_setup, "CHECKS", lambda: [
        Check("Python", "PASS", "3.13"), Check("Ollama", "FAIL", "not reachable", "ollama serve"),
        Check("Model: fast", "WARN", "x", "ollama pull x"), Check("Google", "INFO", "off"),
        Check("Mystery", "PASS", "?")])
    yield
    monkeypatch.setattr(api_setup, "PULL", None)


def _client(admin=True):
    app = FastAPI()
    app.include_router(api_setup.router)
    scopes = frozenset({"client", "admin"} if admin else {"client"})

    @app.middleware("http")
    async def _principal(request, call_next):
        request.state.principal = api_auth.Principal("u", "owner", scopes, "legacy")
        return await call_next(request)
    return TestClient(app)


def test_admin_only():
    c = _client(admin=False)
    assert c.get("/api/setup/checklist").status_code == 403
    assert c.post("/api/setup/models/pull", json={"model": "qwen3:8b"}).status_code == 403
    assert c.post("/api/setup/facts", json={"facts": ["x"]}).status_code == 403


def test_checklist_groups_steps():
    r = _client().get("/api/setup/checklist").json()
    assert r["summary"]["fail"] == 1 and r["summary"]["ok"] is False
    assert [x["name"] for x in r["steps"]["models"]] == ["Ollama", "Model: fast"]
    assert r["steps"]["system"][0]["name"] == "Python" and r["steps"]["connectors"][0]["name"] == "Google"
    assert r["steps"]["other"][0]["name"] == "Mystery"


def test_checklist_probe_failure_is_500_not_crash(monkeypatch):
    def boom():
        raise RuntimeError("secret detail")
    monkeypatch.setattr(api_setup, "CHECKS", boom)
    r = _client().get("/api/setup/checklist")
    assert r.status_code == 500 and "secret" not in r.text


def test_pull_streams_progress(monkeypatch):
    async def fake(base, model):
        assert model == "qwen3:8b"
        yield {"status": "pulling manifest"}
        yield {"status": "downloading", "completed": 50, "total": 200}
        yield {"status": "success"}
    monkeypatch.setattr(api_setup, "PULL", fake)
    r = _client().post("/api/setup/models/pull", json={"model": "qwen3:8b"})
    assert r.status_code == 200 and r.headers["content-type"].startswith("application/x-ndjson")
    lines = [json.loads(x) for x in r.text.strip().split("\n")]
    assert lines[1]["percent"] == 25.0 and lines[-1] == {"status": "done", "model": "qwen3:8b"}


def test_pull_refusals(monkeypatch):
    c = _client()
    assert c.post("/api/setup/models/pull", json={"model": "evil/../x"}).status_code == 422
    assert c.post("/api/setup/models/pull", json={"model": "unlisted:1b"}).status_code == 422
    assert c.post("/api/setup/models/pull", json={"model": ""}).status_code == 422
    monkeypatch.setattr(egress, "local_only", lambda: True)
    assert c.post("/api/setup/models/pull", json={"model": "qwen3:8b"}).status_code == 403


def test_pull_failure_becomes_error_line(monkeypatch):
    async def fake(base, model):
        raise OSError("connection refused: http://secret-host")
        yield  # pragma: no cover
    monkeypatch.setattr(api_setup, "PULL", fake)
    r = _client().post("/api/setup/models/pull", json={"model": "qwen3:8b"})
    last = json.loads(r.text.strip().split("\n")[-1])
    assert "Ollama" in last["error"] and "secret-host" not in r.text


def test_facts_saved_as_owner_statements():
    r = _client().post("/api/setup/facts", json={"facts": ["I study mechanical engineering", "  ", "x" * 400]}).json()
    assert r["saved"] == 1 and len(r["skipped"]) == 2
    f = memory.get_fact(r["ids"][0])
    assert f["source"] == "user_said" and "onboarding" in f["tags"] and f["tier"] == "core"


def test_facts_validation():
    c = _client()
    assert c.post("/api/setup/facts", json={"facts": []}).status_code == 422
    assert c.post("/api/setup/facts", json={"facts": ["a"] * 21}).status_code == 422
    assert c.post("/api/setup/facts", json={"facts": ["a b"], "source": "voice"}).status_code == 422
