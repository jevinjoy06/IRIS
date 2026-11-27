"""NF-21 safe mode: flag, reason file, /status field, startup skips proactive + MCP. Fakes only."""
import json
from types import SimpleNamespace

_REQ = SimpleNamespace(headers={})  # no token configured in tests -> full status

import pytest

from hub import safe_mode


def test_inactive_by_default():
    assert not safe_mode.is_active({})
    assert safe_mode.status({}) == {"active": False}


@pytest.mark.parametrize("v", ["1", "true", "YES", "on"])
def test_env_flag_activates(v):
    assert safe_mode.is_active({"IRIS_SAFE_MODE": v})


@pytest.mark.parametrize("v", ["", "0", "false", "off", "no"])
def test_env_flag_falsy(v):
    assert not safe_mode.is_active({"IRIS_SAFE_MODE": v})


def test_status_lists_disabled_subsystems_and_reads_reason(tmp_path):
    (tmp_path / "runtime").mkdir()
    (tmp_path / "runtime" / "safe_mode.json").write_text(
        json.dumps({"reason": "3 crashes in 10 minutes", "last_error": "ValueError: boom", "since": 1.0}),
        encoding="utf-8")
    pub = safe_mode.status({"IRIS_SAFE_MODE": "1", "IRIS_HOME": str(tmp_path)})
    assert pub == {"active": True, "disabled": list(safe_mode.DISABLED)}
    st = safe_mode.status({"IRIS_SAFE_MODE": "1", "IRIS_HOME": str(tmp_path)}, detail=True)
    assert st["active"] is True
    assert set(st["disabled"]) == set(safe_mode.DISABLED)
    assert "proactive" in st["disabled"] and "mcp" in st["disabled"]
    assert st["reason"] == "3 crashes in 10 minutes" and st["last_error"] == "ValueError: boom"


def test_missing_or_corrupt_reason_file_is_survivable(tmp_path):
    env = {"IRIS_SAFE_MODE": "1", "IRIS_HOME": str(tmp_path)}
    assert safe_mode.status(env, detail=True)["reason"] == "safe mode was requested"
    (tmp_path / "runtime").mkdir()
    (tmp_path / "runtime" / "safe_mode.json").write_text("{nope", encoding="utf-8")
    assert safe_mode.status(env)["active"] is True


def test_detail_is_redacted_and_sanitized(tmp_path):
    (tmp_path / "runtime").mkdir()
    (tmp_path / "runtime" / "safe_mode.json").write_text(json.dumps({
        "reason": "boom",
        "last_error": "<b>x</b> Authorization: Bearer abcdefghijklmnopqrstuvwxyz0123456789  done"}),
        encoding="utf-8")
    st = safe_mode.status({"IRIS_SAFE_MODE": "1", "IRIS_HOME": str(tmp_path)}, detail=True)
    assert "abcdefghijklmnopqrstuvwxyz0123456789" not in st["last_error"]
    assert "<" not in st["last_error"] and "" not in st["last_error"]


def test_skips_only_listed_subsystems(monkeypatch):
    monkeypatch.setenv("IRIS_SAFE_MODE", "1")
    assert safe_mode.skips("proactive") and safe_mode.skips("mcp")
    assert not safe_mode.skips("scheduler")
    monkeypatch.delenv("IRIS_SAFE_MODE")
    assert not safe_mode.skips("proactive")


def test_status_endpoint_carries_safe_mode(monkeypatch):
    import asyncio

    from hub import server

    monkeypatch.setattr(server.auth, "get_token", lambda: None)  # tokenless: full /status
    monkeypatch.setenv("IRIS_SAFE_MODE", "1")
    body = json.loads(asyncio.run(server.status(_REQ)).body)
    assert body["safe_mode"]["active"] is True
    monkeypatch.delenv("IRIS_SAFE_MODE")
    body = json.loads(asyncio.run(server.status(_REQ)).body)
    assert body["safe_mode"] == {"active": False}


def test_public_status_never_leaks_last_error_but_authed_endpoint_has_it(tmp_path, monkeypatch):
    import asyncio

    from hub import server

    (tmp_path / "runtime").mkdir()
    (tmp_path / "runtime" / "safe_mode.json").write_text(
        json.dumps({"reason": "3 crashes", "last_error": "ValueError: boom"}), encoding="utf-8")
    monkeypatch.setenv("IRIS_HOME", str(tmp_path))
    monkeypatch.setenv("IRIS_SAFE_MODE", "1")
    raw = asyncio.run(server.status(_REQ)).body.decode()
    assert "last_error" not in raw and "boom" not in raw and "3 crashes" not in raw
    detail = json.loads(asyncio.run(server.safe_mode_detail()).body)
    assert detail["last_error"] == "ValueError: boom"
    route = next(r for r in __import__("tests._routes", fromlist=["x"]).iter_routes(server.app) if r.path == "/api/safe-mode")
    assert route.dependant.dependencies, "/api/safe-mode must require auth"


def test_lifespan_skips_proactive_and_mcp_in_safe_mode(monkeypatch, temp_db):
    import asyncio

    from hub import server

    started = []

    async def fake_start(*a, **k):
        started.append("x")

    monkeypatch.setenv("IRIS_SAFE_MODE", "1")
    monkeypatch.setattr(server.mcp_manager, "start", fake_start)
    monkeypatch.setattr(server.proactive_engine.runtime, "start", fake_start)
    monkeypatch.setattr(server.proactive_engine, "enabled_by_env", lambda: True)
    monkeypatch.setattr(server.auth, "validate_token_config", lambda: None)
    monkeypatch.setattr(server._paths, "lock_down_data_dir", lambda: None)
    monkeypatch.setattr(server.logs, "setup_logging", lambda: None)
    monkeypatch.setattr(server.devices, "register_hub_self", lambda: None)
    monkeypatch.setattr(server, "_silence_monitor", lambda: asyncio.sleep(0))
    monkeypatch.setattr(server, "_warm_models", lambda: asyncio.sleep(0))
    monkeypatch.setattr(server.scheduler, "start", lambda *a, **k: None)
    monkeypatch.setattr(server.connector_registry, "start", fake_start)
    monkeypatch.setattr(server.connector_registry, "stop", fake_start)

    async def run():
        async with server.lifespan(server.app):
            pass

    asyncio.run(run())
    # only the connector registry start/stop (2) ran; MCP and proactive were skipped
    assert started == ["x", "x"]
