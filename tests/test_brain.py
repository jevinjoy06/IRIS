"""brain.process_turn: triage -> fast-role reply | agent task (models.* mocked)."""
from unittest.mock import AsyncMock

import pytest

from hub import brain, devices, models
from hub.agent import runner, triage


@pytest.fixture(autouse=True)
def _reset_devices():
    devices.reset_for_tests()
    yield
    devices.reset_for_tests()


async def _fake_stream(role, messages, **kw):
    yield {"type": "content", "text": "Hey "}
    yield {"type": "content", "text": "there."}


def _no_background(monkeypatch):
    monkeypatch.setattr(brain, "_extract_facts", AsyncMock())
    monkeypatch.setattr(brain, "_label_session", AsyncMock())
    monkeypatch.setattr(brain.tts, "available", lambda: False)


@pytest.mark.asyncio
async def test_chitchat_uses_fast_reply_without_running_a_task(monkeypatch, temp_db):
    _no_background(monkeypatch)
    monkeypatch.setattr(triage, "classify", AsyncMock(return_value=triage.Triage("reply")))
    monkeypatch.setattr(models, "stream_chat", _fake_stream)
    run = AsyncMock()
    monkeypatch.setattr(runner, "run_task", run)
    ws = AsyncMock()

    await brain.process_turn("hi there", ws, session_id=None, turn_number=2)

    run.assert_not_called()
    sent = [c.args[0] for c in ws.send_json.call_args_list]
    assert [m["text"] for m in sent if m["type"] == "token"] == ["Hey ", "there."]
    assert sent[-1] == {"type": "done"}


@pytest.mark.asyncio
async def test_task_passes_origin_device_to_runner(monkeypatch, temp_db):
    _no_background(monkeypatch)
    devices.register_agent("laptop-host", "laptop", AsyncMock())
    monkeypatch.setattr(triage, "classify",
                        AsyncMock(return_value=triage.Triage("task", ["clipboard"])))
    captured = {}

    async def fake_run(goal, ctx):
        captured["ctx"] = ctx
        return runner.TaskResult(task_id="t", goal=goal, ok=True, answer="done")

    monkeypatch.setattr(runner, "run_task", fake_run)
    await brain.process_turn("what's on my clipboard", AsyncMock(), None, 2,
                             origin_device_id="laptop-host")
    assert captured["ctx"].origin_device_id == "laptop-host"
    assert captured["ctx"].hints == ["clipboard"]
    assert "laptop-host" in captured["ctx"].device_context


@pytest.mark.asyncio
async def test_reply_failure_falls_back_to_task(monkeypatch, temp_db):
    _no_background(monkeypatch)
    monkeypatch.setattr(triage, "classify", AsyncMock(return_value=triage.Triage("reply")))

    async def boom(role, messages, **kw):
        raise RuntimeError("model down")
        yield  # pragma: no cover

    monkeypatch.setattr(models, "stream_chat", boom)
    run = AsyncMock(return_value=runner.TaskResult(task_id="t", goal="g", ok=True, answer="ok"))
    monkeypatch.setattr(runner, "run_task", run)
    await brain.process_turn("tell me a joke", AsyncMock(), None, 2)
    run.assert_awaited_once()


@pytest.mark.asyncio
async def test_transient_tool_turns_skip_fact_extraction(monkeypatch, temp_db):
    monkeypatch.setattr(brain, "_label_session", AsyncMock())
    monkeypatch.setattr(brain.tts, "available", lambda: False)
    extract = AsyncMock()
    monkeypatch.setattr(brain, "_extract_facts", extract)
    monkeypatch.setattr(triage, "classify", AsyncMock(return_value=triage.Triage("task")))
    res = runner.TaskResult(task_id="t", goal="g", ok=True, answer="cpu is 5%",
                            tools_used={"system_info"})
    monkeypatch.setattr(runner, "run_task", AsyncMock(return_value=res))
    await brain.process_turn("cpu?", AsyncMock(), None, 2)
    import asyncio
    await asyncio.sleep(0)
    extract.assert_not_called()


@pytest.mark.asyncio
async def test_close_intent_returns_true(monkeypatch, temp_db):
    _no_background(monkeypatch)
    monkeypatch.setattr(brain, "_write_session_summary", AsyncMock())
    monkeypatch.setattr(triage, "classify", AsyncMock(return_value=triage.Triage("reply")))
    monkeypatch.setattr(models, "stream_chat", _fake_stream)
    ws = AsyncMock()
    assert await brain.process_turn("goodbye", ws, None, 2) is True


def test_system_prompt_lists_connected_devices():
    devices.register_hub_self()
    devices.register_agent("laptop-host", "laptop", AsyncMock())
    assert "laptop-host" in brain._device_context()
