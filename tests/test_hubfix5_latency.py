"""BUG-20 latency guard: per-call overhead of hub.models.chat (excluding model time)
must stay tiny - no per-call /api/ps probe, no per-call client construction."""
import json
import time

import httpx
import pytest

from hub import models

MSGS = [{"role": "system", "content": "s"}, {"role": "user", "content": "hi"}]


class _Fast(httpx.AsyncBaseTransport):
    def __init__(self):
        self.ps_calls = 0
        self.chat_calls = 0

    async def handle_async_request(self, request):
        if request.url.path == "/api/ps":
            self.ps_calls += 1
            return httpx.Response(200, json={"models": [{"name": "a", "context_length": 8192}]})
        self.chat_calls += 1
        body = (json.dumps({"message": {"role": "assistant", "content": "ok"}, "done": True,
                            "done_reason": "stop"}) + "\n").encode()
        return httpx.Response(200, content=body)


@pytest.fixture
def fast(monkeypatch):
    t = _Fast()
    shared = httpx.AsyncClient(transport=t, base_url="http://x")
    monkeypatch.setattr(models, "_shared_client", lambda: shared)
    monkeypatch.setattr(models, "load_roles", lambda: {"agent": ["a"], "fast": ["a"]})
    monkeypatch.setattr(models, "_ps_cache", None)
    return t


@pytest.mark.asyncio
async def test_per_call_overhead_is_small(fast):
    await models.chat("agent", MSGS)           # prime caches
    n = 30
    t0 = time.perf_counter()
    for _ in range(n):
        res = await models.chat("agent", MSGS)
        assert res.content == "ok"
    per_call_ms = (time.perf_counter() - t0) * 1000 / n
    assert per_call_ms < 25, f"per-call overhead {per_call_ms:.1f} ms"


@pytest.mark.asyncio
async def test_no_ps_probe_per_call(fast):
    for _ in range(10):
        await models.chat("agent", MSGS)
    assert fast.chat_calls == 10
    assert fast.ps_calls <= 1       # TTL-cached / event-invalidated, not one per call


@pytest.mark.asyncio
async def test_pool_is_reused():
    assert models._shared_client() is models._shared_client()
