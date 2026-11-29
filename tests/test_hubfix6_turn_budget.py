"""BUG-21 (tool-task path): ONE model-wait budget per user turn, shared by triage and the
agent stage. Waits cancelled from outside (triage's own wall-clock timeout) must be
charged too, and healthy generation time must never be."""
import asyncio
import json
import time
from unittest.mock import AsyncMock

import httpx
import pytest

from hub import events, models
from hub.agent import runner, triage
from hub.persona import lines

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
    def __init__(self):
        self.chats = 0
        self.closed = 0

    async def handle_async_request(self, request):
        if request.url.path == "/api/ps":
            return httpx.Response(200, json={"models": []})
        self.chats += 1
        return httpx.Response(200, stream=_Never(self))


class _Slow(httpx.AsyncByteStream):
    """Healthy but slow: a chunk every 0.3 s for ~1.5 s, well past the 1 s budget."""

    async def __aiter__(self):
        for i in range(5):
            await asyncio.sleep(0.3)
            yield (json.dumps({"message": {"content": f"w{i} "}, "done": False}) + "\n").encode()
        yield (json.dumps({"message": {"content": ""}, "done": True, "done_reason": "stop"})
               + "\n").encode()

    async def aclose(self):
        pass


class _SlowT(httpx.AsyncBaseTransport):
    async def handle_async_request(self, request):
        if request.url.path == "/api/ps":
            return httpx.Response(200, json={"models": []})
        return httpx.Response(200, stream=_Slow())


def _patch(monkeypatch, transport, budget):
    monkeypatch.setattr(models, "_client", lambda tmo: httpx.AsyncClient(
        transport=transport, base_url="http://x", timeout=tmo))
    monkeypatch.setattr(models, "load_roles", lambda: {"agent": ["a", "b"], "fast": ["a", "b"]})
    monkeypatch.setattr(models, "FIRST_TOKEN_RESIDENT_S", 30)
    monkeypatch.setattr(models, "FIRST_TOKEN_LOADING_S", 30)
    monkeypatch.setattr(models, "INACTIVITY_S", 30)
    monkeypatch.setattr(models, "_backoff", lambda a: 0)
    monkeypatch.setenv("IRIS_TURN_MODEL_BUDGET", str(budget))


@pytest.mark.asyncio
async def test_triage_then_agent_share_one_budget(monkeypatch):
    t = _Black()
    _patch(monkeypatch, t, 3.0)
    seen = []
    monkeypatch.setattr(events, "emit_activity", lambda *a, **k: seen.append((a, k)))
    ctx = runner.TaskContext(sink=AsyncMock())
    t0 = time.monotonic()
    b, tok = models.begin_turn_budget()
    try:
        # triage's wall-clock cap (1 s) cancels the wait from outside: still charged
        decision = await triage.classify("What are my CPU and RAM usage right now?", [], timeout=1.0)
        assert decision.kind == "task" and decision.fallback
        assert b.wasted >= 0.9
        res = await runner.run_task("What are my CPU and RAM usage right now?", ctx)
    finally:
        models.end_turn_budget(tok)
    took = time.monotonic() - t0
    assert took <= 3.0 + 0.7, took
    assert res.error.startswith("model_stalled"), res.error
    assert res.answer in {v.text for v in lines.variants("fail.stalled")}, res.answer   # the wording rotates
    failed = [k for a, k in seen if a and a[0] == "task_failed"]
    assert len(failed) == 1 and failed[0]["data"]["reason"] == "model_stalled"
    assert t.closed == t.chats and t.chats >= 2


@pytest.mark.asyncio
async def test_exhausted_by_triage_fails_agent_fast(monkeypatch):
    t = _Black()
    _patch(monkeypatch, t, 1.0)
    monkeypatch.setattr(events, "emit_activity", lambda *a, **k: None)
    b, tok = models.begin_turn_budget()
    try:
        await triage.classify("What are my CPU and RAM usage right now?", [], timeout=5.0)
        chats_after_triage = t.chats
        t0 = time.monotonic()
        res = await runner.run_task("x", runner.TaskContext(sink=AsyncMock()))
    finally:
        models.end_turn_budget(tok)
    assert time.monotonic() - t0 < 0.5
    assert t.chats == chats_after_triage       # the agent stage never even called out
    assert res.error.startswith("model_stalled")


@pytest.mark.asyncio
async def test_slow_but_progressing_generation_not_charged(monkeypatch):
    _patch(monkeypatch, _SlowT(), 1.0)
    b, tok = models.begin_turn_budget()
    try:
        t0 = time.monotonic()
        res = await models.chat("agent", MSGS, timeout=30)
        took = time.monotonic() - t0
    finally:
        models.end_turn_budget(tok)
    assert took > 1.3                            # longer than the whole stall budget
    assert res.content.startswith("w0 w1")
    assert b.wasted < 0.5, b.wasted              # only inter-chunk gaps, never the generation
    assert b.waiting_since is None
