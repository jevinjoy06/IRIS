"""New agent tools: web_fetch (SSRF guard), run_python, schedule, look, REST + WS additions."""
import json
from unittest.mock import AsyncMock

import pytest

from hub import events, models, scheduler, settings
from hub.agent import procedures, risk
from hub.tools import look, registry, run_python, web_fetch


# ------------------------------------------------------------------ web_fetch

@pytest.mark.asyncio
@pytest.mark.parametrize("url", [
    "http://127.0.0.1:7865/api/facts",
    "http://localhost/",
    "http://192.168.1.1/",
    "http://169.254.169.254/latest/meta-data",
    "http://[::1]/",
    "http://10.0.0.5/",
    "file:///etc/passwd",
    "ftp://example.com/",
])
async def test_web_fetch_blocks_private_and_non_http(url):
    assert await web_fetch.check_url(url) is not None
    res = await web_fetch.fetch(url)
    assert res["ok"] is False


def test_html_to_text_strips_scripts_and_keeps_title():
    title, text = web_fetch.html_to_text(
        "<html><head><title>Hi</title><script>evil()</script></head>"
        "<body><h1>Head</h1><p>Body text</p><style>x{}</style></body></html>")
    assert title == "Hi" and "Body text" in text and "evil" not in text and "x{}" not in text


# ------------------------------------------------------------------ run_python

@pytest.mark.asyncio
async def test_run_python_output_error_and_timeout():
    ok = await run_python.run("print(21*2)")
    assert ok["ok"] and ok["stdout"].strip() == "42"
    bad = await run_python.run("raise ValueError('nope')")
    assert not bad["ok"] and "ValueError" in bad["stderr"]
    slow = await run_python.run("import time; time.sleep(10)", timeout=1)
    assert not slow["ok"] and "timed out" in slow["error"]
    big = await run_python.run("print('x' * 500000)")
    assert len(big["stdout"]) < 100_000 and "truncated" in big["stdout"]
    assert not (await run_python.run(""))["ok"]


@pytest.mark.parametrize("code,expected", [
    ("import os\nos.remove('a')", "destructive"),
    ("import shutil\nshutil.rmtree('a')", "destructive"),
    ("import requests\nrequests.post('http://x', data=1)", "outbound"),
])
def test_run_python_risk_heuristics_upgrade(code, expected):
    assert risk.assess("run_python", {"code": code, "risk": "none"})[0] == expected


@pytest.mark.asyncio
async def test_risky_tool_denied_without_ws_never_runs(tmp_path):
    victim = tmp_path / "keep.txt"
    victim.write_text("x")
    code = f"import os\nos.remove({str(victim)!r})"
    out = json.loads(await registry.async_dispatch("run_python", {"code": code}, None))
    assert out["ok"] is False and victim.exists()


@pytest.mark.asyncio
async def test_approved_risky_tool_runs(tmp_path):
    victim = tmp_path / "gone.txt"
    victim.write_text("x")
    code = f"import os\nos.remove({str(victim)!r})"
    out = json.loads(await registry.async_dispatch(
        "run_python", {"code": code, "allow_writes_to": str(tmp_path)}, None,
        confirmer=AsyncMock(return_value=True)))   # SE-01: writes outside scratch need allow_writes_to
    assert out["ok"] is True and not victim.exists()


# ------------------------------------------------------------------ schedule / look

def test_schedule_tool_persists_and_rejects_bad_input(temp_db):
    out = json.loads(registry.dispatch("schedule", {"when": "in 10 minutes", "goal": "check mail",
                                                    "recurring": "every 1 hour"}))
    assert out["ok"] and out["interval_s"] == 3600
    assert scheduler.list_schedules()[0]["goal"] == "check mail"
    bad = json.loads(registry.dispatch("schedule", {"when": "whenever", "goal": "x"}))
    assert bad["ok"] is False
    assert scheduler.delete(out["id"])


@pytest.mark.asyncio
async def test_look_clear_error_without_vision_role(monkeypatch):
    monkeypatch.setattr(models, "has", lambda role: False)
    res = await look.look()
    assert res["ok"] is False and "vision" in res["error"]


def test_every_tool_definition_has_a_handler_or_is_known():
    names = {t["function"]["name"] for t in registry.TOOL_DEFINITIONS}
    assert {"web_fetch", "run_python", "ask_user", "schedule", "look"} <= names


# ------------------------------------------------------------------ REST + WS

def test_agent_rest_routes_require_auth_and_work(client):
    from fastapi.testclient import TestClient
    from hub.server import app
    anon = TestClient(app)
    del anon.headers["Authorization"]
    for path in ("/api/activity", "/api/tasks", "/api/procedures", "/api/models",
                 "/api/settings", "/api/schedules"):
        assert anon.get(path, headers={"Authorization": "Bearer wrong"}).status_code == 401, path

    events.emit_activity("task_started", "hello", task_id="t9")
    assert client.get("/api/activity?limit=5").json()[0]["task_id"] == "t9"
    assert client.get("/api/tasks").json()[0]["task_id"] == "t9"
    pid = procedures.save("some goal here", ["s"], [])
    assert client.get("/api/procedures").json()[0]["id"] == pid
    assert client.delete(f"/api/procedures/{pid}").status_code == 200
    assert client.delete(f"/api/procedures/{pid}").status_code == 404
    s = client.patch("/api/settings", json={"quiet": True}).json()
    assert s["quiet"] is True and client.get("/api/settings").json()["quiet"] is True
    assert client.patch("/api/settings", json={"bogus": 1}).status_code == 422
    settings.update({"quiet": False})


def test_ws_subscribe_set_mode_and_proactive_action(client):
    events.reset_for_tests()
    with client.websocket_connect("/ws") as ws:
        ws.send_json({"type": "subscribe", "topics": ["state", "signals", "devices"]})
        # Subscription pushes arrive from background tasks, so their relative
        # order is not guaranteed: wait for each expected type, whatever order.
        def wait_for(pred, limit=20):
            for _ in range(limit):
                msg = ws.receive_json()
                if pred(msg):
                    return msg
            raise AssertionError("expected message never arrived")

        wait_for(lambda m: m["type"] == "state")
        wait_for(lambda m: m["type"] == "devices")
        ws.send_json({"type": "set_mode", "quiet": True})
        ws.send_json({"type": "proactive_action", "card_id": "c1", "action_id": "dismiss"})
        got = wait_for(lambda m: m["type"] == "proactive_action")
        assert got["card_id"] == "c1"
        assert settings.get("quiet") is True
        # A server-side change (device registration) is pushed to the subscriber.
        ws.send_json({"type": "register_device", "device_id": "zz", "device_name": "ZZ"})
        seen = ws.receive_json()
        while seen["type"] != "devices" or not any(
                d["device_id"] == "zz" for d in seen["devices"]):
            seen = ws.receive_json()
        # Close and let the server finish its disconnect cleanup before the `with`
        # exits: TestClient cancels the app on exit, which races that cleanup.
        import time
        ws.close()
        for _ in range(100):
            if events.subscriber_count() == 0:
                break
            time.sleep(0.02)
    settings.update({"quiet": False})
    time.sleep(0.2)
    assert events.subscriber_count() == 0
