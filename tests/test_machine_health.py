"""R2-09 D2: machine_health tool, 7-day disk trend table, findings. Recorded device reports; no real commands."""
import asyncio
import json
import sys
from datetime import datetime
from pathlib import Path

import pytest

from hub.agent import risk
from hub.connectors import egress
from hub.tools import machine_health as mh
from hub.tools import registry

NOW = datetime(2026, 11, 20, 12, 0).timestamp()
DAY = 86400


def run(coro):
    return asyncio.run(coro)


def report(free=100.0, total=500.0, battery=88.0, disks=None, reboot=False, ts_state="Running", ts_online=True):
    return {"ok": True, "type": "exec_result", "request_id": "r", "platform": "win32",
            "battery": {"design_mwh": 50000, "full_mwh": 44000, "health_pct": battery, "cycles": 210},
            "disks": disks if disks is not None else [{"name": "NVMe", "health": "Healthy", "status": "OK",
                                                       "media": "SSD", "size_gb": 476.9}],
            "disk_free": {"free_gb": free, "total_gb": total, "free_pct": round(100 * free / total, 1)},
            "reboot_pending": reboot, "tailscale": {"state": ts_state, "self_online": ts_online, "peers_online": 2,
                                                    "peers_total": 3}, "errors": {}}


@pytest.fixture
def box(monkeypatch, temp_db):
    st = {"rep": report(), "calls": [], "now": NOW}

    async def fetch(device_id, is_local):
        st["calls"].append((device_id, is_local))
        return st["rep"]
    monkeypatch.setattr(mh, "FETCH", fetch)
    monkeypatch.setattr(mh, "NOW", lambda: st["now"])
    monkeypatch.setattr(mh.devices, "resolve_device", lambda ref: (ref, None) if ref != "ghost" else (None, "no such device"))
    monkeypatch.setattr(mh.devices, "is_hub_device", lambda d: d == "hub")
    monkeypatch.setattr(mh.devices, "refers_to_hub", lambda d: d == "hub")
    monkeypatch.setattr(mh.devices, "get_hub_device_id", lambda: "hub")
    return st


# ------------------------------------------------------------------ trend math
def test_forecast_needs_data_and_a_shrinking_disk():
    assert mh.forecast([])["gb_per_day"] is None
    assert mh.forecast([("2026-11-19", 100.0)])["gb_per_day"] is None
    flat = mh.forecast([("2026-11-18", 100.0), ("2026-11-19", 100.0), ("2026-11-20", 100.0)])
    assert flat["gb_per_day"] == 0 and flat["days_to_full"] is None
    grow = mh.forecast([("2026-11-18", 90.0), ("2026-11-19", 100.0), ("2026-11-20", 110.0)])
    assert grow["gb_per_day"] == 10.0 and grow["days_to_full"] is None
    shrink = mh.forecast([("2026-11-18", 60.0), ("2026-11-19", 50.0), ("2026-11-20", 40.0)])
    assert shrink["gb_per_day"] == -10.0 and shrink["days_to_full"] == 4.0
    two = mh.forecast([("2026-11-19", 50.0), ("2026-11-20", 40.0)])
    assert two["gb_per_day"] == -10.0 and two["days_to_full"] is None        # two points: no promise


def test_table_keeps_one_row_per_day_per_device_and_prunes(temp_db):
    mh.record_disk("laptop", 90.0, 500.0, NOW)
    mh.record_disk("laptop", 80.0, 500.0, NOW + 3600)                         # same local day: latest wins
    mh.record_disk("desktop", 10.0, 900.0, NOW)
    assert mh.points("laptop", NOW) == [("2026-11-20", 80.0)] and mh.points("desktop", NOW) == [("2026-11-20", 10.0)]
    mh.record_disk("laptop", 70.0, 500.0, NOW - 10 * DAY)
    mh.record_disk("laptop", 60.0, 500.0, NOW + 40 * DAY)                      # 40 days on: 30-day retention drops the old rows
    assert [d for d, _ in mh.points("laptop", NOW + 40 * DAY, days=60)] == ["2026-12-30"]
    old = mh.points("laptop", NOW + 40 * DAY, days=7)
    assert len(old) == 1


def test_points_window_is_seven_days(temp_db):
    for i in range(10):
        mh.record_disk("laptop", 100.0 - i, 500.0, NOW - (9 - i) * DAY)
    assert len(mh.points("laptop", NOW)) == 7


# ------------------------------------------------------------------ findings
def test_findings_in_plain_sentences():
    ok = mh.findings(report(), {"days_to_full": None})
    assert ok == []
    bad = mh.findings(report(free=20.0, battery=45.0, reboot=True, ts_online=False,
                             disks=[{"name": "WD Blue", "health": "Warning", "status": "OK"}]),
                      {"days_to_full": 12.4, "gb_per_day": -1.6})
    text = " ".join(bad)
    assert "WD Blue" in text and "4.0%" in text and "12 days" in text and "45.0%" in text
    assert "restart" in text.lower() and "Tailscale" in text
    assert bad[0].startswith("Drive")                                           # most important first


