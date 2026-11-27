"""R2-13 U1: /api/version + rollback request, and the supervisor honouring it. tmp dirs, fake process; no hub started."""
import json
import subprocess
import sys
import time
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "packaging"))

import hubctl  # noqa: E402

from hub import api_auth, api_version  # noqa: E402


@pytest.fixture
def data(tmp_path, monkeypatch):
    monkeypatch.setattr(api_version, "data_dir", lambda: tmp_path)
    return tmp_path


def _client(admin=True):
    app = FastAPI()
    app.include_router(api_version.router)
    scopes = frozenset({"client", "admin"} if admin else {"client"})

    @app.middleware("http")
    async def _principal(request, call_next):
        request.state.principal = api_auth.Principal("u", "owner", scopes, "legacy")
        return await call_next(request)
    return TestClient(app)


def _snapshot(data, created=1_800_000_000.0):
    d = data / "backups" / "lkg"
    d.mkdir(parents=True)
    (d / "lkg.json").write_text(json.dumps({"created": created, "files": ["models.json"]}), encoding="utf-8")


def _watched(data):
    (data / "hub.pid").write_text(json.dumps({"pid": 1, "watched": True}), encoding="utf-8")


def test_admin_only(data):
    c = _client(admin=False)
    assert c.get("/api/version").status_code == 403
    assert c.post("/api/version/rollback", json={"confirm": True}).status_code == 403


def test_get_version_lists_snapshots(data):
    (data / "backups" / "lkg-pre-restore-1800000100").mkdir(parents=True)
    _snapshot(data)
    r = _client().get("/api/version").json()
    assert r["version"] and r["protocol"] >= 1 and r["min_client_version"]
    assert [s["id"] for s in r["lkg"]] == ["lkg", "lkg-pre-restore-1800000100"]
    assert r["lkg"][0]["current"] and r["lkg"][1]["created"] == 1800000100.0
    assert r["supervised"] is False and r["rollback"] == {"pending": False, "last_result": None}


def test_get_version_with_empty_data_dir(data):
    r = _client().get("/api/version").json()
    assert r["lkg"] == []


def test_rollback_needs_confirm_snapshot_and_supervisor(data):
    c = _client()
    assert c.post("/api/version/rollback", json={}).status_code == 422
    assert c.post("/api/version/rollback", json={"confirm": False}).status_code == 422
    assert c.post("/api/version/rollback", json={"confirm": True}).status_code == 409     # no snapshot
    _snapshot(data)
    r = c.post("/api/version/rollback", json={"confirm": True})
    assert r.status_code == 409 and "iris-hub rollback" in r.json()["detail"]             # not supervised
    assert not (data / "runtime" / api_version.REQUEST_FILE).exists()


def test_rollback_writes_request_once(data):
    _snapshot(data)
    _watched(data)
    c = _client()
    r = c.post("/api/version/rollback", json={"confirm": True})
    assert r.status_code == 202
    req = json.loads((data / "runtime" / api_version.REQUEST_FILE).read_text(encoding="utf-8"))
    assert req["target"] == "lkg" and abs(req["requested"] - time.time()) < 5
    assert c.post("/api/version/rollback", json={"confirm": True}).status_code == 409     # already pending
    assert c.get("/api/version").json()["rollback"]["pending"] is True


def test_stale_request_does_not_block_a_new_one(data):
    _snapshot(data)
    _watched(data)
    rt = data / "runtime"
    rt.mkdir()
    (rt / api_version.REQUEST_FILE).write_text(json.dumps({"requested": time.time() - 3600}), encoding="utf-8")
    assert _client().post("/api/version/rollback", json={"confirm": True}).status_code == 202


def test_constants_match_supervisor():
    assert api_version.REQUEST_FILE == hubctl.ROLLBACK_REQUEST and api_version.RESULT_FILE == hubctl.ROLLBACK_RESULT


# ------------------------------------------------------------ supervisor side
class Proc:
    """Times out on the first poll (still running); after terminate() exits."""

    def __init__(self, pid):
        self.pid, self.terminated, self.polls = pid, False, 0

    def wait(self, timeout=None):
        if self.terminated:
            return 1
        self.polls += 1
        if self.polls > 4:
            return 0                      # a clean exit ends the watch in tests that never request a rollback
        raise subprocess.TimeoutExpired("hub", timeout)

    def terminate(self):
        self.terminated = True

    def kill(self):
        self.terminated = True


def _watch(data, restore, max_spawns=2):
    procs = []

    def popen(cmd, **kw):
        procs.append(Proc(200 + len(procs)))
        return procs[-1]
    res = hubctl.watch(data, popen=popen, sleep=lambda s: None, now=time.time, max_spawns=max_spawns, restore=restore)
    return res, procs


def test_supervisor_restores_and_restarts_without_counting_a_crash(data):
    rt = data / "runtime"
    rt.mkdir()
    (rt / hubctl.ROLLBACK_REQUEST).write_text(json.dumps({"requested": time.time()}), encoding="utf-8")
    calls = []
    res, procs = _watch(data, lambda d: calls.append(d) or {"restored": ["models.json"]})
    assert calls == [data] and procs[0].terminated and len(procs) == 2
    assert res["restarts"] == 1
    out = json.loads((rt / hubctl.ROLLBACK_RESULT).read_text(encoding="utf-8"))
    assert out["ok"] is True and out["restored"] == ["models.json"]
    assert not (rt / hubctl.ROLLBACK_REQUEST).exists()
    assert not (rt / "crashloop.json").exists()


def test_supervisor_reports_failed_restore_and_keeps_running(data):
    rt = data / "runtime"
    rt.mkdir()
    (rt / hubctl.ROLLBACK_REQUEST).write_text(json.dumps({"requested": time.time()}), encoding="utf-8")

    def boom(d):
        raise RuntimeError("no last-known-good snapshot yet")
    _, procs = _watch(data, boom)
    out = json.loads((rt / hubctl.ROLLBACK_RESULT).read_text(encoding="utf-8"))
    assert out["ok"] is False and "no last-known-good" in out["error"] and len(procs) == 2


def test_supervisor_ignores_stale_request(data):
    rt = data / "runtime"
    rt.mkdir()
    (rt / hubctl.ROLLBACK_REQUEST).write_text(json.dumps({"requested": time.time() - 7200}), encoding="utf-8")
    calls = []
    _, procs = _watch(data, lambda d: calls.append(d) or {}, max_spawns=1)
    assert calls == [] and not procs[0].terminated and not (rt / hubctl.ROLLBACK_REQUEST).exists()


def test_snapshot_before_update_writes_a_fresh_lkg(data, monkeypatch):
    import lkg
    monkeypatch.setattr(lkg, "default_paths", lambda d: (d / "iris.db", d / "mcp.json"))
    (data / "models.json").write_text('{"roles": {}}', encoding="utf-8")
    lkg.snapshot(data, now=1.0)
    out = hubctl.snapshot_before_update(data)  # always fresh, unlike the once-a-day maybe_snapshot
    assert out["created"] > 1.0 and lkg.info(data)["created"] == out["created"]
