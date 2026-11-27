"""NF-08 V1/V2: scene store, runner (normal gate, fail-closed unattended), tools, risk/egress registration, API.
Temp DB; the dispatcher and the confirmer are fakes; no device, no model."""
import asyncio
import json

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from hub import api_auth
from hub.agent import risk
from hub.connectors import egress
from hub.scenes import runner, store
from hub.tools import registry, scene_tools

LAB = [{"tool": "set_setting", "args": {"setting": "do_not_disturb", "value": "on"}},
       {"tool": "volume", "args": {"action": "set", "level": 30}}]


@pytest.fixture(autouse=True)
def _db(temp_db):
    yield


def run(coro):
    return asyncio.run(coro)


class FakeDispatch:
    """Stands in for registry.async_dispatch: records calls, optionally fails a tool or asks the confirmer."""

    def __init__(self, fail=(), ask=()):
        self.calls, self.fail, self.ask = [], set(fail), set(ask)

    async def __call__(self, tool, args, ws, device, *, confirmer=None):
        self.calls.append((tool, args))
        if tool in self.ask:
            ok = await confirmer({"tool": tool, "args": args})
            if not ok:
                return json.dumps({"ok": False, "error": "declined by user", "risk": "destructive"})
        if tool in self.fail:
            return json.dumps({"ok": False, "error": "device offline"})
        return json.dumps({"ok": True, "secret_output": "SHOULD NOT LEAK"})


def active(name="lab mode", steps=LAB):
    store.save_draft(name, steps)
    return store.approve(name)


# ------------------------------------------------------------------ store
def test_draft_is_not_active_and_cannot_run():
    s = store.save_draft("Lab Mode", LAB)
    assert s["status"] == "draft" and s["name"] == "lab mode" and s["needs_review"]
    r = run(runner.run_scene("lab mode", ws=object(), dispatch=FakeDispatch()))
    assert not r["ok"] and "draft" in r["error"]


def test_unknown_tool_rejected_at_save_time():
    with pytest.raises(store.SceneError, match="unknown tool"):
        store.save_draft("x", [{"tool": "launch_missiles", "args": {}}])
    assert store.list_scenes() == []


@pytest.mark.parametrize("steps,why", [
    ([], "at least one"),
    ("nope", "at least one"),
    ([{"tool": "ask_user", "args": {"question": "q"}}], "cannot be used"),
    ([{"tool": "scene_run", "args": {"name": "x"}}], "cannot be used"),
    ([{"tool": "volume", "args": {"action": "up", "risk": "none"}}], "risk"),
    ([{"tool": "volume", "args": {"bogus": 1}}], "unknown argument"),
    ([{"tool": "volume", "args": []}], "object"),
    ([{"tool": "volume", "args": {}, "extra": 1}], "tool, args"),
    ([{"tool": "volume", "args": {"action": "up"}}] * 13, "at most"),
])
def test_bad_steps_rejected(steps, why):
    with pytest.raises(store.SceneError, match=why):
        store.save_draft("x", steps)


def test_editing_an_active_scene_sends_it_back_to_draft():
    active()
    s = store.save_draft("lab mode", LAB[:1])
    assert s["status"] == "draft" and len(s["steps"]) == 1


def test_phrase_match_is_exact_active_only_and_unique():
    store.save_draft("good night", [{"tool": "volume", "args": {"action": "mute"}}], phrase="Good night!")
    assert store.match_phrase("good night") is None                       # still a draft
    store.approve("good night")
    assert store.match_phrase("  GOOD   night. ")["name"] == "good night"
    assert store.match_phrase("good night everyone") is None
    assert store.match_phrase("") is None
    with pytest.raises(store.SceneError, match="already triggers"):
        store.save_draft("bedtime", LAB, phrase="good night")


# ------------------------------------------------------------------ runner / gate
def test_all_steps_run_in_order_and_output_never_leaks():
    active()
    d = FakeDispatch()
    r = run(runner.run_scene("lab mode", ws=object(), dispatch=d))
    assert r["ok"] and r["completed"] == 2 and [c[0] for c in d.calls] == ["set_setting", "volume"]
    assert "SHOULD NOT LEAK" not in json.dumps(r)


def test_stops_on_first_failure():
    active()
    d = FakeDispatch(fail={"set_setting"})
    r = run(runner.run_scene("lab mode", ws=object(), dispatch=d))
    assert not r["ok"] and len(d.calls) == 1 and "step 1 of 2" in r["summary"]


