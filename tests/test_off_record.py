"""QW-06: off-the-record sessions store no turns, extract no facts, label/summarise nothing."""
from unittest.mock import AsyncMock

import pytest

from hub import brain, conversation, memory, models
from hub.agent import triage


async def _stream(role, messages, **kw):
    _stream.seen.append(messages)
    yield {"type": "content", "text": "ok."}


_stream.seen = []


def _setup(monkeypatch):
    _stream.seen = []
    monkeypatch.setattr(brain, "_extract_facts", AsyncMock())
    monkeypatch.setattr(brain, "_label_session", AsyncMock())
    monkeypatch.setattr(brain, "_write_session_summary", AsyncMock())
    monkeypatch.setattr(brain, "_detect_close_intent", AsyncMock(return_value=True))
    monkeypatch.setattr(brain.tts, "available", lambda: False)
    monkeypatch.setattr(triage, "classify", AsyncMock(return_value=triage.Triage("reply")))
    monkeypatch.setattr(models, "stream_chat", _stream)


def test_flag_roundtrip():
    conversation.set_off_record("s1", True)
    assert conversation.is_off_record("s1")
    conversation.set_off_record("s1", False)
    assert not conversation.is_off_record("s1")
    assert conversation.ephemeral_history("s1") == []


@pytest.mark.asyncio
async def test_off_record_stores_nothing(monkeypatch, temp_db):
    _setup(monkeypatch)
    sid = memory.start_session()
    conversation.set_off_record(sid, True)
    await brain.process_turn("secret thing", AsyncMock(), session_id=sid, turn_number=1)
    assert memory.get_recent_turns(sid, limit=10) == []
    brain._extract_facts.assert_not_called()
    brain._label_session.assert_not_called()
    brain._write_session_summary.assert_not_called()
    conversation.set_off_record(sid, False)


@pytest.mark.asyncio
async def test_off_record_keeps_in_session_context_in_memory(monkeypatch, temp_db):
    _setup(monkeypatch)
    sid = memory.start_session()
    conversation.set_off_record(sid, True)
    await brain.process_turn("first question", AsyncMock(), session_id=sid, turn_number=1)
    await brain.process_turn("second", AsyncMock(), session_id=sid, turn_number=2)
    assert any("first question" in m.get("content", "") for m in _stream.seen[-1])
    conversation.set_off_record(sid, False)  # leaving the mode forgets the scratch history
    assert conversation.ephemeral_history(sid) == []


@pytest.mark.asyncio
async def test_normal_session_unchanged(monkeypatch, temp_db):
    _setup(monkeypatch)
    sid = memory.start_session()
    await brain.process_turn("hello", AsyncMock(), session_id=sid, turn_number=2)
    assert [t["role"] for t in memory.get_recent_turns(sid, limit=10)] == ["user", "assistant"]


@pytest.mark.asyncio
async def test_ws_message_toggles_flag(temp_db):
    from hub import server

    class FakeWS:
        def __init__(self):
            self.sent = []

        async def send_json(self, m):
            self.sent.append(m)

    ws = FakeWS()
    conversation.attach(ws, "pc")
    sid = conversation.get(ws).session_id
    await server._handle_agent_message(ws, {"type": "off_record", "enabled": True}, {})
    assert conversation.is_off_record(sid)
    await server._handle_agent_message(ws, {"type": "off_record", "enabled": "yes"}, {})
    assert ws.sent[-1]["type"] == "error" and conversation.is_off_record(sid)
    conversation.detach(ws)  # last socket leaves: scratch state is dropped
    assert not conversation.is_off_record(sid)


@pytest.mark.asyncio
async def test_rotate_and_new_attach_carry_flag(temp_db):
    class FakeWS:
        async def send_json(self, m):
            pass

    ws = FakeWS()
    conv, _ = conversation.attach(ws, "pc")
    old = conv.session_id
    conversation.set_off_record(old, True)
    assert conversation.snapshot(conv, False)["off_record"] is True
    new = conversation.rotate(conv)  # goodbye / idle rotation
    assert new != old and conversation.is_off_record(new) and not conversation.is_off_record(old)
    conv2, _ = conversation.attach(ws, "pc", resume="new")  # "new conversation" from the client
    assert conv2.session_id != new and conversation.is_off_record(conv2.session_id)
    assert not conversation.is_off_record(new)
    assert conversation.snapshot(conv2, False)["off_record"] is True
    conversation.set_off_record(conv2.session_id, False)
    assert conversation.snapshot(conv2, False)["off_record"] is False
    conversation.detach(ws)
