"""C03: HubRuntime container, registry extension points, lane stub, WS routing, utterance event."""
import asyncio
import json
from unittest.mock import AsyncMock

import pytest

from hub import brain, clock, events, models
from hub.agent import runner, triage
from hub.autonomy import lane, runtime, ws as autonomy_ws
from hub.tools import registry


@pytest.fixture(autouse=True)
def _clean_registry():
    yield
    registry.unregister_extension(["ext_read", "ext_send"])
    registry.set_overrides(None)


# ---- container ---------------------------------------------------------------------------------

def test_two_runtimes_do_not_share_state():
    a, b = runtime.build_runtime(), runtime.build_runtime()
    assert a.proactive is not b.proactive
    assert a.proactive.engine is not b.proactive.engine
    assert a.lane is not b.lane
    assert a.components is not b.components and a.components is not runtime.COMPONENTS
    assert a.proactive.engine.decisions is not b.proactive.engine.decisions


def test_components_copied_at_build_time(monkeypatch):
    monkeypatch.setattr(runtime, "COMPONENTS", [])
    runtime.COMPONENTS.append({"name": "early"})
    early = runtime.build_runtime()
    runtime.COMPONENTS.append({"name": "late"})
    assert [c["name"] for c in early.components] == ["early"]


@pytest.mark.asyncio
async def test_start_stop_calls_components_in_order(temp_db, monkeypatch):
    calls: list[str] = []
    monkeypatch.setattr(runtime, "COMPONENTS", [
        {"name": "a", "init_tables": lambda conn: calls.append("init_a"),
         "start": lambda rt: calls.append("start_a"), "stop": lambda rt: calls.append("stop_a")},
        {"name": "b", "start": AsyncMock(side_effect=RuntimeError("boom")),
         "stop": lambda rt: calls.append("stop_b")},
    ])

    class FakeClock:
        def now(self): ...
        def local_now(self): ...
        def time(self): return 0.0
        def monotonic(self): return 0.0
        async def sleep(self, s): await asyncio.sleep(0)

    fc = FakeClock()
    rt = runtime.build_runtime(clock=fc)
    prev = clock.get()
    await rt.start(proactive=False)
    assert clock.get() is fc
    await rt.stop()
    assert clock.get() is prev
    assert calls == ["init_a", "start_a", "stop_b", "stop_a"]  # a failing start does not block; stop is reversed


@pytest.mark.asyncio
async def test_install_swaps_module_singletons():
    from hub.proactive import engine
    rt = runtime.build_runtime()
    before, before_lane = engine.runtime, lane.default()
    rt.install()
    assert engine.runtime is rt.proactive and lane.default() is rt.lane
    rt.uninstall()
    assert engine.runtime is before and lane.default() is before_lane


# ---- registry extension points -----------------------------------------------------------------

DEFS = [
    {"type": "function", "function": {"name": "ext_read", "description": "read",
                                      "parameters": {"type": "object", "properties": {"k": {"type": "string"}},
                                                     "required": ["k"]}}},
    {"type": "function", "function": {"name": "ext_send", "description": "send",
                                      "parameters": {"type": "object", "properties": {"k": {"type": "string"}}}}},
]


@pytest.mark.asyncio
async def test_extension_tool_dispatches_and_is_offered():
    seen = []

    async def dispatch(name, args):
        seen.append((name, args))
        return {"ok": True, "echo": args["k"]}

    registry.register_extension(DEFS, dispatch)
    assert {"ext_read", "ext_send"} <= {d["function"]["name"] for d in registry.active_tool_definitions()}
    out = json.loads(await registry.async_dispatch("ext_read", {"k": "v"}, None))
    assert (out["ok"], out["echo"]) == (True, "v") and seen == [("ext_read", {"k": "v"})]
    assert out["untrusted_source"] == "private"        # nobody classified it (result_taint.py): fails closed
    bad = json.loads(await registry.async_dispatch("ext_read", {}, None))  # schema validation applies
    assert bad["ok"] is False and "k" in bad["error"]


@pytest.mark.asyncio
async def test_extension_tool_passes_risk_gate():
    ran = []
    registry.register_extension(
        DEFS, lambda name, args: ran.append(name) or {"ok": True},
        assess=lambda a: ("outbound", "sends something") if name_is_send(a) else None)

    def name_is_send(a):  # ext_send has no args in this test; classify every call of the registered tool
        return True

    # no human and no confirmer: fails closed, never executed
    denied = json.loads(await registry.async_dispatch("ext_send", {}, None))
    assert denied["ok"] is False and ran == []

    async def yes(card):
        return True

    ok = json.loads(await registry.async_dispatch("ext_send", {}, None, confirmer=yes))
    assert ok["ok"] is True and ran == ["ext_send"]


@pytest.mark.asyncio
async def test_set_overrides_replaces_execution_and_clears():
    registry.set_overrides({"web_fetch": lambda args: {"ok": True, "text": "canned " + args["url"]}})
    out = json.loads(await registry.async_dispatch("web_fetch", {"url": "http://example.test/x"}, None))
    assert (out["ok"], out["text"]) == (True, "canned http://example.test/x")
    assert out["untrusted_source"] == "web"            # the hub marks a fetch whatever ran in its place
    registry.set_overrides({})
    assert "web_fetch" not in registry._OVERRIDES


