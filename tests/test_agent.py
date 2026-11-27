"""Agent layer: triage, risk gate, procedures, task runner (models.* mocked)."""
import asyncio
import json
from unittest.mock import AsyncMock

import pytest

from hub import events, models, pending_confirmations
from hub.agent import procedures, risk, runner, triage


@pytest.fixture(autouse=True)
def _reset(temp_db):
    events.reset_for_tests()
    yield
    events.reset_for_tests()


def _res(content="", tool_calls=None, thinking=""):
    return models.ChatResult(model="fake", content=content, thinking=thinking,
                             tool_calls=tool_calls or [])


def _script(monkeypatch, replies):
    """Make models.chat return ``replies`` in order; returns the captured calls."""
    calls = []
    it = iter(replies)

    async def fake_chat(role, messages, **kw):
        calls.append({"role": role, "messages": [dict(m) for m in messages], **kw})
        return next(it)

    monkeypatch.setattr(models, "chat", fake_chat)
    return calls


# ------------------------------------------------------------------ triage

@pytest.mark.asyncio
@pytest.mark.parametrize("reply,kind", [
    ({"kind": "reply", "needs": []}, "reply"),
    ({"kind": "task", "needs": ["files"]}, "task"),
    ({"kind": "reply", "needs": ["clipboard"]}, "task"),   # contradiction -> task
    ({"kind": "banana"}, "task"),
    (["not", "a", "dict"], "task"),
])
async def test_triage_decisions(monkeypatch, reply, kind):
    monkeypatch.setattr(models, "chat_json", AsyncMock(return_value=reply))
    assert (await triage.classify("x")).kind == kind


@pytest.mark.asyncio
async def test_triage_error_fails_to_task(monkeypatch):
    monkeypatch.setattr(models, "chat_json", AsyncMock(side_effect=RuntimeError("down")))
    t = await triage.classify("x")
    assert t.kind == "task" and t.fallback


# ------------------------------------------------------------------ risk

def test_normalize_fails_closed():
    assert risk.normalize(None) is None
    assert risk.normalize("none") == "none"
    assert risk.normalize("weird") == "destructive"
    assert risk.normalize(True) == "destructive"


def test_declaration_kept_and_heuristic_only_upgrades():
    assert risk.assess("file_read", {"path": "x"}) == ("none", "")
    lvl, _ = risk.assess("run_python", {"code": "print(1)", "risk": "none"})
    assert lvl == "none"
    lvl, _ = risk.assess("run_python", {"code": "import shutil\nshutil.rmtree('x')", "risk": "none"})
    assert lvl == "destructive"
    lvl, _ = risk.assess("run_python", {"code": "print(1)", "risk": "outbound"})
    assert lvl == "outbound"          # never downgraded


def test_execute_command_destructive_flag_maps_into_risk():
    assert risk.assess("execute_command", {"command": "dir", "destructive": False,
                                           "risk": "none"})[0] == "none"
    assert risk.assess("execute_command", {"command": "dir", "destructive": True})[0] == "destructive"
    assert risk.assess("execute_command", {"command": "dir"})[0] == "destructive"  # fail closed
    assert risk.assess("execute_command", {"command": "rm -rf /tmp/x",
                                           "destructive": False})[0] == "destructive"


@pytest.mark.asyncio
async def test_confirmation_fails_closed_without_ws():
    ok, err = await risk.request_confirmation(None, tool="t", summary="s", risk="destructive",
                                              reason="r")
    assert not ok and "not executed" in err


@pytest.mark.asyncio
async def test_confirmation_message_shape_and_approval():
    ws = AsyncMock()

    async def approve():
        await asyncio.sleep(0.05)
        req = ws.send_json.call_args.args[0]
        pending_confirmations.resolve(req["request_id"], True)

    t = asyncio.create_task(approve())
    ok, err = await risk.request_confirmation(ws, tool="file_write", summary="s",
                                              risk="outbound", reason="why", timeout=5)
    await t
    req = ws.send_json.call_args.args[0]
    assert ok and err is None
    assert req["type"] == "confirm_required" and req["risk"] == "outbound" and req["reason"] == "why"


@pytest.mark.asyncio
async def test_confirmer_callback_deny():
    ok, err = await risk.request_confirmation(None, tool="t", summary="s", risk="spend",
                                              reason="r", confirmer=AsyncMock(return_value=False))
    assert not ok and "declined" in err


# ------------------------------------------------------------------ procedures

def test_procedure_save_find_merge_delete():
    pid = procedures.save("make a folder and write a hello file", ["mkdir", "write"],
                          ["execute_command", "file_write"])
    again = procedures.save("make a folder and write a hello file", ["mkdir", "write"], [])
    assert again == pid
    found = procedures.find("please make a folder then write hello file")
    assert found and found[0]["id"] == pid and found[0]["success_count"] == 2
    assert procedures.find("what is the weather in paris") == []
    assert "mkdir" in procedures.format_for_prompt(found)
    assert procedures.delete(pid) and not procedures.delete(pid)


