"""BUG-13 (residency-aware routing) and BUG-14 (model failure handling)."""
import httpx
import pytest

from hub import events, models
from hub.agent import runner


@pytest.fixture(autouse=True)
def _reset(temp_db, monkeypatch):
    events.reset_for_tests()
    models._ps_cache = None
    models._last_served.clear()
    monkeypatch.setenv("IRIS_MODEL_BACKOFF_S", "0")
    monkeypatch.setattr(models, "load_roles", lambda: {
        "fast": ["small", "mid"], "agent": ["big", "mid"], "code": [], "vision": ["eyes"]})
    yield
    models._ps_cache = None
    events.reset_for_tests()


def _ps(monkeypatch, resident: dict[str, int], calls: list | None = None):
    """Mock /api/ps (resident = {name: context_length})."""
    def handler(request: httpx.Request) -> httpx.Response:
        if calls is not None:
            calls.append(request.url.path)
        return httpx.Response(200, json={"models": [
            {"name": n, "model": n, "context_length": c} for n, c in resident.items()]})
    transport = httpx.MockTransport(handler)
    monkeypatch.setattr(models, "_client",
                        lambda t: httpx.AsyncClient(transport=transport, base_url="http://x"))


def _spy_chat_one(monkeypatch):
    seen = []

    async def fake(model, role, messages, tools, think, fmt, options, timeout):
        seen.append({"model": model, "options": options, "think": think})
        return models.ChatResult(model=model, content="ok")

    monkeypatch.setattr(models, "_chat_one", fake)
    return seen


# ------------------------------------------------------------- BUG-13 routing

@pytest.mark.asyncio
async def test_fast_routes_to_resident_agent_model_with_its_context(monkeypatch):
    monkeypatch.setenv("IRIS_RESIDENCY_ROUTING", "1")
    _ps(monkeypatch, {"big": 16384})
    seen = _spy_chat_one(monkeypatch)
    res = await models.chat("fast", [{"role": "user", "content": "hi"}], think=False)
    assert seen[0]["model"] == "big"
    assert seen[0]["options"]["num_ctx"] == 16384   # reuse loaded ctx -> no reload
    assert res.served_by == "big" and res.routed
    served = models.last_served()["fast"]
    assert served["model"] == "big" and served["routed"] is True


@pytest.mark.asyncio
async def test_fast_primary_resident_is_not_rerouted(monkeypatch):
    monkeypatch.setenv("IRIS_RESIDENCY_ROUTING", "1")
    _ps(monkeypatch, {"small": 8192, "big": 16384})
    seen = _spy_chat_one(monkeypatch)
    res = await models.chat("fast", [{"role": "user", "content": "hi"}])
    assert seen[0]["model"] == "small" and not res.routed


@pytest.mark.asyncio
async def test_nothing_resident_uses_normal_chain(monkeypatch):
    monkeypatch.setenv("IRIS_RESIDENCY_ROUTING", "1")
    _ps(monkeypatch, {})
    seen = _spy_chat_one(monkeypatch)
    await models.chat("fast", [{"role": "user", "content": "hi"}])
    assert seen[0]["model"] == "small"


@pytest.mark.asyncio
async def test_agent_and_vision_never_rerouted(monkeypatch):
    monkeypatch.setenv("IRIS_RESIDENCY_ROUTING", "1")
    _ps(monkeypatch, {"mid": 8192})
    seen = _spy_chat_one(monkeypatch)
    await models.chat("agent", [{"role": "user", "content": "x"}])
    await models.chat("vision", [{"role": "user", "content": "x"}])
    assert [s["model"] for s in seen] == ["big", "eyes"]


@pytest.mark.asyncio
async def test_unrelated_resident_model_is_ignored(monkeypatch):
    monkeypatch.setenv("IRIS_RESIDENCY_ROUTING", "1")
    _ps(monkeypatch, {"eyes": 8192})   # vision model resident: not a text-chain model
    seen = _spy_chat_one(monkeypatch)
    await models.chat("fast", [{"role": "user", "content": "x"}])
    assert seen[0]["model"] == "small"


@pytest.mark.asyncio
async def test_switch_off_disables_routing(monkeypatch):
    monkeypatch.setenv("IRIS_RESIDENCY_ROUTING", "0")
    calls: list = []
    _ps(monkeypatch, {"big": 16384}, calls)
    seen = _spy_chat_one(monkeypatch)
    await models.chat("fast", [{"role": "user", "content": "x"}])
    assert seen[0]["model"] == "small" and calls == []


@pytest.mark.asyncio
async def test_ps_is_cached_for_a_couple_of_seconds(monkeypatch):
    monkeypatch.setenv("IRIS_RESIDENCY_ROUTING", "1")
    calls: list = []
    _ps(monkeypatch, {"big": 16384}, calls)
    _spy_chat_one(monkeypatch)
    for _ in range(3):
        await models.chat("fast", [{"role": "user", "content": "x"}])
    assert calls == ["/api/ps"]


@pytest.mark.asyncio
async def test_routed_failure_falls_back_to_normal_chain(monkeypatch):
    monkeypatch.setenv("IRIS_RESIDENCY_ROUTING", "1")
    _ps(monkeypatch, {"big": 16384})
    order = []

    async def fake(model, role, messages, tools, think, fmt, options, timeout):
        order.append(model)
        if model == "big":
            raise httpx.ConnectError("boom")
        return models.ChatResult(model=model, content="ok")

    monkeypatch.setattr(models, "_chat_one", fake)
    res = await models.chat("fast", [{"role": "user", "content": "x"}])
    assert res.model == "small" and not res.routed
    assert order[0] == "big" and order[-1] == "small"


