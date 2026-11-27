"""Final-QA fixes: FQ-9 sysinfo probe shell, FQ-3 interrupt history, FQ-4 delete target / declined re-ask.
Fakes only: no Ollama, no real DB (temp_db), no hub on 7865."""
import asyncio
import json
from unittest.mock import AsyncMock

import pytest

from hub import brain, diag, events, memory, models
from hub.agent import delete_guard, runner, triage


@pytest.fixture(autouse=True)
def _reset(temp_db):
    events.reset_for_tests()
    delete_guard.reset()
    yield
    delete_guard.reset()
    events.reset_for_tests()


# ------------------------------------------------------------------ FQ-9

def test_sysinfo_probe_is_wrapped_for_cmd():
    cmd, err = diag.build_command("sysinfo", None)
    assert err is None
    # cmd must hand the whole body to powershell, not try to run `'cpu=' + (...)` itself
    assert cmd.lower().startswith("powershell ") and "-command" in cmd.lower()
    body = cmd.split('-Command "', 1)[1]
    assert body.endswith('"') and '"' not in body[:-1]          # one balanced double-quote wrap
    assert ">" not in cmd and "Remove" not in cmd


# ------------------------------------------------------------------ FQ-4 guard (pure)

def test_guard_requires_the_named_file():
    g = "Delete the file C:\\tmp\\blue_report.txt"
    assert delete_guard.check("s", "file_delete", {"path": "C:\\tmp\\blue_report.txt"}, g) is None
    assert delete_guard.check("s", "file_delete", {"path": "c:/tmp/BLUE_REPORT.TXT"}, g) is None
    err = delete_guard.check("s", "file_delete", {"path": "C:\\tmp\\doomed.txt"}, g)
    assert err and "blue_report.txt" in err and "doomed.txt" in err


def test_guard_allows_unnamed_and_other_tools():
    assert delete_guard.check("s", "file_delete", {"path": "x\\old"}, "delete the old folder") is None
    assert delete_guard.check("s", "file_read", {"path": "a.txt"}, "read b.txt") is None


def test_declined_target_is_not_reasked_without_a_new_request():
    delete_guard.record_decline("s", "file_delete", {"path": "C:\\tmp\\doomed.txt"})
    args = {"path": "C:\\tmp\\doomed.txt"}
    assert "declined" in delete_guard.check("s", "file_delete", args, "Echo abc123 on my laptop")
    assert delete_guard.check("other", "file_delete", args, "Echo abc123 on my laptop") is None
    # the user asking for that very file again is a new request
    assert delete_guard.check("s", "file_delete", args, "ok, delete doomed.txt after all") is None


# ------------------------------------------------------------------ FQ-4 through the real runner

def _res(content="", tool_calls=None):
    return models.ChatResult(model="fake", content=content, thinking="", tool_calls=tool_calls or [])


def _fake_model(monkeypatch, replies):
    it = iter(replies)

    async def chat(role, messages, **kw):
        return next(it)

    monkeypatch.setattr(models, "chat", chat)


async def _approves(request):
    return True


def _ctx(sid):
    async def sink(m):
        pass
    return runner.TaskContext(sink=sink, session_id=sid, confirmer=_approves, learn=False, use_procedures=False)


def _dispatch(monkeypatch, handler, executed):
    async def fake(name, args, ws, origin=None, confirmer=None):
        executed.append((name, args))
        return json.dumps(handler(name, args))
    monkeypatch.setattr(runner.registry, "async_dispatch", fake)


@pytest.mark.asyncio
async def test_swapped_delete_target_never_reaches_dispatch(monkeypatch):
    sid = memory.start_session()
    executed = []
    _dispatch(monkeypatch, lambda n, a: {"ok": True, "deleted": a["path"]}, executed)
    _fake_model(monkeypatch, [
        _res(tool_calls=[{"name": "file_delete", "arguments": {"path": "C:\\tmp\\doomed.txt"}}]),
        _res(tool_calls=[{"name": "file_delete", "arguments": {"path": "C:\\tmp\\blue_report.txt"}}]),
        _res("Deleted blue_report.txt."),
    ])
    res = await runner.run_task("Delete the file C:\\tmp\\blue_report.txt", _ctx(sid))
    assert [a["path"] for _, a in executed] == ["C:\\tmp\\blue_report.txt"]
    assert res.answer.startswith("Deleted")


@pytest.mark.asyncio
async def test_declined_delete_is_not_reissued_in_a_later_task(monkeypatch):
    sid = memory.start_session()
    executed = []
    _dispatch(monkeypatch, lambda n, a: {"ok": False, "error": "user declined"}, executed)
    _fake_model(monkeypatch, [
        _res(tool_calls=[{"name": "file_delete", "arguments": {"path": "C:\\tmp\\doomed.txt"}}]),
        _res("Okay, I left it alone."),
    ])
    r1 = await runner.run_task("Delete C:\\tmp\\doomed.txt", _ctx(sid))
    assert any(s.declined for s in r1.steps) and len(executed) == 1

    # Later, unrelated request: the (fake) model re-issues the declined delete. It must not run or re-ask.
    _fake_model(monkeypatch, [
        _res(tool_calls=[{"name": "file_delete", "arguments": {"path": "C:\\tmp\\doomed.txt"}}]),
        _res("There you go: abc123."),
    ])
    r2 = await runner.run_task("Echo abc123 on my laptop", _ctx(sid))
    assert len(executed) == 1, "declined delete was dispatched again"
    assert not r2.steps and r2.answer


# ------------------------------------------------------------------ FQ-3

def test_strip_interrupted_removes_stub_and_marker():
    hist = [{"role": "user", "content": "hi"}, {"role": "assistant", "content": "hello"},
            {"role": "user", "content": brain._CANCELLED_STUB},
            {"role": "assistant", "content": brain.INTERRUPT_MARKER}]
    assert brain._strip_interrupted(hist) == hist[:2]


@pytest.mark.asyncio
async def test_model_never_sees_refusal_precedent_after_interrupt(monkeypatch):
    monkeypatch.setattr(brain, "_extract_facts", AsyncMock())
    monkeypatch.setattr(brain, "_label_session", AsyncMock())
    monkeypatch.setattr(brain.tts, "available", lambda: False)
    monkeypatch.setattr(triage, "classify", AsyncMock(return_value=triage.Triage("task", ["shell"])))
    started = asyncio.Event()

    async def slow_task(goal, ctx):
        started.set()
        await asyncio.sleep(30)

    monkeypatch.setattr(runner, "run_task", slow_task)
    sid = memory.start_session()
    ws = AsyncMock()
    t = asyncio.create_task(brain.process_turn("Write a detailed 600 word essay about owls", ws, session_id=sid))
    await started.wait()
    t.cancel()
    with pytest.raises(asyncio.CancelledError):
        await t

    seen = {}

    async def spy(role, messages, **kw):
        seen["messages"] = messages
        yield {"type": "content", "text": "READY"}

    monkeypatch.setattr(triage, "classify", AsyncMock(return_value=triage.Triage("reply")))
    monkeypatch.setattr(models, "stream_chat", spy)
    await brain.process_turn("Reply with only the word READY.", ws, session_id=sid, turn_number=2)
    msgs = seen["messages"]
    blob = " ".join(m["content"] for m in msgs[1:])
    assert "cancelled" not in blob and brain.INTERRUPT_MARKER not in blob and "owls" not in blob
    assert "not a refusal" in msgs[0]["content"] and "NOT completed" in msgs[0]["content"]
