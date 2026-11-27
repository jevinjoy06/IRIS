"""R2-15 K3: owner skills review API. Admin scope only; nothing auto-enables; approval is REST-only (never a tool)."""
import json

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from hub import api_auth
from hub.connectors import egress
from hub.skills import loader, manifest as mf

TOOLS = frozenset({"file_list", "notify", "calculate", "web_fetch", "file_write"})


@pytest.fixture
def env(temp_db, tmp_path, monkeypatch):
    d = tmp_path / "owner_skills"
    d.mkdir()
    monkeypatch.setattr(loader, "SKILLS_DIR", d)
    monkeypatch.setattr("hub.skills.library.LIBRARY_DIR", tmp_path / "no_library")  # W6-19: isolate from shipped skills
    monkeypatch.setattr(egress, "local_only", lambda: False)
    monkeypatch.setattr(mf, "_known", lambda tools: TOOLS)

    def put(name="study-setup", **over):
        m = {"name": name, "title": "Study setup", "phrases": [f"start {name}"], "slots": {},
             "steps": [{"tool": "calculate", "args": {"expression": "1+1"}}],
             "permissions": {"domains": ["device"], "paths": [], "egress": "local"}}
        m.update(over)
        (d / name).mkdir(exist_ok=True)
        (d / name / "skill.json").write_text(json.dumps(m), encoding="utf-8")
        return d / name / "skill.json"
    put.dir = d
    return put


def client(admin=True):
    from hub.api_skills import router
    app = FastAPI()
    app.include_router(router)
    scopes = frozenset({"client", "admin"} if admin else {"client"})

    @app.middleware("http")
    async def _p(request, call_next):
        request.state.principal = api_auth.Principal("u", "owner", scopes, "legacy")
        return await call_next(request)
    return TestClient(app)


def test_every_route_needs_admin_scope(env):
    env()
    c = client(admin=False)
    assert c.get("/api/skills").status_code == 403
    assert c.get("/api/skills/study-setup").status_code == 403
    for p in ("approve", "enable", "disable"):
        assert c.post(f"/api/skills/study-setup/{p}", json={}).status_code == 403
    assert c.delete("/api/skills/study-setup").status_code == 403


def test_new_skill_is_pending_and_not_active(env):
    env()
    rows = client().get("/api/skills").json()["skills"]
    assert [(r["name"], r["status"]) for r in rows] == [("study-setup", "pending")]
    assert loader.active() == {}


def test_detail_shows_steps_risk_domains_args_hash_and_diff(env):
    env(steps=[{"tool": "file_write", "args": {"path": "C:/Notes/a.txt", "text": "hi"}},
               {"tool": "calculate", "args": {"expression": "2+2"}}],
        permissions={"domains": ["files", "device"], "paths": ["C:/Notes"], "egress": "local"})
    d = client().get("/api/skills/study-setup").json()
    assert d["status"] == "pending" and len(d["sha256"]) == 64 and d["first_review"] is True
    s0, s1 = d["steps"]
    assert s0["tool"] == "file_write" and s0["args"]["path"] == "C:/Notes/a.txt" and s0["domain"] == "files"
    assert s0["risk"] in ("none", "destructive", "outbound", "spend") and s1["domain"] == "device"
    assert d["egress"] == "local" and d["paths"] == ["C:/Notes"] and "files" in d["domains"]
    assert d["permissions"] and "diff" in d


def test_approve_needs_typed_name_and_matching_hash(env):
    env()
    c = client()
    sha = c.get("/api/skills/study-setup").json()["sha256"]
    assert c.post("/api/skills/study-setup/approve", json={"sha256": sha}).status_code == 422
    assert c.post("/api/skills/study-setup/approve", json={"sha256": sha, "confirm_name": "nope"}).status_code == 400
    assert loader.active() == {}
    assert c.post("/api/skills/study-setup/approve", json={"sha256": "0" * 64, "confirm_name": "study-setup"}).status_code == 409
    assert loader.active() == {}
    r = c.post("/api/skills/study-setup/approve", json={"sha256": sha, "confirm_name": "study-setup"})
    assert r.status_code == 200 and r.json()["status"] == "approved"
    assert "study-setup" in loader.active()


def test_changed_file_goes_back_to_pending_with_diff(env):
    f = env()
    c = client()
    sha = c.get("/api/skills/study-setup").json()["sha256"]
    c.post("/api/skills/study-setup/approve", json={"sha256": sha, "confirm_name": "study-setup"})
    f.write_text(f.read_text(encoding="utf-8").replace("1+1", "9+9"), encoding="utf-8")
    d = c.get("/api/skills/study-setup").json()
    assert d["status"] == "pending" and d["first_review"] is False and "9+9" in d["diff"]
    assert loader.active() == {}
    # approving the stale hash is refused
    assert c.post("/api/skills/study-setup/approve", json={"sha256": sha, "confirm_name": "study-setup"}).status_code == 409


def test_invalid_skill_cannot_be_approved(env):
    env(steps=[{"tool": "nope", "args": {}}])
    c = client()
    d = c.get("/api/skills/study-setup").json()
    assert d["status"] == "invalid" and d["error"]
    r = c.post("/api/skills/study-setup/approve", json={"sha256": d["sha256"] or "0" * 64, "confirm_name": "study-setup"})
    assert r.status_code in (400, 409) and loader.active() == {}


def test_disable_enable_and_unapproved_enable_refused(env):
    env()
    c = client()
    assert c.post("/api/skills/study-setup/enable").status_code == 400  # never approved: cannot enable
    sha = c.get("/api/skills/study-setup").json()["sha256"]
    c.post("/api/skills/study-setup/approve", json={"sha256": sha, "confirm_name": "study-setup"})
    assert c.post("/api/skills/study-setup/disable").json()["status"] == "disabled"
    assert loader.active() == {}
    assert c.post("/api/skills/study-setup/enable").json()["status"] == "approved"


def test_delete_removes_folder_and_pin_and_only_inside_owner_dir(env, tmp_path):
    env()
    c = client()
    sha = c.get("/api/skills/study-setup").json()["sha256"]
    c.post("/api/skills/study-setup/approve", json={"sha256": sha, "confirm_name": "study-setup"})
    assert c.delete("/api/skills/study-setup").json() == {"ok": True}
    assert not (env.dir / "study-setup").exists() and loader._pin("study-setup") is None
    assert c.delete("/api/skills/study-setup").status_code == 404
    (tmp_path / "victim").mkdir()
    for bad in ("..", "%2e%2e", "..%5Cvictim", ".hidden", "_x"):
        assert c.delete(f"/api/skills/{bad}").status_code in (400, 404)
    assert (tmp_path / "victim").exists()


def test_approval_is_not_reachable_by_voice_or_model_tools(env):
    from hub.tools import registry
    names = {d["function"]["name"] for d in registry.active_tool_definitions()}
    assert names
    assert not [n for n in names if "skill" in n and any(w in n for w in ("approve", "enable", "pin", "trust"))]
    import hub.agent.repair as repair, inspect
    src = inspect.getsource(repair)
    assert "loader.approve" not in src and "set_enabled" not in src


def test_failure_count_and_error_are_listed(env):
    env()
    c = client()
    sha = c.get("/api/skills/study-setup").json()["sha256"]
    c.post("/api/skills/study-setup/approve", json={"sha256": sha, "confirm_name": "study-setup"})
    for _ in range(3):
        loader.record_failure("study-setup", "boom")
    row = c.get("/api/skills").json()["skills"][0]
    assert row["status"] == "disabled" and row["failures"] == 3