def test_risky_step_still_confirms_and_decline_stops_the_scene():
    active(steps=[{"tool": "lock_screen", "args": {}}, {"tool": "volume", "args": {"action": "mute"}}])
    asked = []

    async def deny(card):
        asked.append(card["tool"])
        return False
    d = FakeDispatch(ask={"lock_screen"})
    r = run(runner.run_scene("lab mode", confirmer=deny, dispatch=d))
    assert asked == ["lock_screen"] and not r["ok"] and [c[0] for c in d.calls] == ["lock_screen"]
    assert "declined" in r["steps"][0]["note"]


def test_steps_go_through_the_real_gate_not_around_it():
    """With the real dispatcher and neither ws nor confirmer a risky step is refused by the gate."""
    active(steps=[{"tool": "lock_screen", "args": {}}])
    r = run(runner.run_scene("lab mode", ws=object(), confirmer=_never_confirmer))
    assert not r["ok"]


async def _never_confirmer(*a, **k):
    return False


def test_unattended_fails_closed_to_read_only_allowlist():
    active(steps=[{"tool": "file_list", "args": {"path": "."}},
                  {"tool": "volume", "args": {"action": "mute"}},
                  {"tool": "file_list", "args": {"path": "."}}])
    d = FakeDispatch()
    r = run(runner.run_scene("lab mode", dispatch=d))          # no ws, no confirmer
    assert not r["ok"] and [c[0] for c in d.calls] == ["file_list"]      # volume refused, third never reached
    assert "nobody is here" in r["steps"][1]["note"]


def test_unattended_flag_forces_fail_closed_even_with_a_ws():
    active(steps=[{"tool": "volume", "args": {"action": "mute"}}])
    d = FakeDispatch()
    r = run(runner.run_scene("lab mode", ws=object(), unattended=True, dispatch=d))
    assert not r["ok"] and d.calls == []


def test_plain_tool_run_is_unattended():
    active(steps=[{"tool": "volume", "args": {"action": "mute"}}])
    r = run(scene_tools.run("scene_run", {"name": "lab mode"}))
    assert not r["ok"] and "nobody is here" in r["steps"][0]["note"]


def test_dispatch_exception_stops_the_scene_not_the_hub():
    active()

    async def boom(*a, **k):
        raise RuntimeError("kaboom with a secret")
    r = run(runner.run_scene("lab mode", ws=object(), dispatch=boom))
    assert not r["ok"] and "secret" not in json.dumps(r)


def test_unknown_scene():
    assert not run(runner.run_scene("nothing", ws=object(), dispatch=FakeDispatch()))["ok"]


# ------------------------------------------------------------------ first-run preview via the risk gate
def test_first_run_asks_with_full_step_list_then_not_until_edited():
    active()
    level, why = risk.assess("scene_run", {"name": "lab mode"})
    assert level == "destructive" and "first run" in why
    card = registry._summarize("scene_run", {"name": "lab mode"})
    assert "set_setting" in card and "do_not_disturb" in card and "volume" in card and "2 steps" in card
    run(runner.run_scene("lab mode", ws=object(), dispatch=FakeDispatch()))
    assert risk.assess("scene_run", {"name": "lab mode"}) == ("none", "")
    store.save_draft("lab mode", LAB[:1])
    store.approve("lab mode")
    assert risk.assess("scene_run", {"name": "lab mode"})[0] == "destructive"      # changed: review again


def test_scene_risk_fails_closed_on_store_error(monkeypatch):
    monkeypatch.setattr(store, "get", lambda n: (_ for _ in ()).throw(RuntimeError("db")))
    assert risk.assess("scene_run", {"name": "x"})[0] == "destructive"


def test_gate_under_taint_and_autonomy():
    active()
    run(runner.run_scene("lab mode", ws=object(), dispatch=FakeDispatch()))      # reviewed once
    for kw in ({"tainted": True}, {"autonomous": True}):
        base = dict(autonomous=False, tainted=False, allow_autonomous_exec=False)
        base.update(kw)
        assert risk.extra_gate("scene_run", {"name": "lab mode"}, **base) is not None
        assert risk.extra_gate("scene_draft_from_text", {}, **base) is not None
    assert risk.extra_gate("scene_list", {}, autonomous=True, tainted=True, allow_autonomous_exec=False) is None


