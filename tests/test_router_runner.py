"""Tool router wired into the agent runner: visibility is not permission (models.chat and dispatch are faked)."""
import json

import pytest

from hub import events, models
from hub.agent import runner
from hub.tools import registry, router


@pytest.fixture(autouse=True)
def _reset(temp_db):
    events.reset_for_tests()
    yield
    events.reset_for_tests()


def _res(content="", tool_calls=None):
    return models.ChatResult(model="fake", content=content, thinking="", tool_calls=tool_calls or [])


def _script(monkeypatch, replies):
    calls = []
    it = iter(replies)

    async def fake_chat(role, messages, **kw):
        calls.append({"role": role, "messages": [dict(m) for m in messages], **kw})
        return next(it)

    monkeypatch.setattr(models, "chat", fake_chat)
    return calls


def _dispatch(monkeypatch, handler):
    ran = []

    async def fake(name, args, ws, origin=None, confirmer=None):
        ran.append(name)
        return json.dumps(handler(name, args))
    monkeypatch.setattr(runner.registry, "async_dispatch", fake)
    return ran


def _ctx(confirmer=None, **kw):
    async def approve(request):
        return True

    async def sink(m):
        pass
    return runner.TaskContext(sink=sink, confirmer=confirmer or approve, learn=False, use_procedures=False, **kw)


def _offered(call):
    return {t["function"]["name"] for t in call["tools"]}


@pytest.mark.asyncio
async def test_task_is_offered_a_routed_subset_not_everything(monkeypatch):
    calls = _script(monkeypatch, [_res("It is 5 minutes.")])
    _dispatch(monkeypatch, lambda n, a: {"ok": True})
    everything = {t["function"]["name"] for t in registry.active_tool_definitions()}
    await runner.run_task("set a timer for 10 minutes", _ctx())
    offered = _offered(calls[0])
    assert "timer_set" in offered and len(offered) <= router.MAX_TOOLS
    assert len(offered) < len(everything)
    assert len(json.dumps(calls[0]["tools"])) <= router.default_budget_chars()


@pytest.mark.asyncio
async def test_activity_thought_has_counts_not_goal(monkeypatch):
    sub = events.subscribe(["activity"])
    _script(monkeypatch, [_res("done")])
    _dispatch(monkeypatch, lambda n, a: {"ok": True})
    await runner.run_task("secret-goal-zebracorn about timers", _ctx())
    texts = []
    while not sub.queue.empty():
        ev = sub.queue.get_nowait()[1]["event"]
        if ev["kind"] == "thought":
            texts.append(ev["summary"] if "summary" in ev else str(ev))
    offering = [t for t in texts if "Offering" in t and " of " in t]
    assert offering and "zebracorn" not in offering[0]


@pytest.mark.asyncio
async def test_hidden_tool_call_is_refused_and_never_executed(monkeypatch):
    goal = "set a timer for 10 minutes"
    assert "ee_calc" not in router.select_tools(goal, None, registry.active_tool_definitions()).names
    calls = _script(monkeypatch, [
        _res(tool_calls=[{"name": "ee_calc", "arguments": {"op": "led_resistor"}}]),
        _res("I could not."),
    ])
    ran = _dispatch(monkeypatch, lambda n, a: {"ok": True})
    res = await runner.run_task(goal, _ctx())
    assert ran == []                                   # never executed
    fed_back = calls[1]["messages"][-1]["content"]
    assert "find_tools" in fed_back and "not offered" in fed_back
    assert not res.steps or not res.steps[0].ok


@pytest.mark.asyncio
async def test_truly_unknown_tool_keeps_the_old_error(monkeypatch):
    calls = _script(monkeypatch, [_res(tool_calls=[{"name": "no_such_tool", "arguments": {}}]), _res("ok")])
    ran = _dispatch(monkeypatch, lambda n, a: {"ok": True})
    await runner.run_task("set a timer for 10 minutes", _ctx())
    assert ran == [] and "unknown tool" in calls[1]["messages"][-1]["content"]


@pytest.mark.asyncio
async def test_find_tools_matches_join_the_offer_and_can_then_run(monkeypatch):
    goal = "set a timer for 10 minutes"
    calls = _script(monkeypatch, [
        _res(tool_calls=[{"name": "find_tools", "arguments": {"query": "resistor"}}]),
        _res(tool_calls=[{"name": "ee_calc", "arguments": {"op": "led_resistor"}}]),
        _res("Use 150 ohms."),
    ])

    def handler(name, args):
        if name == "find_tools":
            return {"ok": True, "tools": [{"name": "ee_calc", "purpose": "electronics"}]}
        return {"ok": True, "result": "150"}

    ran = _dispatch(monkeypatch, handler)
    await runner.run_task(goal, _ctx())
    assert "ee_calc" not in _offered(calls[0])
    assert "ee_calc" in _offered(calls[1]) and set(_offered(calls[0])) <= _offered(calls[1])
    assert ran == ["find_tools", "ee_calc"]


