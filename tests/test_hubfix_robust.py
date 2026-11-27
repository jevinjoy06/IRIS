"""Regression tests for BUG-5 (size caps, model-call timeout), BUG-12 (disconnect drain), VRAM residency."""
import asyncio
import time
from unittest.mock import patch

import pytest

from hub import models, server


# ---------------------------------------------------------------- BUG-5 ---

def test_oversize_message_gets_error_frame_and_session_survives(client, temp_db):
    calls = []

    async def fake_turn(text, ws, **kw):
        calls.append(text)
        await ws.send_json({"type": "token", "text": "ok"})
        await ws.send_json({"type": "done"})
        return False

    with patch("hub.server.brain.process_turn", side_effect=fake_turn):
        with client.websocket_connect("/ws") as ws:
            ws.send_json({"type": "message", "text": "A" * (server.MAX_MESSAGE_TEXT_CHARS + 1)})
            err = ws.receive_json()
            assert err["type"] == "error" and "too long" in err["text"]
            assert ws.receive_json() == {"type": "done"}
            ws.send_json({"type": "message", "text": "hi"})
            assert ws.receive_json() == {"type": "token", "text": "ok"}
    assert calls == ["hi"]


def test_oversize_frame_rejected_before_parse(client, temp_db):
    with patch("hub.server.brain.process_turn") as turn:
        with client.websocket_connect("/ws") as ws:
            ws.send_text('{"type":"message","text":"' + "A" * (server.MAX_FRAME_CHARS + 10) + '"}')
            err = ws.receive_json()
            assert err["type"] == "error" and "too large" in err["text"]
    assert not turn.called


def test_limit_messages_caps_and_keeps_system_and_last():
    big = "x" * 500_000
    msgs = [{"role": "system", "content": "sys"},
            {"role": "user", "content": big},
            {"role": "assistant", "content": "a" * 30000},
            {"role": "tool", "content": big},
            {"role": "user", "content": "latest question"}]
    out = models.limit_messages(msgs, 8192)
    assert out[0]["content"] == "sys"
    assert out[-1]["content"] == "latest question"
    assert sum(len(m["content"]) for m in out) <= 8192 * 3 + 200
    assert any("[truncated" in m["content"] for m in out[1:-1])
    assert msgs[1]["content"] == big  # input untouched


def test_limit_messages_single_huge_last_message():
    out = models.limit_messages([{"role": "user", "content": "A" * 3_000_000}], 8192)
    assert len(out[0]["content"]) <= models.MAX_MESSAGE_CHARS + 100
    assert "[truncated" in out[0]["content"]


def test_tool_result_capped_at_20k():
    out = models.limit_messages([{"role": "tool", "content": "y" * 100_000},
                                 {"role": "user", "content": "q"}], 100_000)
    assert len(out[0]["content"]) < models.MAX_TOOL_CHARS + 100


@pytest.mark.asyncio
async def test_hung_model_times_out_and_falls_back(monkeypatch):
    monkeypatch.setattr(models, "models_for", lambda role: ["hung", "good"])

    async def fake_one(model, *a, **k):
        if model == "hung":
            await asyncio.sleep(60)
        return models.ChatResult(model=model, content="fine")

    monkeypatch.setattr(models, "_chat_one", fake_one)
    t0 = time.monotonic()
    res = await models.chat("agent", [{"role": "user", "content": "hi"}], timeout=0.5)
    assert res.model == "good" and res.content == "fine"
    assert time.monotonic() - t0 < 3


# --------------------------------------------------------------- BUG-12 ---

def test_disconnect_cancels_inflight_turn_and_drops_queue(client, temp_db):
    started, cancelled = [], []

    async def slow_turn(text, ws, **kw):
        started.append(text)
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            cancelled.append(text)
            raise
        return False

    with patch("hub.server.brain.process_turn", side_effect=slow_turn):
        with client.websocket_connect("/ws") as ws:
            for i in range(10):
                ws.send_json({"type": "message", "text": f"m{i}"})
            deadline = time.monotonic() + 3
            while not started and time.monotonic() < deadline:
                time.sleep(0.02)
        deadline = time.monotonic() + 3
        while not cancelled and time.monotonic() < deadline:
            time.sleep(0.02)
        time.sleep(0.3)
    assert started == ["m0"], "queued messages must not run after the client is gone"
    assert cancelled == ["m0"]


# ------------------------------------------------------------------ VRAM ---

def test_keep_alive_per_role(monkeypatch):
    monkeypatch.delenv("IRIS_KEEP_ALIVE_VISION", raising=False)
    monkeypatch.delenv("IRIS_KEEP_ALIVE_AGENT", raising=False)
    assert models.keep_alive_for("vision") == "2m"
    assert models.keep_alive_for("agent") == models.KEEP_ALIVE
    monkeypatch.setenv("IRIS_KEEP_ALIVE_VISION", "0")
    monkeypatch.setenv("IRIS_KEEP_ALIVE_AGENT", "45m")
    assert models.keep_alive_for("vision") == "0"
    assert models.keep_alive_for("agent") == "45m"


@pytest.mark.asyncio
async def test_warm_loads_agent_last_with_role_keep_alive(monkeypatch):
    posted = []

    class R:
        def raise_for_status(self):
            pass

    class C:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def post(self, url, json):
            posted.append((json["model"], json["keep_alive"]))
            return R()

    monkeypatch.setattr(models, "_client", lambda t: C())
    monkeypatch.setattr(models, "get", lambda role: {"fast": "small", "agent": "big", "vision": "eyes"}[role])
    monkeypatch.setenv("IRIS_KEEP_ALIVE_VISION", "1m")
    await models.warm(("agent", "fast", "vision"))
    assert [m for m, _ in posted][-1] == "big"
    assert dict(posted)["eyes"] == "1m"