# ------------------------------------------------------------------ the tool
def test_machine_health_records_trend_and_reports(box):
    for i, free in enumerate((60.0, 50.0, 40.0)):
        box["now"] = NOW - (2 - i) * DAY
        box["rep"] = report(free=free)
        out = run(mh.run("machine_health", {"device": "laptop"}))
    assert out["ok"] and out["device"] == "laptop" and "type" not in out["report"] and "request_id" not in out["report"]
    assert out["disk_trend"]["gb_per_day"] == -10.0 and out["disk_trend"]["days_to_full"] == 4.0
    assert any("fill" in f for f in out["findings"])
    assert box["calls"][-1] == ("laptop", False)


def test_defaults_to_the_asking_device_then_the_hub_and_flags_the_hub_as_local(box):
    run(mh.run("machine_health", {}, "laptop"))
    run(mh.run("machine_health", {}, None))
    assert box["calls"] == [("laptop", False), ("hub", True)]


def test_errors_are_clean(box, monkeypatch):
    assert run(mh.run("machine_health", {"device": "ghost"}))["ok"] is False
    box["rep"] = {"ok": False, "error": "device did not respond " + "x" * 400}
    out = run(mh.run("machine_health", {"device": "laptop"}))
    assert out["ok"] is False and len(out["error"]) <= 200
    box["rep"] = "garbage"
    assert run(mh.run("machine_health", {"device": "laptop"}))["ok"] is False

    async def boom(d, l):
        raise RuntimeError("secret path C:\\Users\\x")
    monkeypatch.setattr(mh, "FETCH", boom)
    out = run(mh.run("machine_health", {"device": "laptop"}))
    assert out["ok"] is False and "secret" not in out["error"]
    assert run(mh.run("other", {}))["ok"] is False


def test_report_without_disk_numbers_still_works(box):
    rep = report()
    rep["disk_free"] = None
    box["rep"] = rep
    out = run(mh.run("machine_health", {"device": "laptop"}))
    assert out["ok"] and out["disk_trend"]["points"] == []


# ------------------------------------------------------------------ the real collector, recorded outputs, explicit env
def test_local_collection_uses_the_fixed_argv_and_an_explicit_env(monkeypatch, temp_db):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "clients" / "laptop"))
    import sys_health
    seen = []

    def fake_run(argv, env, timeout):
        seen.append((tuple(argv), env))
        if argv[0] == "tailscale":
            return 0, json.dumps({"BackendState": "Running", "Self": {"Online": True}, "Peer": {}}), ""
        if argv[0] == "powershell":
            return 0, json.dumps({"FriendlyName": "NVMe", "HealthStatus": "Healthy", "Size": 512 * 2**30}), ""
        return 1, "", "no battery"
    rep = sys_health.collect(run=fake_run, reboot_pending=lambda: False, free=lambda p: (50 * 2**30, 500 * 2**30),
                             platform="win32")
    assert rep["ok"] and rep["disk_free"]["free_gb"] == 50.0 and rep["tailscale"]["state"] == "Running"
    assert seen and all(isinstance(env, dict) and "OPENAI_API_KEY" not in env for _, env in seen)
    assert all(argv[0] in ("powercfg", "powershell", "tailscale") for argv, _ in seen)
    assert "battery" in rep["errors"]


def test_sys_health_module_loads_from_its_file():
    assert callable(mh._sys_health().collect)


# ------------------------------------------------------------------ policy
def test_registered_read_only_local_and_free_when_unattended():
    assert "machine_health" in {d["function"]["name"] for d in registry.TOOL_DEFINITIONS}
    assert egress.BUILTIN_EGRESS["machine_health"] == "local"
    assert risk.extra_gate("machine_health", {}, autonomous=True, tainted=False, allow_autonomous_exec=False) is None
    assert risk.assess("machine_health", {"device": "x"})[0] == "none"


# ------------------------------------------------------------------ REST routes for the Health view
def _app(admin=True):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from hub import api_auth
    from hub.api_machine_health import router
    app = FastAPI()
    app.include_router(router)
    scopes = frozenset({"client", "admin"} if admin else {"client"})

    @app.middleware("http")
    async def _principal(request, call_next):
        request.state.principal = api_auth.Principal("u", "owner", scopes, "legacy")
        return await call_next(request)
    return TestClient(app)


def test_routes_are_admin_only(box):
    c = _app(admin=False)
    assert c.get("/api/health/machines").status_code == 403
    assert c.post("/api/health/check", json={"device": "laptop"}).status_code == 403


def test_machines_lists_devices_with_stored_trend_and_check_probes(box, monkeypatch):
    monkeypatch.setattr(mh.devices, "list_connected", lambda: [
        {"device_id": "laptop", "device_name": "Laptop", "can_execute": True, "is_hub": False, "context": {"secret": 1}}])
    mh.record_disk("laptop", 70.0, 500.0, NOW)
    c = _app()
    body = c.get("/api/health/machines").json()
    assert body["devices"][0]["name"] == "Laptop" and body["devices"][0]["disk_trend"]["points"][0]["free_gb"] == 70.0
    assert "context" not in body["devices"][0]
    out = c.post("/api/health/check", json={"device": "laptop"}).json()
    assert out["ok"] and out["device"] == "laptop"
    assert c.post("/api/health/check", json={"device": "laptop", "extra": 1}).status_code == 422
    assert c.post("/api/health/check", json={"device": ""}).status_code == 422
