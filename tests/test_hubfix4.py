"""hubfix4: BUG-18 (interrupt leaves clean history) and BUG-19 (first-token / inactivity timeouts)."""
import asyncio
from unittest.mock import AsyncMock

import pytest

from hub import brain, memory, models
from hub.agent import runner, triage


def _no_background(monkeypatch):
    monkeypatch.setattr(brain, "_extract_facts", AsyncMock())
    monkeypatch.setattr(brain, "_label_session", AsyncMock())
    monkeypatch.setattr(brain.tts, "available", lambda: False)


@pytest.mark.asyncio
async def test_cancel_saves_marker_and_next_history_is_clean(monkeypatch, temp_db):
    _no_background(monkeypatch)
    monkeypatch.setattr(triage, "classify",
                        AsyncMock(return_value=triage.Triage("task", ["shell"])))
    started = asyncio.Event()

    async def slow_task(goal, ctx):
        memory.save_turn(ctx.session_id, "tool", "partial output", tool_name="execute_command")
        started.set()
        await asyncio.sleep(30)

    monkeypatch.setattr(runner, "run_task", slow_task)
    sid = memory.start_session()
    ws = AsyncMock()
    t = asyncio.create_task(brain.process_turn("Run sleep 20", ws, session_id=sid))
    await started.wait()
    t.cancel()
    with pytest.raises(asyncio.CancelledError):
        await t

    hist = brain._history(sid)
    assert hist[-1] == {"role": "assistant", "content": brain.INTERRUPT_MARKER}
    assert all(m["role"] in ("user", "assistant") for m in hist)
    assert "sleep" not in " ".join(m["content"] for m in hist)
    assert brain._was_interrupted(hist)

    seen = {}

    async def spy(role, messages, **kw):
        seen["sys"] = messages[0]["content"]
        yield {"type": "content", "text": "READY"}

    monkeypatch.setattr(triage, "classify", AsyncMock(return_value=triage.Triage("reply")))
    monkeypatch.setattr(models, "stream_chat", spy)
    await brain.process_turn("Reply with only the word READY.", ws, session_id=sid, turn_number=2)
    assert "NOT completed" in seen["sys"]


@pytest.mark.asyncio
async def test_turn_sink_drops_frames_after_cancel():
    ws = AsyncMock()
    sink = brain._TurnSink(ws)
    await sink.send_json({"type": "token", "text": "a"})
    sink.cancelled = True
    await sink.send_json({"type": "token", "text": "late"})
    await sink.send_json({"type": "done"})
    assert [c.args[0]["text"] for c in ws.send_json.call_args_list] == ["a"]


@pytest.mark.asyncio
async def test_tokens_after_cancel_never_reach_socket(monkeypatch, temp_db):
    _no_background(monkeypatch)
    monkeypatch.setattr(triage, "classify", AsyncMock(return_value=triage.Triage("reply")))
    gate = asyncio.Event()

    async def stream(role, messages, **kw):
        yield {"type": "content", "text": "one "}
        await gate.wait()
        yield {"type": "content", "text": "late"}

    monkeypatch.setattr(models, "stream_chat", stream)
    ws = AsyncMock()
    t = asyncio.create_task(brain.process_turn("tell me something interesting about octopuses", ws, turn_number=2))  # not a bare greeting (those skip the model)
    await asyncio.sleep(0.05)
    t.cancel()
    gate.set()
    with pytest.raises(asyncio.CancelledError):
        await t
    texts = [c.args[0].get("text") for c in ws.send_json.call_args_list]
    assert "late" not in texts
