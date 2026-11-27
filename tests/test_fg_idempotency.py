"""R3-05: a replayed turn (500 / fallback) executes each side-effecting tool once."""
import asyncio
import json
import random
import sqlite3

import pytest

from hub import devices, events, models
from hub.agent import journal, runner
from hub.tools import registry

TOOLS = [{"type": "function", "function": {"name": n, "description": n, "parameters": {"type": "object"}}}
         for n in ("file_write", "system_info")]


@pytest.fixture(autouse=True)
def _reset(temp_db, tmp_path):
    events.reset_for_tests()
    devices.reset_for_tests()
    journal.set_default(journal.Journal(tmp_path / "fg_journal.db"))
    yield
    journal.default().close()
    journal.set_default(None)
    events.reset_for_tests()


@pytest.fixture
def dispatched(monkeypatch):
    calls = []

    async def fake(name, args, ws, device, confirmer=None):
        calls.append((name, json.dumps(args, sort_keys=True)))
        return json.dumps({"ok": True, "n": len(calls)})

    monkeypatch.setattr(registry, "async_dispatch", fake)
    return calls


def _call(path="a.txt"):
    return {"name": "file_write", "arguments": {"path": path, "content": "x"}}


def _res(content="", calls=None):
    return models.ChatResult(model="fake", content=content, tool_calls=calls or [])


def _ctx(**kw):
    async def yes(_r):
        return True
    return runner.TaskContext(confirmer=yes, require_tool=False, learn=False, tools=TOOLS, **kw)


def _script(monkeypatch, steps):
    it = iter(steps)

    async def chat(role, messages, **kw):
        s = next(it)
        if isinstance(s, Exception):
            raise s
        return s

    monkeypatch.setattr(models, "chat", chat)


@pytest.mark.asyncio
async def test_500_then_fallback_replay_executes_once(monkeypatch, dispatched):
    # round 1 executes; round 2 hits a 500, the simplified retry 500s too, then the chain
    # falls back to the next model, which replays the same call.
    monkeypatch.setattr(runner, "_next_in_chain", lambda skip: "qwen")
    r = RuntimeError("500 boom")
    r.failed = ("gpt-oss",)
    _script(monkeypatch, [_res(calls=[_call()]), r, r, _res(calls=[_call()]),
                          _res("Done, written once."), _res("Done, written once.")])  # 2nd: after verify nudge
    result = await runner.run_task("write a.txt", _ctx())
    assert len(dispatched) == 1
    assert len(result.steps) == 1                      # one audit row
    assert result.error is None, result.error
    assert result.answer == "Done, written once."


@pytest.mark.asyncio
async def test_different_args_is_a_different_key(monkeypatch, dispatched):
    _script(monkeypatch, [_res(calls=[_call("a"), _call("b"), _call("a")]), _res("ok")])
    await runner.run_task("x", _ctx())
    assert [c[1] for c in dispatched].count(dispatched[0][1]) == 1 and len(dispatched) == 2


@pytest.mark.asyncio
async def test_write_cap_counts_once(monkeypatch, dispatched):
    _script(monkeypatch, [_res(calls=[_call(), _call(), _call()]), _res("ok"), _res("ok")])
    result = await runner.run_task("x", _ctx(step_budget=2))
    assert len(dispatched) == 1                        # replays didn't exhaust the 2-step budget
    assert result.error != "budget" and result.answer == "ok"


@pytest.mark.asyncio
async def test_dedup_result_is_marked(monkeypatch, dispatched):
    seen = []

    async def chat(role, messages, **kw):
        seen.append(messages)
        return _res(calls=[_call(), _call()]) if len(seen) == 1 else _res("ok")

    monkeypatch.setattr(models, "chat", chat)
    await runner.run_task("x", _ctx())
    tool_msgs = [m for m in seen[1] if m["role"] == "tool"]
    assert json.loads(tool_msgs[1]["content"].split("\n\n")[0])["deduplicated"] is True
    assert "deduplicated" not in tool_msgs[0]["content"]


@pytest.mark.asyncio
async def test_read_only_repeat_not_journaled(monkeypatch, dispatched):
    _script(monkeypatch, [_res(calls=[{"name": "system_info", "arguments": {}}]), _res("ok")])
    await runner.run_task("x", _ctx())
    assert journal.default().lookup("any", "system_info", {}) is None
    assert len(dispatched) == 1


@pytest.mark.asyncio
async def test_failed_call_is_not_journaled(monkeypatch):
    async def fake(name, args, ws, device, confirmer=None):
        return json.dumps({"ok": False, "error": "disk busy"})

    monkeypatch.setattr(registry, "async_dispatch", fake)
    _script(monkeypatch, [_res(calls=[_call()]), _res("ok")])
    result = await runner.run_task("x", _ctx())
    assert journal.default().lookup(result.task_id, "file_write", _call()["arguments"]) is None


# --------------------------------------------------------------- journal unit + interleavings

def test_journal_crash_safe_across_reopen(tmp_path):
    p = tmp_path / "j.db"
    j = journal.Journal(p)
    assert j.record("t1", "file_write", {"b": 1, "a": 2}, '{"ok": true}')
    j.close()                                          # simulate crash/restart
    j2 = journal.Journal(p)
    assert j2.lookup("t1", "file_write", {"a": 2, "b": 1}) == '{"ok": true}'   # canonical args
    assert j2.lookup("t2", "file_write", {"a": 2, "b": 1}) is None             # per turn
    assert not j2.record("t1", "file_write", {"a": 2, "b": 1}, "other")        # first wins
    assert sqlite3.connect(p).execute("select count(*) from fg_journal").fetchone()[0] == 1


def test_journal_error_is_a_miss_not_a_crash(tmp_path):
    j = journal.Journal(tmp_path / "j.db")
    j.close()
    assert j.lookup("t", "x", {}) is None and j.record("t", "x", {}, "r") is False


@pytest.mark.parametrize("seed", range(40))
def test_random_interleavings_at_most_one_execution_per_key(seed, tmp_path):
    rng = random.Random(seed)
    j = journal.Journal(tmp_path / f"j{seed}.db")
    executed: dict[tuple, int] = {}
    keys = [(f"t{rng.randrange(3)}", rng.choice(["file_write", "send"]), {"p": rng.randrange(3)})
            for _ in range(60)]
    for turn, tool, args in keys:                      # each iteration = a call, retry or fallback replay
        if j.lookup(turn, tool, args) is None:
            if rng.random() < 0.3:
                continue                               # execution failed / crashed before record
            executed[(turn, tool, json.dumps(args))] = executed.get((turn, tool, json.dumps(args)), 0) + 1
            j.record(turn, tool, args, "{}")
    assert all(v == 1 for v in executed.values())
    j.close()