@pytest.mark.asyncio
async def test_ps_unreachable_means_nothing_known_resident(monkeypatch):
    def handler(request):
        raise httpx.ConnectError("down")
    t = httpx.MockTransport(handler)
    monkeypatch.setattr(models, "_client",
                        lambda _t: httpx.AsyncClient(transport=t, base_url="http://x"))
    assert await models.resident_models() == {}


@pytest.mark.asyncio
async def test_stream_chat_routes_and_marks_served_by(monkeypatch):
    monkeypatch.setenv("IRIS_RESIDENCY_ROUTING", "1")
    _ps(monkeypatch, {"big": 16384})

    async def fake_stream(model, role, messages, tools, think, options, timeout):
        yield {"type": "content", "text": "hi"}
        yield {"type": "done", "result": models.ChatResult(model=model, content="hi")}

    monkeypatch.setattr(models, "_stream_one", fake_stream)
    evs = [e async for e in models.stream_chat("fast", [{"role": "user", "content": "x"}])]
    assert evs[-1]["result"].served_by == "big" and evs[-1]["result"].routed


# ------------------------------------------------------- BUG-14 failure paths

def _status_err(code, text="parse error"):
    req = httpx.Request("POST", "http://x/api/chat")
    return httpx.HTTPStatusError(f"{code}: {text}", request=req,
                                 response=httpx.Response(code, request=req, text=text))


@pytest.mark.asyncio
async def test_transient_500_is_retried_then_succeeds(monkeypatch):
    seen = []

    async def fake(model, role, messages, tools, think, fmt, options, timeout):
        seen.append((model, (options or {}).get("temperature")))
        if len(seen) == 1:
            raise _status_err(500)
        return models.ChatResult(model=model, content="ok")

    monkeypatch.setattr(models, "_chat_one", fake)
    res = await models.chat("agent", [{"role": "user", "content": "x"}])
    assert res.model == "big" and [m for m, _ in seen] == ["big", "big"]
    assert seen[1][1] > 0.1   # retry nudges temperature


@pytest.mark.asyncio
async def test_persistent_500_falls_through_to_fallback_model(monkeypatch):
    order = []

    async def fake(model, role, messages, tools, think, fmt, options, timeout):
        order.append(model)
        if model == "big":
            raise _status_err(500)
        return models.ChatResult(model=model, content="from fallback")

    monkeypatch.setattr(models, "_chat_one", fake)
    res = await models.chat("agent", [{"role": "user", "content": "x"}])
    assert res.model == "mid" and order == ["big", "big", "mid"]


@pytest.mark.asyncio
async def test_4xx_is_not_retried(monkeypatch):
    order = []

    async def fake(model, role, messages, tools, think, fmt, options, timeout):
        order.append(model)
        raise _status_err(404, "model not found")

    monkeypatch.setattr(models, "_chat_one", fake)
    with pytest.raises(RuntimeError):
        await models.chat("agent", [{"role": "user", "content": "x"}])
    assert order == ["big", "mid"]


@pytest.mark.asyncio
async def test_stream_500_before_content_retries_then_falls_back(monkeypatch):
    order = []

    async def fake_stream(model, role, messages, tools, think, options, timeout):
        order.append(model)
        if model == "big":
            raise _status_err(500)
        yield {"type": "content", "text": "hi"}
        yield {"type": "done", "result": models.ChatResult(model=model, content="hi")}

    monkeypatch.setattr(models, "_stream_one", fake_stream)
    evs = [e async for e in models.stream_chat("agent", [{"role": "user", "content": "x"}])]
    assert order == ["big", "big", "mid"] and evs[-1]["result"].model == "mid"


@pytest.mark.asyncio
async def test_stream_failure_after_content_is_not_retried(monkeypatch):
    async def fake_stream(model, role, messages, tools, think, options, timeout):
        yield {"type": "content", "text": "partial"}
        raise models._Emitted("died mid-stream")

    monkeypatch.setattr(models, "_stream_one", fake_stream)
    with pytest.raises(models._Emitted):
        async for _ in models.stream_chat("agent", [{"role": "user", "content": "x"}]):
            pass


def test_http_error_body_is_kept_in_message():
    req = httpx.Request("POST", "http://x/api/chat")
    r = httpx.Response(500, request=req, text='{"error":"error parsing tool call"}')
    with pytest.raises(httpx.HTTPStatusError, match="error parsing tool call"):
        models._raise_for_status(r)


@pytest.mark.asyncio
async def test_all_models_failing_gives_honest_reply_and_task_failed(monkeypatch):
    async def boom(model, role, messages, tools, think, fmt, options, timeout):
        raise _status_err(500, "kaput")

    monkeypatch.setattr(models, "_chat_one", boom)
    sent = []

    async def sink(m):
        sent.append(m)

    ctx = runner.TaskContext(sink=sink, send_done=True, learn=False, use_procedures=False,
                             confirmer=lambda *a, **k: None)
    sub = events.subscribe(["activity"])
    res = await runner.run_task("do a thing", ctx)
    assert not res.ok and res.answer.strip()
    said = "".join(m.get("text", "") for m in sent if m["type"] == "token")
    assert said.strip() == res.answer.strip()
    assert sent[-1]["type"] == "done"
    evs = []
    while not sub.queue.empty():
        evs.append(sub.queue.get_nowait()[1]["event"])
    failed = [e for e in evs if e["kind"] == "task_failed"]
    assert failed and "kaput" in (failed[-1].get("detail") or "")
    assert failed[-1]["data"]["reason"] == "model_error"
    assert not [e for e in evs if e["kind"] == "task_finished"]