@pytest.mark.asyncio
async def test_distill_uses_fast_role_and_falls_back(monkeypatch):
    steps = [{"tool": "a", "args": {}, "ok": True}, {"tool": "b", "args": {"x": 1}, "ok": True}]
    monkeypatch.setattr(models, "chat_json",
                        AsyncMock(return_value={"goal": "do thing", "steps": ["one", "two"]}))
    pid = await procedures.distill_and_save("do the thing", steps)
    assert procedures.list_procedures()[0]["steps"] == ["one", "two"] and pid
    monkeypatch.setattr(models, "chat_json", AsyncMock(side_effect=RuntimeError("x")))
    assert await procedures.distill_and_save("another unrelated zebra task", steps)
    assert await procedures.distill_and_save("g", steps[:1]) is None


# ------------------------------------------------------------------ runner

def _dispatch(monkeypatch, handler):
    async def fake(name, args, ws, origin=None, confirmer=None):
        return json.dumps(handler(name, args))
    monkeypatch.setattr(runner.registry, "async_dispatch", fake)


async def _human_approves(request):
    return True


def _ctx(**kw):
    sent = []
    # A human-facing confirmer: without one (and without a websocket) run_task
    # correctly treats the task as unattended/autonomous.
    kw.setdefault("confirmer", _human_approves)

    async def sink(m):
        sent.append(m)
    kw.setdefault("learn", False)
    kw.setdefault("use_procedures", False)
    return runner.TaskContext(sink=sink, **kw), sent


@pytest.mark.asyncio
async def test_runs_without_websocket_and_emits_activity(monkeypatch):
    sub = events.subscribe(["activity"])
    _script(monkeypatch, [
        _res(tool_calls=[{"name": "clipboard_read", "arguments": {}}]),
        _res("Your clipboard says hi."),
    ])
    _dispatch(monkeypatch, lambda n, a: {"ok": True, "text": "hi"})
    ctx, sent = _ctx()
    res = await runner.run_task("read my clipboard", ctx)
    assert res.ok and res.answer == "Your clipboard says hi." and res.tools_used == {"clipboard_read"}
    kinds = []
    while not sub.queue.empty():
        kinds.append(sub.queue.get_nowait()[1]["event"]["kind"])
    assert kinds[0] == "task_started" and kinds[-1] == "task_finished"
    assert {"plan", "step_started", "step_result"} <= set(kinds)
    assert "".join(m["text"] for m in sent if m["type"] == "token").strip() == res.answer
    assert sent[-1] == {"type": "done"}


@pytest.mark.asyncio
async def test_failure_fed_back_with_different_approach_and_dedup(monkeypatch):
    calls = _script(monkeypatch, [
        _res(tool_calls=[{"name": "execute_command", "arguments": {"command": "spotify"}}]),
        _res(tool_calls=[{"name": "execute_command", "arguments": {"command": "spotify"}}]),
        _res(tool_calls=[{"name": "execute_command", "arguments": {"command": "where spotify"}}]),
        _res("Found it."),
    ])
    executed = []

    def handler(name, args):
        executed.append(args["command"])
        if args["command"] == "spotify":
            return {"ok": False, "error": "not recognized"}
        return {"ok": True, "returncode": 0, "stdout": "C:\\x"}

    _dispatch(monkeypatch, handler)
    ctx, _ = _ctx()
    res = await runner.run_task("open spotify", ctx)
    assert executed == ["spotify", "where spotify"]          # identical retry not re-executed
    second = calls[1]["messages"][-1]["content"]
    assert "not recognized" in second and "DIFFERENT" in second.upper()
    assert res.ok and not res.steps[0].ok


@pytest.mark.asyncio
async def test_nonzero_returncode_counts_as_failure(monkeypatch):
    _script(monkeypatch, [_res(tool_calls=[{"name": "execute_command",
                                            "arguments": {"command": "x"}}]), _res("failed")])
    _dispatch(monkeypatch, lambda n, a: {"ok": True, "returncode": 1, "stderr": "boom"})
    ctx, _ = _ctx()
    res = await runner.run_task("x", ctx)
    assert res.steps[0].ok is False


@pytest.mark.asyncio
async def test_no_tool_answer_is_nudged_once(monkeypatch):
    calls = _script(monkeypatch, [
        _res("It is 3pm."),
        _res(tool_calls=[{"name": "system_info", "arguments": {}}]),
        _res("It's 3pm per the clock."),
    ])
    _dispatch(monkeypatch, lambda n, a: {"ok": True})
    ctx, _ = _ctx()
    res = await runner.run_task("time?", ctx)
    assert "without using any tool" in calls[1]["messages"][-1]["content"]
    assert res.answer == "It's 3pm per the clock."


