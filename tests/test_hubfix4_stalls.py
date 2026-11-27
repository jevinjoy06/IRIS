"""BUG-19: first-token / inactivity timeouts, stall retry + fallback, generation cap,
background calls never queue in front of a live agent call (fake slow Ollama)."""
import asyncio
import json

import httpx
import pytest

from hub import models


class _SlowStream(httpx.AsyncByteStream):
    """A response body that yields (delay, object) pairs as NDJSON, like a slow Ollama."""

    def __init__(self, plan):
        self.plan = plan

    async def __aiter__(self):
        for delay, obj in self.plan:
            await asyncio.sleep(delay)
            yield (json.dumps(obj) + "\n").encode()

    async def aclose(self):
        pass


def _msg(text, done=False, reason=None):
    d = {"message": {"role": "assistant", "content": text}, "done": done}
    if reason:
        d["done_reason"] = reason
    return d


class _FakeOllama(httpx.AsyncBaseTransport):
    def __init__(self, plans):
        self.plans = plans          # {model: [plan per attempt]}
        self.calls = []

    async def handle_async_request(self, request):
        if request.url.path == "/api/ps":
            return httpx.Response(200, json={"models": []})
        model = json.loads(request.content)["model"]
        n = self.calls.count(model)
        self.calls.append(model)
        plan = self.plans[model][min(n, len(self.plans[model]) - 1)]
        return httpx.Response(200, stream=_SlowStream(plan))


@pytest.fixture
def fake_ollama(monkeypatch):
    def install(plans, chain=("a", "b")):
        t = _FakeOllama(plans)
        monkeypatch.setattr(models, "_client", lambda tmo: httpx.AsyncClient(
            transport=t, base_url="http://x", timeout=tmo))
        monkeypatch.setattr(models, "load_roles",
                            lambda: {"agent": list(chain), "fast": list(chain)})
        monkeypatch.setattr(models, "FIRST_TOKEN_RESIDENT_S", 0.3)
        monkeypatch.setattr(models, "FIRST_TOKEN_LOADING_S", 0.3)
        monkeypatch.setattr(models, "INACTIVITY_S", 0.3)
        monkeypatch.setattr(models, "_backoff", lambda a: 0)
        return t
    return install


MSGS = [{"role": "user", "content": "hi"}]


@pytest.mark.asyncio
async def test_first_token_stall_retries_same_model(fake_ollama):
    t = fake_ollama({"a": [[(5, _msg("never"))], [(0, _msg("ok", True))]]})
    res = await models.chat("agent", MSGS, timeout=20)
    assert res.content == "ok" and res.served_by == "a"
    assert t.calls == ["a", "a"]


@pytest.mark.asyncio
async def test_repeated_stall_falls_through_chain(fake_ollama):
    t = fake_ollama({"a": [[(5, _msg("never"))]], "b": [[(0, _msg("from b", True))]]})
    start = asyncio.get_running_loop().time()
    res = await models.chat("agent", MSGS, timeout=60)
    assert res.content == "from b" and t.calls == ["a", "a", "b"]
    assert asyncio.get_running_loop().time() - start < 5    # nowhere near a whole-call timeout


@pytest.mark.asyncio
async def test_inactivity_stall_between_chunks(fake_ollama):
    t = fake_ollama({"a": [[(0, _msg("part ")), (5, _msg("rest", True))],
                           [(0, _msg("whole", True))]]})
    res = await models.chat("agent", MSGS, timeout=20)
    assert res.content == "whole" and t.calls == ["a", "a"]


@pytest.mark.asyncio
async def test_steady_slow_stream_is_not_cut(fake_ollama):
    plan = [(0.2, _msg(f"{i} ")) for i in range(6)] + [(0.2, _msg("end", True))]
    fake_ollama({"a": [plan]})
    res = await models.chat("agent", MSGS, timeout=20)
    assert res.content.endswith("end")      # 1.4 s total, longer than any single window


@pytest.mark.asyncio
async def test_stream_chat_stall_before_output_retries(fake_ollama):
    t = fake_ollama({"a": [[(5, _msg("never"))], [(0, _msg("hello", True))]]})
    out = [ev async for ev in models.stream_chat("agent", MSGS)]
    assert [e["text"] for e in out if e["type"] == "content"] == ["hello"]
    assert t.calls == ["a", "a"]


@pytest.mark.asyncio
async def test_runaway_generation_hitting_cap_is_resampled(fake_ollama):
    t = fake_ollama({"a": [[(0, _msg("loop loop", True, "length"))],
                           [(0, _msg("fine", True, "stop"))]]})
    res = await models.chat("agent", MSGS, timeout=20)
    assert res.content == "fine" and t.calls == ["a", "a"]
    assert models._ROLE_OPTIONS["agent"]["num_predict"] > 0


@pytest.mark.asyncio
async def test_background_call_waits_for_active_agent_call(fake_ollama):
    fake_ollama({"a": [[(0.25, _msg("agent done", True))]]})
    order = []

    async def agent():
        await models.chat("agent", MSGS, timeout=20)
        order.append("agent")

    async def bg():
        await asyncio.sleep(0.02)
        await models.chat("fast", MSGS, timeout=20, background=True,
                          options={"num_predict": 5})
        order.append("bg")

    await asyncio.gather(agent(), bg())
    assert order == ["agent", "bg"]
