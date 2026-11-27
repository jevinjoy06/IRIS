"""Task outcomes: status reflects what actually happened, not the model's prose."""
import asyncio
import json
from unittest.mock import AsyncMock

import pytest

from hub import events, memory, models
from hub.agent import runner
from hub.agent.runner import StepRecord, classify_outcome


@pytest.fixture(autouse=True)
def _reset(temp_db):
    events.reset_for_tests()
    yield
    events.reset_for_tests()


def S(tool="file_write", ok=True, declined=False, **args):
    return StepRecord(tool=tool, args=args, ok=ok, result="" if ok else "boom", declined=declined)


# ------------------------------------------------------------------ pure classification

def test_all_ok_is_done():
    assert classify_outcome([S(), S("file_read")]) == ("done", None, False)


def test_denied_confirmation_is_declined_even_with_other_ok_steps():
    out, reason, _ = classify_outcome([S("file_list"), S("execute_command", ok=False, declined=True)])
    assert (out, reason) == ("declined", "declined")


def test_all_steps_failed_is_failed():
    out, reason, _ = classify_outcome([S(ok=False), S("app_open", ok=False)])
    assert out == "failed" and reason == "boom"


def test_some_ok_unresolved_failure_is_partial():
    assert classify_outcome([S("file_write", ok=False), S("file_read")])[0] == "partial"


def test_failure_then_retry_success_is_done_but_ambiguous():
    out, _r, ambiguous = classify_outcome([S("execute_command", ok=False), S("execute_command")])
    assert out == "done" and ambiguous


def test_failed_write_followed_only_by_read_check_stays_unresolved():
    assert classify_outcome([S("file_write", ok=False), S("file_list")])[0] == "partial"


def test_budget_and_time_and_model_error():
    assert classify_outcome([S()], stop_reason="budget")[0] == "partial"
    assert classify_outcome([S(ok=False)], stop_reason="budget")[0] == "failed"
    assert classify_outcome([S()], stop_reason="time")[0] == "timed_out"
    assert classify_outcome([], stop_reason="model_error")[0] == "failed"
    assert classify_outcome([S()], stop_reason="empty")[0] == "failed"


def test_no_steps():
    assert classify_outcome([], require_tool=True)[:2] == ("failed", "no_action")
    assert classify_outcome([], require_tool=False)[0] == "done"


def test_is_denial():
    assert runner.is_denial("user declined — not executed")
    assert runner.is_denial("confirmation timed out — not executed")
    assert not runner.is_denial("nobody is connected to approve this destructive action")
    assert not runner.is_denial(None)


# ------------------------------------------------------------------ end to end through run_task

def _res(content="", tool_calls=None):
    return models.ChatResult(model="fake", content=content, thinking="", tool_calls=tool_calls or [])


def _script(monkeypatch, replies):
    it = iter(replies)

    async def fake_chat(role, messages, **kw):
        return next(it)

    monkeypatch.setattr(models, "chat", fake_chat)


def _dispatch(monkeypatch, handler):
    async def fake(name, args, ws, origin=None, confirmer=None):
        return json.dumps(handler(name, args))
    monkeypatch.setattr(runner.registry, "async_dispatch", fake)


async def _yes(request):
    return True


async def _run(goal="do it", **kw):
    sub = events.subscribe(["activity"])
    kw.setdefault("confirmer", _yes)
    ctx = runner.TaskContext(sink=AsyncMock(), learn=False, use_procedures=False, **kw)
    res = await runner.run_task(goal, ctx)
    final = None
    while not sub.queue.empty():
        ev = sub.queue.get_nowait()[1]["event"]
        if ev["kind"] in ("task_finished", "task_failed"):
            final = ev
    return res, final


@pytest.mark.asyncio
async def test_done(monkeypatch):
    _script(monkeypatch, [_res(tool_calls=[{"name": "clipboard_read", "arguments": {}}]), _res("Hi.")])
    _dispatch(monkeypatch, lambda n, a: {"ok": True, "text": "hi"})
    res, ev = await _run()
    assert res.ok and res.outcome == "done"
    assert ev["kind"] == "task_finished" and ev["ok"] is True and ev["outcome"] == "done"


@pytest.mark.asyncio
async def test_declined_is_finished_not_ok(monkeypatch):
    _script(monkeypatch, [
        _res(tool_calls=[{"name": "execute_command", "arguments": {"command": "del x"}}]),
        _res("I did not delete it."),
    ])
    _dispatch(monkeypatch, lambda n, a: {"ok": False, "error": "user declined — not executed",
                                         "risk": "destructive"})
    res, ev = await _run()
    assert res.outcome == "declined" and not res.ok
    assert ev["kind"] == "task_finished" and ev["ok"] is False
    assert ev["outcome"] == "declined" and ev["data"]["outcome"] == "declined"
    assert ev["title"] == "You declined"


