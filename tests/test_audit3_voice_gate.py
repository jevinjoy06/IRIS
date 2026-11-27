"""Audit 3: a spoken request (replayable from a speaker/video) must confirm risky actions."""
import pytest

from hub import devices, events
from hub.agent import runner
from hub.tools import run_python
import tests.test_autonomous_risk as base

pytestmark = pytest.mark.asyncio


@pytest.fixture(autouse=True)
def _reset(temp_db):
    events.reset_for_tests()
    devices.reset_for_tests()
    yield


async def test_voice_turn_confirms_run_python(monkeypatch):
    rec = base._Recorder()
    monkeypatch.setattr(run_python, "run", rec)
    base._script(monkeypatch, [base._res(tool_calls=[base._py_call()]), base._res("ok")])
    c = base._confirmer(False)
    ctx = runner.TaskContext(confirmer=c, require_tool=False, learn=False, voice=True)
    await runner.run_task("run something", ctx)
    assert rec.calls == []
    assert len(c.seen) == 1 and "voice" in c.seen[0]["reason"]


async def test_typed_turn_is_unchanged(monkeypatch):
    rec = base._Recorder()
    monkeypatch.setattr(run_python, "run", rec)
    base._script(monkeypatch, [base._res(tool_calls=[base._py_call()]), base._res("ok")])
    c = base._confirmer(False)
    await runner.run_task("x", runner.TaskContext(confirmer=c, require_tool=False, learn=False))
    assert c.seen == [] and rec.calls


async def test_voice_read_only_needs_no_card(monkeypatch):
    base._script(monkeypatch, [base._res(tool_calls=[{"name": "system_info", "arguments": {}}]),
                               base._res("fine")])
    c = base._confirmer(False)
    result = await runner.run_task("x", runner.TaskContext(confirmer=c, require_tool=False,
                                                           learn=False, voice=True))
    assert c.seen == [] and result.steps[0].ok


async def test_voice_flag_not_sticky_across_tasks(monkeypatch):
    rec = base._Recorder()
    monkeypatch.setattr(run_python, "run", rec)
    base._script(monkeypatch, [base._res(tool_calls=[base._py_call()]), base._res("ok")])
    c = base._confirmer(True)
    await runner.run_task("x", runner.TaskContext(confirmer=c, require_tool=False, learn=False,
                                                  session_id="s-voice", voice=True))
    base._script(monkeypatch, [base._res(tool_calls=[base._py_call("print(2)")]), base._res("ok")])
    c2 = base._confirmer(False)
    await runner.run_task("y", runner.TaskContext(confirmer=c2, require_tool=False, learn=False,
                                                  session_id="s-voice"))
    assert c2.seen == []  # the next TYPED turn is not gated by the earlier spoken one


async def test_untrusted_plus_voice_stays_strict(monkeypatch):
    base._script(monkeypatch, [base._res("done")])
    ctx = runner.TaskContext(confirmer=base._confirmer(False), require_tool=False, learn=False,
                             voice=True, untrusted=True)
    await runner.run_task("x", ctx)
    assert runner._taint_level(ctx) == "strict" and "private" in ctx.taint_sources


async def test_clipboard_taint_plus_voice_is_strict(monkeypatch):
    base._script(monkeypatch, [base._res("done")])
    ctx = runner.TaskContext(confirmer=base._confirmer(False), require_tool=False, learn=False,
                             voice=True, tainted=True)
    await runner.run_task("x", ctx)
    assert runner._taint_level(ctx) == "strict"


async def test_voice_only_level_and_note_and_web_mix():
    only = runner.TaskContext(voice=True)
    only.tainted, only.taint_sources = True, {"voice"}
    assert runner._taint_level(only) == "low"
    assert "untrusted DATA" not in runner._caution_note(only)
    only.taint_sources.add("web")
    assert "untrusted DATA" in runner._caution_note(only)
    only.taint_sources.add("private")
    assert runner._taint_level(only) == "strict"