# ------------------------------------------------------------------ registration
def test_tools_registered_with_egress_and_risk_classes():
    names = {t["function"]["name"] for t in registry.TOOL_DEFINITIONS}
    assert {"scene_draft_from_text", "scene_list", "scene_run"} <= names
    for n in ("scene_draft_from_text", "scene_list", "scene_run"):
        assert egress.BUILTIN_EGRESS[n] == "local" and risk.policy_class(n) is not None


def test_local_only_mode_still_blocks_a_cloud_step(monkeypatch):
    monkeypatch.setenv("IRIS_LOCAL_ONLY", "1")
    assert egress.blocked_tool_message("scene_run") is None
    assert egress.blocked_tool_message("web_fetch")      # the step itself is refused by async_dispatch


def test_draft_tool_only_drafts_and_never_activates():
    r = run(scene_tools.run("scene_draft_from_text", {"name": "lab mode", "steps": LAB}))
    assert r["ok"] and r["status"] == "draft" and store.get("lab mode")["status"] == "draft"
    bad = run(scene_tools.run("scene_draft_from_text", {"name": "x", "steps": [{"tool": "nope", "args": {}}]}))
    assert not bad["ok"] and "unknown tool" in bad["error"]
    assert run(scene_tools.run("scene_list", {}))["scenes"][0]["status"] == "draft"


def test_end_to_end_through_the_real_dispatcher_first_run_card_then_risky_step_card():
    """registry.async_dispatch('scene_run') hands the live confirmer to every step: the first run asks once for the
    whole scene, and a risky step inside it asks again on its own."""
    active(steps=[{"tool": "calculate", "args": {"expression": "2+2"}},
            {"tool": "file_delete", "args": {"path": "scenes_test_missing_file.txt"}}])
    cards = []

    async def approve(card):
        cards.append(card.get("tool"))
        return True

    async def go():
        return json.loads(await registry.async_dispatch("scene_run", {"name": "lab mode"}, None, None,
                                                        confirmer=approve))
    r = run(go())
    assert cards[0] == "scene_run" and "file_delete" in cards          # scene preview card, then the risky step's own card
    assert r["total"] == 2 and r["steps"][0]["ok"] is True


def test_end_to_end_declined_scene_card_runs_nothing():
    active(steps=[{"tool": "calculate", "args": {"expression": "2+2"}}])

    async def deny(card):
        return False

    r = json.loads(run(registry.async_dispatch("scene_run", {"name": "lab mode"}, None, None, confirmer=deny)))
    assert r["ok"] is False and "steps" not in r
    assert store.get("lab mode")["last_run"] is None


def test_end_to_end_no_ws_no_confirmer_refuses_the_first_run():
    active(steps=[{"tool": "calculate", "args": {"expression": "2+2"}}])
    r = json.loads(run(registry.async_dispatch("scene_run", {"name": "lab mode"}, None, None)))
    assert r["ok"] is False and store.get("lab mode")["last_run"] is None


# ------------------------------------------------------------------ API (owner only)
def _app(admin=True):
    from hub.api_scenes import router
    app = FastAPI()
    app.include_router(router)
    scopes = frozenset({"client", "admin"} if admin else {"client"})

    @app.middleware("http")
    async def _principal(request, call_next):
        request.state.principal = api_auth.Principal("u", "owner", scopes, "legacy")
        return await call_next(request)
    return TestClient(app)


def test_api_is_admin_only():
    c = _app(admin=False)
    assert c.get("/api/scenes").status_code == 403
    assert c.post("/api/scenes/x/approve").status_code == 403
    assert c.delete("/api/scenes/x").status_code == 403


def test_api_draft_approve_delete():
    c = _app()
    r = c.post("/api/scenes", json={"name": "lab mode", "steps": LAB})
    assert r.status_code == 200 and r.json()["status"] == "draft"
    assert c.post("/api/scenes", json={"name": "bad", "steps": [{"tool": "nope", "args": {}}]}).status_code == 400
    assert c.post("/api/scenes/lab mode/approve").json()["status"] == "active"
    assert c.post("/api/scenes/ghost/approve").status_code == 404
    assert [s["name"] for s in c.get("/api/scenes").json()["scenes"]] == ["lab mode"]
    assert c.delete("/api/scenes/lab mode").json()["ok"] and c.delete("/api/scenes/lab mode").status_code == 404