# ---- WS routing --------------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_ws_dispatch_routes_and_isolates_failures(monkeypatch):
    got = []

    async def good(ws, data, state):
        got.append(data["type"])

    async def bad(ws, data, state):
        raise RuntimeError("handler bug")

    monkeypatch.setitem(autonomy_ws.HANDLERS, "x_good", good)
    monkeypatch.setitem(autonomy_ws.HANDLERS, "x_bad", bad)
    assert await autonomy_ws.dispatch(None, {"type": "x_good"}, {}) is True
    assert await autonomy_ws.dispatch(None, {"type": "x_bad"}, {}) is True  # swallowed + logged
    assert await autonomy_ws.dispatch(None, {"type": "nope"}, {}) is False
    assert got == ["x_good"]


def test_server_routes_unknown_ws_type_to_handlers(client, temp_db, monkeypatch):
    got = []

    async def handler(ws, data, state):
        got.append(data["payload"])
        await ws.send_json({"type": "x_ack", "payload": data["payload"]})

    monkeypatch.setitem(autonomy_ws.HANDLERS, "x_custom", handler)
    with client.websocket_connect("/ws") as sock:
        sock.send_json({"type": "x_custom", "payload": 7})
        assert sock.receive_json() == {"type": "x_ack", "payload": 7}
    assert got == [7]


def test_autonomy_status_route_is_authenticated_and_lists_components(client):
    r = client.get("/api/autonomy/status")
    assert r.status_code == 200 and r.json() == {"components": [c["name"] for c in runtime.COMPONENTS]}


# ---- lane stub ---------------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_lane_counts_foreground_and_serialises_background():
    ln = lane.Lane()
    assert not ln.should_yield()
    async with ln.foreground():
        async with ln.foreground():
            assert ln.active_turns == 2 and ln.should_yield()
    assert ln.active_turns == 0

    order = []

    async def job(n):
        async with ln.background():
            order.append(f"in{n}")
            await asyncio.sleep(0.01)
            order.append(f"out{n}")

    await asyncio.gather(job(1), job(2))
    assert order in (["in1", "out1", "in2", "out2"], ["in2", "out2", "in1", "out1"])


# ---- utterance event ---------------------------------------------------------------------------

def _utterances(sub):
    out = []
    while not sub.queue.empty():
        _t, p = sub.queue.get_nowait()
        if p["event"]["kind"] == "utterance":
            out.append(p["event"])
    return out


@pytest.mark.asyncio
async def test_runner_emit_answer_emits_one_utterance_without_text_on_bus():
    sub = events.subscribe(["activity"])  # stands in for any other session's WS subscriber
    heard = []
    events.on_utterance(lambda *a: heard.append(a))
    try:
        ctx = runner.TaskContext(sink=AsyncMock(), origin_device_id="laptop", voice=True)
        await runner._emit_answer(ctx, "All done here.")
        await runner._emit_answer(ctx, "")  # nothing to say, nothing emitted
        evs = _utterances(sub)
    finally:
        events.unsubscribe(sub)
        events._utterance_listeners.clear()
    assert len(evs) == 1
    assert evs[0]["data"] == {"channel": "voice", "device": "laptop", "chars": 14}
    assert "All done here" not in json.dumps(evs[0])  # bus subscribers never get the answer text
    assert heard == [("All done here.", "voice", "laptop")]


async def _fake_stream(role, messages, **kw):
    yield {"type": "content", "text": "Hey there."}


@pytest.mark.asyncio
async def test_brain_reply_path_emits_utterance_once(monkeypatch, temp_db):
    monkeypatch.setattr(brain, "_extract_facts", AsyncMock())
    monkeypatch.setattr(brain, "_label_session", AsyncMock())
    monkeypatch.setattr(brain.tts, "available", lambda: False)
    monkeypatch.setattr(triage, "classify", AsyncMock(return_value=triage.Triage("reply")))
    monkeypatch.setattr(models, "stream_chat", _fake_stream)
    monkeypatch.setattr(runner, "run_task", AsyncMock())
    sub = events.subscribe(["activity"])
    heard = []
    events.on_utterance(lambda *a: heard.append(a))
    try:
        await brain.process_turn("how are you", AsyncMock(), None, 2, origin_device_id="desk")
        evs = _utterances(sub)
    finally:
        events.unsubscribe(sub)
        events._utterance_listeners.clear()
    assert len(evs) == 1 and "Hey there" not in json.dumps(evs[0])
    assert evs[0]["data"] == {"channel": "text", "device": "desk", "chars": 10}
    assert heard == [("Hey there.", "text", "desk")]


@pytest.mark.asyncio
async def test_process_turn_runs_inside_foreground_lane(monkeypatch, temp_db):
    seen = []
    monkeypatch.setattr(brain, "_extract_facts", AsyncMock())
    monkeypatch.setattr(brain, "_label_session", AsyncMock())
    monkeypatch.setattr(brain.tts, "available", lambda: False)
    monkeypatch.setattr(triage, "classify", AsyncMock(return_value=triage.Triage("reply")))

    async def stream(role, messages, **kw):
        seen.append(lane.should_yield())
        yield {"type": "content", "text": "ok"}

    monkeypatch.setattr(models, "stream_chat", stream)
    await brain.process_turn("hello friend", AsyncMock(), None, 2)
    assert seen == [True] and not lane.should_yield()