@pytest.mark.asyncio
async def test_side_effect_gets_verification_nudge(monkeypatch):
    calls = _script(monkeypatch, [
        _res(tool_calls=[{"name": "file_write", "arguments": {"path": "a.txt", "content": "x"}}]),
        _res("Written."),
        _res(tool_calls=[{"name": "file_read", "arguments": {"path": "a.txt"}}]),
        _res("Written and confirmed."),
    ])
    _dispatch(monkeypatch, lambda n, a: {"ok": True})
    ctx, _ = _ctx()
    res = await runner.run_task("write a file", ctx)
    assert "confirm the change" in calls[2]["messages"][-1]["content"]
    assert res.answer == "Written and confirmed."


@pytest.mark.asyncio
async def test_step_budget_stops_and_reports_honestly(monkeypatch):
    n = {"i": 0}

    async def fake_chat(role, messages, **kw):
        if kw.get("tools") is None:
            return _res("I only got partway.")
        n["i"] += 1
        return _res(tool_calls=[{"name": "file_list", "arguments": {"path": str(n["i"])}}])

    monkeypatch.setattr(models, "chat", fake_chat)
    _dispatch(monkeypatch, lambda n_, a: {"ok": True})
    ctx, _ = _ctx(step_budget=3)
    res = await runner.run_task("loop over my files", ctx)   # names files, so the roam guard lets file_list run
    assert not res.ok and res.error == "budget" and len(res.steps) == 3
    assert "partway" in res.answer


@pytest.mark.asyncio
async def test_tool_timeout_is_reported_as_failure(monkeypatch):
    _script(monkeypatch, [_res(tool_calls=[{"name": "file_list", "arguments": {}}]), _res("slow")])

    async def slow(*a, **k):
        await asyncio.sleep(5)

    monkeypatch.setattr(runner.registry, "async_dispatch", slow)
    monkeypatch.setattr(runner.registry, "tool_timeout", lambda *a: 0.1)
    ctx, _ = _ctx()
    res = await runner.run_task("list my files", ctx)
    assert "timed out" in res.steps[0].result


@pytest.mark.asyncio
async def test_cancellation_emits_task_failed_and_propagates(monkeypatch):
    sub = events.subscribe(["activity"])

    async def hang(role, messages, **kw):
        await asyncio.sleep(30)

    monkeypatch.setattr(models, "chat", hang)
    ctx, _ = _ctx()
    t = asyncio.create_task(runner.run_task("x", ctx))
    await asyncio.sleep(0.1)
    assert runner.cancel() is True
    with pytest.raises(asyncio.CancelledError):
        await t
    last = None
    while not sub.queue.empty():
        last = sub.queue.get_nowait()[1]["event"]
    assert last["kind"] == "task_failed" and last["data"]["cancelled"]
    assert runner.running_tasks() == []


@pytest.mark.asyncio
async def test_model_crash_yields_error_not_exception(monkeypatch):
    monkeypatch.setattr(models, "chat", AsyncMock(side_effect=RuntimeError("ollama down")))
    ctx, sent = _ctx()
    res = await runner.run_task("x", ctx)
    assert not res.ok and "ollama down" in res.error
    # BUG-14: the user gets an honest reply (tokens), never an empty one
    assert res.answer and "?" not in res.answer and "tripped" not in res.answer
    assert "".join(m.get("text", "") for m in sent if m["type"] == "token").strip()


@pytest.mark.asyncio
async def test_successful_multistep_task_learns_and_retrieves_procedure(monkeypatch):
    _script(monkeypatch, [
        _res(tool_calls=[{"name": "execute_command", "arguments": {"command": "mkdir d"}}]),
        _res(tool_calls=[{"name": "file_write", "arguments": {"path": "d/a.txt", "content": "x"}}]),
        _res(tool_calls=[{"name": "file_list", "arguments": {"path": "d"}}]),
        _res("Done."),
    ])
    monkeypatch.setattr(models, "chat_json", AsyncMock(
        return_value={"goal": "make a folder with a text file", "steps": ["mkdir", "write"]}))
    _dispatch(monkeypatch, lambda n, a: {"ok": True, "returncode": 0})
    ctx, _ = _ctx(learn=True, use_procedures=True)
    res = await runner.run_task("make a folder with a text file", ctx)
    await runner.wait_background()
    assert res.ok and len(procedures.list_procedures()) == 1

    calls = _script(monkeypatch, [_res(tool_calls=[{"name": "file_list", "arguments": {}}]),
                                  _res("ok")])
    ctx2, _ = _ctx(use_procedures=True)
    res2 = await runner.run_task("make a folder with a text file", ctx2)
    assert res2.procedures_used
    assert "mkdir" in calls[0]["messages"][0]["content"]