@pytest.mark.asyncio
async def test_find_tools_expansion_is_capped_per_task(monkeypatch):
    names = sorted({t["function"]["name"] for t in registry.active_tool_definitions()}
                   - set(router.select_tools("hi", None, registry.active_tool_definitions()).names))[:40]
    calls = _script(monkeypatch, [_res(tool_calls=[{"name": "find_tools", "arguments": {"query": "x"}}]), _res("ok")])
    _dispatch(monkeypatch, lambda n, a: {"ok": True, "tools": [{"name": x} for x in names]})
    await runner.run_task("hi", _ctx())
    added = _offered(calls[1]) - _offered(calls[0])
    assert 0 < len(added) <= router.MAX_EXTRA


@pytest.mark.asyncio
async def test_find_tools_cannot_expand_to_a_name_that_does_not_exist(monkeypatch):
    calls = _script(monkeypatch, [_res(tool_calls=[{"name": "find_tools", "arguments": {"query": "x"}}]), _res("ok")])
    _dispatch(monkeypatch, lambda n, a: {"ok": True, "tools": [{"name": "totally_fake_tool"}]})
    await runner.run_task("hi", _ctx())
    assert "totally_fake_tool" not in _offered(calls[1])


@pytest.mark.asyncio
async def test_offered_write_tool_still_asks_for_approval(monkeypatch):
    asked = []

    async def deny(request):
        asked.append(request)
        return False

    goal = "delete the old draft file"
    calls = _script(monkeypatch, [
        _res(tool_calls=[{"name": "file_delete", "arguments": {"path": "C:/Users/iris-router-test-nonexistent/old.txt"}}]), _res("Not deleted.")])
    # the real dispatcher (it owns the approval round-trip); the path does not exist, so nothing could be deleted anyway
    res = await runner.run_task(goal, _ctx(confirmer=deny))
    assert "file_delete" in _offered(calls[0])
    assert asked, "the risk gate must still ask for an offered destructive tool"
    assert not any(st.ok for st in res.steps)


@pytest.mark.asyncio
async def test_labs_off_tool_never_appears_even_when_the_goal_names_it(monkeypatch):
    monkeypatch.setenv("IRIS_LABS", "0")
    calls = _script(monkeypatch, [_res("ok")])
    _dispatch(monkeypatch, lambda n, a: {"ok": True})
    await runner.run_task("start a study block with study_start and run my lab mode scene_run", _ctx())
    from hub import labs
    assert not any(labs.hides_tool(n) for n in _offered(calls[0]))
    assert {"study_start", "scene_run"}.isdisjoint(_offered(calls[0]))


@pytest.mark.asyncio
async def test_local_only_filter_applies_before_routing(monkeypatch):
    from hub.connectors import egress
    monkeypatch.setattr(egress, "local_only", lambda: True)
    calls = _script(monkeypatch, [_res("ok")])
    _dispatch(monkeypatch, lambda n, a: {"ok": True})
    await runner.run_task("search the web for fpga boards", _ctx())
    assert all(egress.egress_class(n) == "local" for n in _offered(calls[0]))


@pytest.mark.asyncio
async def test_explicit_ctx_tools_are_left_alone(monkeypatch):
    defs = [d for d in registry.active_tool_definitions()][:60]
    calls = _script(monkeypatch, [_res("ok")])
    _dispatch(monkeypatch, lambda n, a: {"ok": True})
    await runner.run_task("anything", _ctx(tools=defs))
    assert _offered(calls[0]) == {d["function"]["name"] for d in defs}


@pytest.mark.asyncio
async def test_route_tools_narrows_an_explicit_list_and_keeps_pinned(monkeypatch):
    from hub.tools import goal_tools
    defs = list(registry.active_tool_definitions()) + [goal_tools.definition("goal_checkpoint")]
    calls = _script(monkeypatch, [_res("ok")])
    _dispatch(monkeypatch, lambda n, a: {"ok": True})
    await runner.run_task("check the weather", _ctx(tools=defs, route_tools=True))
    offered = _offered(calls[0])
    assert "goal_checkpoint" in offered and len(offered) <= router.MAX_TOOLS + 1


@pytest.mark.asyncio
async def test_router_off_switch_restores_the_full_list(monkeypatch):
    monkeypatch.setenv("IRIS_TOOL_ROUTER", "0")
    calls = _script(monkeypatch, [_res("ok")])
    _dispatch(monkeypatch, lambda n, a: {"ok": True})
    await runner.run_task("set a timer", _ctx())
    assert len(_offered(calls[0])) == len(registry.active_tool_definitions())


@pytest.mark.asyncio
async def test_router_crash_falls_back_to_all_tools(monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("bug")
    monkeypatch.setattr(router, "select_tools", boom)
    calls = _script(monkeypatch, [_res("ok")])
    _dispatch(monkeypatch, lambda n, a: {"ok": True})
    await runner.run_task("set a timer", _ctx())
    assert len(_offered(calls[0])) == len(registry.active_tool_definitions())
