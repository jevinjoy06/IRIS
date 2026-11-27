"""C02: models.set_backend seam + on_call_complete (GPU-seconds) listeners."""
import pytest

from hub import models


class Backend:
    def __init__(self, fail: bool = False):
        self.calls: list[dict] = []
        self.fail = fail

    async def chat(self, role, messages, **kw):
        self.calls.append({"role": role, "messages": messages, **kw})
        if self.fail:
            raise RuntimeError("boom")
        return models.ChatResult(model="stub-1", content='{"a": 1}')

    async def stream_chat(self, role, messages, **kw):
        self.calls.append({"role": role, "stream": True, "messages": messages, **kw})
        yield {"type": "content", "text": "hi"}
        yield {"type": "done", "result": models.ChatResult(model="stub-1", content="hi")}


@pytest.fixture(autouse=True)
def _clean():
    prev_b = models.set_backend(None)
    listeners = list(models._call_listeners)
    models._call_listeners.clear()
    yield
    models.set_backend(prev_b)
    models._call_listeners[:] = listeners


@pytest.mark.asyncio
async def test_chat_delegates_with_role_messages_tools():
    b = Backend()
    models.set_backend(b)
    msgs = [{"role": "user", "content": "hello"}]
    tools = [{"type": "function", "function": {"name": "t"}}]
    res = await models.chat("agent", msgs, tools=tools)
    assert res.model == "stub-1"
    assert b.calls[0]["role"] == "agent"
    assert b.calls[0]["messages"] == msgs
    assert b.calls[0]["tools"] == tools


@pytest.mark.asyncio
async def test_chat_json_uses_chat_backend():
    models.set_backend(Backend())
    assert await models.chat_json("fast", "give json") == {"a": 1}


@pytest.mark.asyncio
async def test_chat_json_prefers_backend_chat_json():
    class B(Backend):
        async def chat_json(self, role, prompt, **kw):
            return {"direct": prompt}

    models.set_backend(B())
    assert await models.chat_json("fast", "p") == {"direct": "p"}


@pytest.mark.asyncio
async def test_stream_chat_delegates():
    b = Backend()
    models.set_backend(b)
    evs = [e async for e in models.stream_chat("fast", [{"role": "user", "content": "x"}])]
    assert [e["type"] for e in evs] == ["content", "done"]
    assert b.calls[0]["stream"] is True


@pytest.mark.asyncio
async def test_listener_fires_on_success_and_failure():
    seen = []
    models.on_call_complete(lambda role, model, secs, ok: seen.append((role, model, ok, secs >= 0)))
    models.set_backend(Backend())
    await models.chat("fast", [])
    models.set_backend(Backend(fail=True))
    with pytest.raises(RuntimeError):
        await models.chat("agent", [])
    assert seen == [("fast", "stub-1", True, True), ("agent", "", False, True)]


@pytest.mark.asyncio
async def test_listener_fires_for_stream_and_broken_listener_is_isolated():
    seen = []

    def bad(*a):
        raise ValueError("listener bug")

    models.on_call_complete(bad)
    models.on_call_complete(lambda *a: seen.append(a[:2] + (a[3],)))
    models.set_backend(Backend())
    _ = [e async for e in models.stream_chat("fast", [])]
    assert seen == [("fast", "stub-1", True)]


@pytest.mark.asyncio
async def test_no_backend_runs_real_path_and_reports(monkeypatch):
    """With no backend the original chain runs (residency/budget logic intact) and listeners still fire."""
    seen = []
    models.on_call_complete(lambda *a: seen.append(a))

    async def fake_chain(role, messages, tools, think, fmt, options, timeout, skip):
        return models.ChatResult(model="real-m", content="ok")

    monkeypatch.setattr(models, "_chat_chain", fake_chain)
    res = await models.chat("fast", [{"role": "user", "content": "x"}])
    assert res.content == "ok"
    assert seen and seen[0][:2] == ("fast", "real-m") and seen[0][3] is True
    assert models.get_backend() is None


@pytest.mark.asyncio
async def test_no_backend_stream_still_uses_stream_one(monkeypatch):
    async def fake_stream(model, role, messages, tools, think, opts, timeout):
        yield {"type": "content", "text": "z"}
        yield {"type": "done", "result": models.ChatResult(model=model, content="z")}

    monkeypatch.setattr(models, "_stream_one", fake_stream)
    evs = [e async for e in models.stream_chat("fast", [{"role": "user", "content": "x"}])]
    assert evs[-1]["type"] == "done"
