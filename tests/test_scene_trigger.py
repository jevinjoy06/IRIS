"""Scene phrase trigger on the repair/fast path. Fake lookup and dispatch; temp DB; no model."""
import asyncio
import json

import pytest

from hub.agent import repair
from hub.scenes import store


@pytest.fixture(autouse=True)
def _db(temp_db):
    yield


def run(c):
    return asyncio.run(c)


def test_exact_phrase_matches_and_lookup_errors_do_not():
    assert repair.scene_trigger("lab mode", lookup=lambda t: {"name": "lab mode"}) == "lab mode"
    assert repair.scene_trigger("nothing", lookup=lambda t: None) is None
    assert repair.scene_trigger("", lookup=lambda t: {"name": "x"}) is None

    def boom(t):
        raise RuntimeError("db")
    assert repair.scene_trigger("lab mode", lookup=boom) is None


def test_runs_through_scene_run_dispatch_with_ws_and_confirmer():
    calls = []

    async def dispatch(tool, args, ws, device, *, confirmer=None):
        calls.append((tool, args, ws, device, confirmer))
        return json.dumps({"ok": True, "summary": "Ran Lab mode: all 2 steps done."})
    c = object()
    r = run(repair.run_scene_phrase("lab mode", "WS", "dev1", lookup=lambda t: {"name": "lab mode"},
                                    dispatch=dispatch, confirmer=c))
    assert calls == [("scene_run", {"name": "lab mode"}, "WS", "dev1", c)]
    assert r == {"scene": "lab mode", "text": "Ran Lab mode: all 2 steps done."}


def test_non_scene_text_never_dispatches():
    async def dispatch(*a, **k):
        raise AssertionError("must not run")
    assert run(repair.run_scene_phrase("what time is it", None, lookup=lambda t: None, dispatch=dispatch)) is None


def test_dispatch_failure_is_reported_not_raised():
    async def dispatch(*a, **k):
        raise OSError("x")
    r = run(repair.run_scene_phrase("lab mode", None, lookup=lambda t: {"name": "lab mode"}, dispatch=dispatch))
    assert "didn't run" in r["text"]


def test_gate_declined_card_is_reported():
    async def dispatch(*a, **k):
        return json.dumps({"ok": False, "error": "You declined."})
    r = run(repair.run_scene_phrase("lab mode", None, lookup=lambda t: {"name": "lab mode"}, dispatch=dispatch))
    assert r["text"] == "You declined."


def _active_scene():
    store.save_draft("lab mode", [{"tool": "calculate", "args": {"expression": "2+2"}}], "lab mode")
    store.approve("lab mode")


def test_real_store_draft_scene_never_triggers():
    store.save_draft("lab mode", [{"tool": "calculate", "args": {"expression": "2+2"}}], "lab mode")
    assert repair.scene_trigger("lab mode") is None          # drafts never match
    assert run(repair.run_scene_phrase("lab mode", None)) is None


def test_real_store_and_real_gate_refuse_first_run_without_a_confirmer():
    _active_scene()
    assert repair.scene_trigger("Lab mode!") == "lab mode"
    r = run(repair.run_scene_phrase("lab mode", None))        # real registry.async_dispatch: no ws, no confirmer
    assert r["scene"] == "lab mode"
    assert store.get("lab mode")["last_run"] is None          # the first-run gate stopped it; nothing ran


def test_ws_scene_phrase_runs_scene_not_the_brain(client, monkeypatch):
    from hub import brain
    from hub.tools import registry
    seen = []

    async def fake_dispatch(tool, args, ws, device, *, confirmer=None):
        seen.append((tool, args))
        return json.dumps({"ok": True, "summary": "Ran Lab mode: all 1 steps done."})

    async def boom(*a, **k):
        raise AssertionError("brain must not run for a scene phrase")
    monkeypatch.setattr(brain, "process_turn", boom)
    monkeypatch.setattr(registry, "async_dispatch", fake_dispatch)
    _active_scene()
    with client.websocket_connect("/ws") as ws:
        ws.send_json({"type": "hello", "resume": "new", "isolated": True, "label": "scene-test"})
        ws.receive_json()
        ws.send_json({"type": "message", "text": "lab mode", "origin": "voice"})
        frames = []
        while True:
            fr = ws.receive_json()
            frames.append(fr)
            if fr.get("type") == "done":
                break
    assert seen == [("scene_run", {"name": "lab mode"})]
    assert "Ran Lab mode" in "".join(f.get("text", "") for f in frames if f["type"] == "token")


def test_real_gate_approved_first_run_executes():
    _active_scene()
    asked = []

    async def approve(card):
        asked.append(card.get("tool"))
        return True
    r = run(repair.run_scene_phrase("lab mode", None, confirmer=approve))
    assert asked[0] == "scene_run" and "done" in r["text"].lower()
