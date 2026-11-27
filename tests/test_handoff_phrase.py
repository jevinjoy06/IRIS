"""R2-01 H3: "continue on my laptop" phrase. Fakes for devices and dispatch; nothing real is contacted."""
import asyncio
import json

import pytest

from hub.agent import repair


def run(coro):
    return asyncio.run(coro)


@pytest.mark.parametrize("text,ref", [
    ("continue on my laptop", "laptop"), ("Continue this on my desktop!", "desktop"),
    ("hey iris continue on my other device please", "other device"), ("pick this up on my phone", "phone"),
    ("continue on the laptop", "laptop"),
])
def test_trigger_matches_whole_utterance(text, ref):
    assert repair.handoff_trigger(text) == ref


@pytest.mark.parametrize("text", [
    "", "continue", "continue on", "what does continue on my laptop mean in the docs",
    "please continue on my laptop with the essay and also email the professor and then close all windows"])
def test_trigger_ignores_other_text(text):
    assert repair.handoff_trigger(text) is None


DEVS = [{"device_id": "desk", "is_hub": False}, {"device_id": "lap", "is_hub": False}, {"device_id": "hub", "is_hub": True}]


def resolver(table):
    return lambda ref: ((table[ref], None) if ref in table else (None, "unknown"))


def phrase(text, *, device="desk", table=None, connected=DEVS, ctx=None, dispatch=None, **kw):
    return run(repair.run_handoff_phrase(
        text, "WS", device, dispatch=dispatch, confirmer="C", resolve=resolver(table if table is not None else {"laptop": "lap"}),
        connected=lambda: connected, context=lambda d: ctx if ctx is not None else {"process": "Code.exe", "window": "x"}, **kw))


def test_offers_current_app_through_handoff_to_with_ws_and_confirmer():
    calls = []

    async def dispatch(tool, args, ws, device, *, confirmer=None):
        calls.append((tool, args, ws, device, confirmer))
        return json.dumps({"ok": True})
    r = phrase("continue on my laptop", dispatch=dispatch)
    assert calls == [("handoff_to", {"device": "lap", "include": ["app:Code"]}, "WS", "desk", "C")]
    assert "Pick it up on the other device" in r["text"]


def test_other_device_picks_the_only_other_non_hub_device():
    async def dispatch(tool, args, ws, device, *, confirmer=None):
        assert args["device"] == "lap"
        return json.dumps({"ok": True})
    assert phrase("continue on my other device", device="desk", table={}, dispatch=dispatch)["handoff"] == "lap"


def test_two_candidates_for_other_device_is_not_guessed():
    three = DEVS + [{"device_id": "tab", "is_hub": False}]
    assert phrase("continue on my other device", table={}, connected=three) is None


def test_non_device_words_fall_back_to_a_normal_turn():
    async def dispatch(*a, **k):
        raise AssertionError("must not dispatch")
    assert phrase("continue on my homework", dispatch=dispatch) is None


def test_same_device_and_unknown_context_are_spoken_not_dispatched():
    async def dispatch(*a, **k):
        raise AssertionError("must not dispatch")
    assert "already" in phrase("continue on my laptop", device="lap", dispatch=dispatch)["text"]
    assert "can't tell" in phrase("continue on my laptop", ctx={"x": 1}, dispatch=dispatch)["text"]
    assert "can't tell" in phrase("continue on my laptop", ctx={"process": "a;b&c.exe"}, dispatch=dispatch)["text"]


def test_gate_refusal_text_is_reported():
    async def dispatch(*a, **k):
        return json.dumps({"ok": False, "error": "device 'lap' is not currently connected"})
    assert "not currently connected" in phrase("continue on my laptop", dispatch=dispatch)["text"]

    async def boom(*a, **k):
        raise OSError("x")
    assert "handoff didn't go through" in phrase("continue on my laptop", dispatch=boom)["text"]


def test_run_phrase_order_scene_then_handoff_then_skill():
    async def dispatch(tool, args, ws, device, *, confirmer=None):
        return json.dumps({"ok": True, "summary": tool})
    out = run(repair.run_phrase("lab mode", None, "d", lookup=lambda t: {"name": "lab mode"}, dispatch=dispatch))
    assert out["scene"] == "lab mode"
    out = run(repair.run_phrase("hello", None, "d", lookup=lambda t: None, dispatch=dispatch,
                                handoff={"resolve": resolver({}), "connected": lambda: [], "context": lambda d: None},
                                skill_manifests={}))
    assert out is None
