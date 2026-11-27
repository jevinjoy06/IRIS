"""BUG-21: a model server that accepts the request and never answers must end the turn
within a TOTAL model-wait budget (not per attempt x retries x chain), close the stalled
request, never let the silence monitor fire while a turn is in flight, and tell the
client the turn is alive."""
import asyncio
import json
import time
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

from hub import brain, events, models, server
from hub.agent import runner

MSGS = [{"role": "user", "content": "hi"}]


class _Never(httpx.AsyncByteStream):
    def __init__(self, owner):
        self.owner = owner

    async def __aiter__(self):
        await asyncio.sleep(1000)
        yield b""

    async def aclose(self):
        self.owner.closed += 1


class _Black(httpx.AsyncBaseTransport):
    """/api/chat never answers; counts requests and how many streams got closed."""

    def __init__(self):
        self.chats = 0
        self.closed = 0

    async def handle_async_request(self, request):
        if request.url.path == "/api/ps":
            return httpx.Response(200, json={"models": []})
        self.chats += 1
        return httpx.Response(200, stream=_Never(self))


@pytest.fixture
def black(monkeypatch):
    t = _Black()
    monkeypatch.setattr(models, "_client", lambda tmo: httpx.AsyncClient(
        transport=t, base_url="http://x", timeout=tmo))
    monkeypatch.setattr(models, "load_roles", lambda: {"agent": ["a", "b"], "fast": ["a", "b"]})
    monkeypatch.setattr(models, "FIRST_TOKEN_RESIDENT_S", 0.4)
    monkeypatch.setattr(models, "FIRST_TOKEN_LOADING_S", 0.4)
    monkeypatch.setattr(models, "INACTIVITY_S", 0.4)
    monkeypatch.setattr(models, "_backoff", lambda a: 0)
    monkeypatch.setenv("IRIS_TURN_MODEL_BUDGET", "1.0")
    return t


@pytest.mark.asyncio
async def test_total_budget_caps_retries_and_chain(black):
    # Unbudgeted this would be 2 models x 2 attempts x 0.4 s = 1.6 s; the 1.0 s budget wins.
    b, tok = models.begin_turn_budget()
    t0 = time.monotonic()
    try:
        with pytest.raises(models.ModelStalled) as ei:
            await models.chat("agent", MSGS, timeout=30)
    finally:
        models.end_turn_budget(tok)
    took = time.monotonic() - t0
    assert 0.9 <= took < 1.5, took
    assert "model stalled" in str(ei.value)
    assert black.chats < 4                      # the budget stopped the ladder early
    assert black.closed == black.chats          # every stalled HTTP request was closed


@pytest.mark.asyncio
async def test_stream_chat_budget(black):
    b, tok = models.begin_turn_budget()
    try:
        with pytest.raises(models.ModelStalled):
            async for _ in models.stream_chat("fast", MSGS, timeout=30):
                pass
    finally:
        models.end_turn_budget(tok)
    assert black.closed == black.chats


@pytest.mark.asyncio
async def test_exhausted_budget_fails_instantly(black):
    b, tok = models.begin_turn_budget()
    b.charge(b.total)
    try:
        t0 = time.monotonic()
        with pytest.raises(models.ModelStalled):
            await models.chat("agent", MSGS)
        assert time.monotonic() - t0 < 0.2 and black.chats == 0
    finally:
        models.end_turn_budget(tok)


@pytest.mark.asyncio
async def test_runner_ends_with_human_line_and_model_stalled(black, monkeypatch):
    sent = []
    seen = []
    monkeypatch.setattr(events, "emit_activity", lambda *a, **k: seen.append((a, k)))
    ctx = runner.TaskContext(sink=AsyncMock(side_effect=lambda m: sent.append(m)))
    t0 = time.monotonic()
    res = await runner.run_task("do a thing", ctx)
    assert time.monotonic() - t0 < 3
    assert res.outcome == "failed" and res.error.startswith("model_stalled")
    assert any(w in res.answer.lower() for w in ("went quiet", "stopped answering", "gave up waiting")), res.answer   # human-voice variants
    failed = [k for a, k in seen if a and a[0] == "task_failed"]
    assert failed and failed[-1]["data"]["reason"] == "model_stalled"


@pytest.mark.asyncio
async def test_progress_ticker_signals_without_done(monkeypatch):
    published, acts = [], []
    monkeypatch.setattr(events, "publish", lambda topic, p: published.append((topic, p)))
    monkeypatch.setattr(events, "emit_activity", lambda *a, **k: acts.append(a))
    monkeypatch.setattr(brain, "PROGRESS_NOTICE_AT_S", (0.0, 1.2))
    sink = MagicMock(cancelled=False)
    b = models._Budget(75)
    b.waiting_since = time.monotonic()
    task = asyncio.create_task(brain._progress_ticker(b, sink))
    await asyncio.sleep(2.5)
    task.cancel()
    assert [p for t, p in published if t == "state"] == [
        {"type": "state", "state": "thinking"}] * 2
    assert len([a for a in acts if "Still working" in a[1]]) == 2
    sink.send_json.assert_not_called()


@pytest.mark.asyncio
async def test_silence_monitor_skips_inflight_sessions(monkeypatch):
    ws = MagicMock()
    ws.send_json = AsyncMock()
    old = datetime.now(timezone.utc) - timedelta(seconds=700)
    server._active_sessions.clear()
    server._active_sessions["s1"] = {"ws": ws, "last_message_at": old, "inflight": True}
    server._active_sessions["s2"] = {"ws": ws, "last_message_at": old, "inflight": False, "voice": True}
    real_sleep, calls = asyncio.sleep, {"n": 0}

    async def fake_sleep(_):
        calls["n"] += 1
        if calls["n"] > 1:
            raise asyncio.CancelledError()
        await real_sleep(0)

    monkeypatch.setattr(server.asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(server.memory, "set_session_warm", lambda sid: None)
    try:
        with pytest.raises(asyncio.CancelledError):
            await server._silence_monitor()
    finally:
        s1 = server._active_sessions.get("s1")
        server._active_sessions.clear()
    assert s1 is not None and not s1.get("checkin_sent") and not s1.get("tier2_sent")
    # only the idle session s2 got a check-in/tier-2 frame; s1 (in flight) got none
    assert ws.send_json.await_count >= 1
    assert s1["last_message_at"] > old