@pytest.mark.asyncio
async def test_all_attempts_failed(monkeypatch):
    _script(monkeypatch, [
        _res(tool_calls=[{"name": "execute_command", "arguments": {"command": "a"}}]),
        _res("It failed."),
        _res("Really can't."),
        _res("Nope."),
    ])
    _dispatch(monkeypatch, lambda n, a: {"ok": False, "error": "no such thing"})
    res, ev = await _run()
    assert res.outcome == "failed" and ev["kind"] == "task_failed" and ev["outcome"] == "failed"
    assert "no such thing" in ev["data"]["reason"]


@pytest.mark.asyncio
async def test_partial(monkeypatch):
    _script(monkeypatch, [
        _res(tool_calls=[{"name": "file_write", "arguments": {"path": "a"}},
                         {"name": "file_read", "arguments": {"path": "b"}}]),
        _res("One worked."),
        _res("One worked."),
        _res("One worked."),
    ])
    _dispatch(monkeypatch, lambda n, a: {"ok": n != "file_write", "error": "disk full", "text": "x"})
    res, ev = await _run("write one file and read another")   # names files, so the roam guard lets file_read run
    assert res.outcome == "partial" and ev["kind"] == "task_finished" and ev["ok"] is False


@pytest.mark.asyncio
async def test_model_error_is_failed(monkeypatch):
    monkeypatch.setattr(models, "chat", AsyncMock(side_effect=RuntimeError("ollama down")))
    res, ev = await _run()
    assert res.outcome == "failed" and ev["kind"] == "task_failed" and ev["data"]["reason"] == "model_error"


@pytest.mark.asyncio
async def test_empty_reply_is_failed(monkeypatch):
    _script(monkeypatch, [_res("")] * 40)
    res, ev = await _run(step_budget=2)
    assert res.outcome == "failed" and ev["outcome"] == "failed"


@pytest.mark.asyncio
async def test_time_budget_is_timed_out(monkeypatch):
    async def slow(role, messages, **kw):
        await asyncio.sleep(5)

    monkeypatch.setattr(models, "chat", slow)
    res, ev = await _run(time_budget_s=1.5)
    assert res.outcome == "timed_out" and ev["kind"] == "task_failed" and ev["ok"] is False


@pytest.mark.asyncio
async def test_cancelled_outcome(monkeypatch):
    sub = events.subscribe(["activity"])

    async def hang(role, messages, **kw):
        await asyncio.sleep(30)

    monkeypatch.setattr(models, "chat", hang)
    ctx = runner.TaskContext(sink=AsyncMock(), confirmer=_yes, learn=False, use_procedures=False)
    t = asyncio.create_task(runner.run_task("x", ctx))
    await asyncio.sleep(0.1)
    runner.cancel()
    with pytest.raises(asyncio.CancelledError):
        await t
    last = None
    while not sub.queue.empty():
        last = sub.queue.get_nowait()[1]["event"]
    assert last["outcome"] == "cancelled"


@pytest.mark.asyncio
async def test_self_assessment_only_downgrades(monkeypatch):
    # fail then succeed on retry (ambiguous); the agent says "partly" -> partial
    _script(monkeypatch, [
        _res(tool_calls=[{"name": "execute_command", "arguments": {"command": "a"}}]),
        _res(tool_calls=[{"name": "execute_command", "arguments": {"command": "b"}}]),
        _res("Did most of it."),
        _res("partly"),
    ])
    n = {"i": 0}

    def handler(name, args):
        n["i"] += 1
        return {"ok": n["i"] > 1, "error": "x", "stdout": "fine"}

    _dispatch(monkeypatch, handler)
    res, ev = await _run()
    assert res.outcome == "partial" and ev["data"]["reason"] == "self_assessment"


@pytest.mark.asyncio
async def test_self_assessment_cannot_upgrade(monkeypatch):
    _script(monkeypatch, [_res(tool_calls=[{"name": "file_write", "arguments": {"path": "a"}}]),
                          _res("Failed."), _res("Failed."), _res("Failed."), _res("yes")])
    _dispatch(monkeypatch, lambda n, a: {"ok": False, "error": "x"})
    res, _ = await _run()
    assert res.outcome == "failed"


@pytest.mark.asyncio
async def test_outcome_persisted_in_tasks_rest(monkeypatch):
    _script(monkeypatch, [
        _res(tool_calls=[{"name": "execute_command", "arguments": {"command": "del x"}}]),
        _res("Not deleted."),
    ])
    _dispatch(monkeypatch, lambda n, a: {"ok": False, "error": "user declined — not executed"})
    res, _ = await _run()
    task = next(t for t in memory.list_tasks() if t["task_id"] == res.task_id)
    assert task["outcome"] == "declined" and task["status"] == "finished"
    fin = [a for a in memory.list_activity(task_id=res.task_id) if a["kind"] == "task_finished"][0]
    assert fin["outcome"] == "declined" and fin["ok"] is False
