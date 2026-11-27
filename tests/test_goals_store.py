"""C16: goal store, state machine, leases, budgets, kill-switch parking, REST (admin writes). Temp DB only."""
import random
from datetime import timedelta

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from hub import api_auth, events
from hub.autonomy import api_goals, audit, goals, killswitch
from tests.sim.clock import SimClock


@pytest.fixture(autouse=True)
def _db(temp_db, monkeypatch):
    monkeypatch.delenv("IRIS_AUTONOMY", raising=False)
    yield


@pytest.fixture
def clk():
    from hub import clock
    c = SimClock("2026-11-20T10:00", "UTC")
    prev = clock.set_for_tests(c)
    yield c
    clock.set_for_tests(prev)


def mk(**kw):
    return goals.create(kw.pop("title", "Find a flight"), kw.pop("spec", "to Boston"), **kw)


# ------------------------------------------------------------------------------------------- creation rules
def test_user_goal_starts_active_with_defaults(clk):
    g = mk()
    assert g["status"] == "active" and g["origin"] == "user" and g["taint"] == "none"
    assert g["budget"]["max_episodes"] == 30 and g["spent"] == {"episodes": 0, "steps": 0, "gpu_s": 0, "approvals": 0, "tokens": 0, "actions": 0}
    assert g["next_run_at"] == "2026-11-20T10:00:00+00:00"
    assert [x["id"] for x in goals.due()] == [g["id"]]


@pytest.mark.parametrize("kw", [{"origin": "proposal"}, {"origin": "trigger"}, {"initiator": "iris"},
                                {"taint": "low"}, {"taint": "strict"}])
def test_I3_anything_not_plainly_user_made_starts_as_a_proposal(kw, clk):
    g = mk(**kw)
    assert g["status"] == "proposed" and g["next_run_at"] is None
    assert goals.due() == []
    with pytest.raises(goals.IllegalTransition):
        goals.transition(g["id"], "done")
    assert goals.accept(g["id"])["status"] == "active"


def test_I9_taint_is_sticky(clk):
    g = mk(taint="low", origin="proposal")
    assert goals.raise_taint(g["id"], "none")["taint"] == "low"        # cannot be lowered
    assert goals.raise_taint(g["id"], "strict")["taint"] == "strict"
    goals.accept(g["id"])
    assert goals.update(g["id"], title="renamed")["taint"] == "strict"
    assert goals.get(g["id"])["taint"] == "strict"


def test_validation_errors():
    for kw in ({"title": ""}, {"title": "x" * 201}, {"origin": "robot"}, {"initiator": "x"}, {"taint": "x"},
               {"budget": {"nope": 1}}, {"budget": {"max_episodes": 0}}, {"budget": {"max_episodes": True}},
               {"budget": {"deadline": "tomorrow-ish"}}, {"check_back": "x"}):
        with pytest.raises(goals.GoalError):
            mk(**kw)
    with pytest.raises(goals.NotFound):
        goals.get("nope")


# ------------------------------------------------------------------------------------------- state machine
def test_legal_path_and_terminal_states(clk):
    g = mk()
    gid = g["id"]
    goals.transition(gid, "waiting", wait_kind="time")
    assert goals.get(gid)["wait_kind"] == "time"
    goals.transition(gid, "active")
    assert goals.get(gid)["wait_kind"] == ""
    goals.transition(gid, "done")
    done = goals.get(gid)
    assert done["status"] == "done" and done["finished_at"] and done["next_run_at"] is None
    for to in goals.STATUSES:
        with pytest.raises(goals.IllegalTransition):
            goals.transition(gid, to, wait_kind="time" if to == "waiting" else "")
    with pytest.raises(goals.IllegalTransition):
        goals.update(gid, title="x")


@pytest.mark.parametrize("src,to", [("paused", "waiting"), ("paused", "done"), ("proposed", "paused"),
                                    ("blocked", "done"), ("active", "proposed"), ("active", "active")])
def test_illegal_transitions_raise(src, to, clk):
    g = mk(origin="proposal") if src == "proposed" else mk()
    gid = g["id"]
    if src == "paused":
        goals.transition(gid, "paused")
    elif src == "blocked":
        goals.transition(gid, "blocked")
    with pytest.raises(goals.IllegalTransition):
        goals.transition(gid, to, wait_kind="time" if to == "waiting" else "")


def test_wait_kind_rules(clk):
    g = mk()
    with pytest.raises(goals.GoalError):
        goals.transition(g["id"], "waiting")
    with pytest.raises(goals.GoalError):
        goals.transition(g["id"], "waiting", wait_kind="soon")
    with pytest.raises(goals.GoalError):
        goals.transition(g["id"], "paused", wait_kind="time")
    with pytest.raises(goals.GoalError):
        goals.transition(g["id"], "exploded")


def test_transitions_publish_events_and_audit(clk):
    sub = events.subscribe(["goals"])
    try:
        g = mk()
        goals.add_note(g["id"], "progress", "Looked at three airlines")
        goals.transition(g["id"], "paused", actor="user", reason="later")
        msgs = []
        while not sub.queue.empty():
            msgs.append(sub.queue.get_nowait()[1]["goal"])
    finally:
        events.unsubscribe(sub)
    assert [m["status"] for m in msgs] == ["active", "paused"]
    assert msgs[-1]["progress"] == "Looked at three airlines" and msgs[-1]["title"] == "Find a flight"
    acts = [(r["action"], r["actor"]) for r in reversed(audit.recent(5))]
    assert acts == [("goal_create", "user"), ("goal_transition", "user")]
    assert audit.verify().ok


def test_random_transition_sequences_never_reach_an_illegal_state(clk):
    rng = random.Random(7)
    gs = [mk(title=f"g{i}", **({"origin": "proposal"} if i % 4 == 0 else {}))["id"] for i in range(60)]
    status = {gid: goals.get(gid)["status"] for gid in gs}
    ok = bad = 0
    for _ in range(1500):
        gid, to = rng.choice(gs), rng.choice(sorted(goals.STATUSES))
        wk = rng.choice(sorted(goals.WAIT_KINDS)) if to == "waiting" else ""
        before = status[gid]
        try:
            after = goals.transition(gid, to, wait_kind=wk)["status"]
        except goals.IllegalTransition:
            bad += 1
            assert to not in goals.TRANSITIONS[before]
            assert goals.get(gid)["status"] == before        # a refused move changes nothing
            continue
        ok += 1
        assert to in goals.TRANSITIONS[before] and after == to
        status[gid] = after
    assert ok > 50 and bad > 50
    for gid in gs:
        g = goals.get(gid)
        assert g["status"] in goals.STATUSES
        if g["status"] in goals.TERMINAL:
            assert g["finished_at"] and g["lease_owner"] is None


# ------------------------------------------------------------------------------------------------ budgets
def test_spend_and_budget_status(clk):
    g = mk(budget={"max_episodes": 2, "max_steps_total": 10, "max_gpu_s": 50, "max_episodes_per_day": 5})
    gid = g["id"]
    goals.spend(gid, episodes=1, steps=4, gpu_s=20.5)
    g = goals.spend(gid, steps=3, gpu_s=1, approvals=1)
    assert g["spent"] == {"episodes": 1, "steps": 7, "gpu_s": 21.5, "approvals": 1, "tokens": 0, "actions": 0}
    st = goals.budget_status(g, clk.now())
    assert st["exhausted"] == [] and st["remaining"]["steps"] == 3
    g = goals.spend(gid, episodes=1, steps=3)
    assert set(goals.budget_status(g, clk.now())["exhausted"]) == {"max_episodes", "max_steps_total"}
    for bad in ({"steps": -1}, {"gpu_s": True}):
        with pytest.raises(goals.GoalError):
            goals.spend(gid, **bad)
    assert goals.get(gid)["spent"]["steps"] == 10                      # a refused spend changes nothing


def test_wall_clock_and_deadline_budgets(clk):
    g = mk(budget={"max_wall_h": 2, "deadline": "2026-11-20T11:00:00+00:00"})
    assert goals.budget_status(g, clk.now())["exhausted"] == []
    import asyncio
    asyncio.run(clk.run_until("11:30"))
    assert goals.budget_status(g, clk.now())["exhausted"] == ["deadline"]
    asyncio.run(clk.run_until("12:30"))
    assert "max_wall_h" in goals.budget_status(g, clk.now())["exhausted"]


def test_episodes_per_day_from_runs(clk):
    g = mk(budget={"max_episodes_per_day": 2})
    for _ in range(2):
        rid = goals.start_run(g["id"], "t1")
        goals.finish_run(rid, "done", "complete", steps=3, gpu_s=1.5)
    assert goals.episodes_today(g["id"], clk.now()) == 2
    assert goals.budget_status(g, clk.now(), episodes_today=2)["exhausted"] == ["max_episodes_per_day"]
    runs = goals.list_runs(g["id"])
    assert len(runs) == 2 and runs[0]["outcome"] == "done" and runs[0]["steps"] == 3


def test_update_budget_merges_and_validates(clk):
    g = mk()
    assert goals.update(g["id"], budget={"max_episodes": 5})["budget"]["max_episodes"] == 5
    assert goals.get(g["id"])["budget"]["max_steps_total"] == 300
    with pytest.raises(goals.GoalError):
        goals.update(g["id"], budget={"max_gpu_s": 0})


# -------------------------------------------------------------------------------------------------- leases
def test_lease_claim_renew_expiry_and_takeover(clk):
    import asyncio
    g = mk()
    gid = g["id"]
    assert goals.claim_lease(gid, "exec-a", 60)
    assert goals.due() == []                                       # leased goals are not due
    assert not goals.claim_lease(gid, "exec-b", 60)                # someone else holds it
    assert goals.claim_lease(gid, "exec-a", 60)                    # re-claim by the owner
    asyncio.run(clk.advance(30))
    assert goals.renew_lease(gid, "exec-a", 60) and goals.expired_leases() == []
    asyncio.run(clk.advance(90))                                   # 90 s past the renewal: expired
    assert [x["id"] for x in goals.expired_leases()] == [gid]
    assert [x["id"] for x in goals.due()] == [gid]                 # expired lease no longer blocks
    assert not goals.renew_lease(gid, "exec-b")
    assert goals.claim_lease(gid, "exec-b", 60)                    # takeover
    assert not goals.renew_lease(gid, "exec-a")                    # the old holder learns it lost it
    goals.release_lease(gid, "exec-a")                             # not the holder: no effect
    assert goals.get(gid)["lease_owner"] == "exec-b"
    goals.release_lease(gid, "exec-b")
    assert goals.get(gid)["lease_owner"] is None


def test_only_active_goals_can_be_leased_and_pausing_drops_the_lease(clk):
    p = mk(origin="proposal")
    assert not goals.claim_lease(p["id"], "x")
    g = mk()
    goals.claim_lease(g["id"], "x")
    goals.transition(g["id"], "paused")
    assert goals.get(g["id"])["lease_owner"] is None


# ------------------------------------------------------------------------------------------ notes and runs
def test_notes_kinds_and_order(clk):
    g = mk()
    for i, kind in enumerate(["progress", "side_effect", "checkpoint"]):
        goals.add_note(g["id"], kind, f"n{i}", {"k": i})
    notes = goals.list_notes(g["id"])
    assert [n["text"] for n in notes] == ["n0", "n1", "n2"] and notes[1]["data"] == {"k": 1}
    assert [n["kind"] for n in goals.list_notes(g["id"], kind="side_effect")] == ["side_effect"]
    with pytest.raises(goals.GoalError):
        goals.add_note(g["id"], "gossip", "x")
    with pytest.raises(goals.GoalError):
        goals.add_note(g["id"], "progress", "x" * 2001)
    with pytest.raises(goals.NotFound):
        goals.add_note("nope", "progress", "x")


# ------------------------------------------------------------------------------------------- kill switch
def test_killswitch_parks_and_restores_only_its_own(clk):
    a, b, c = mk(title="a"), mk(title="b"), mk(title="c")
    goals.transition(b["id"], "paused", actor="user")              # the user paused b themselves
    goals.transition(c["id"], "waiting", wait_kind="time")
    ids = goals.pause_for_killswitch()
    assert ids == [a["id"]]
    assert goals.get(a["id"])["status"] == "paused" and goals.get(a["id"])["paused_by"] == "killswitch"
    assert goals.get(c["id"])["status"] == "waiting"
    assert goals.resume_after_killswitch() == [a["id"]]
    assert goals.get(a["id"])["status"] == "active" and goals.get(b["id"])["status"] == "paused"


@pytest.mark.asyncio
async def test_component_wires_the_killswitch(clk):
    from hub.autonomy import runtime
    killswitch._pause_cbs.clear()
    killswitch._resume_cbs.clear()
    rt = runtime.build_runtime()
    g = mk()
    goals.COMPONENT["start"](rt)
    try:
        killswitch.pause()
        assert goals.get(g["id"])["status"] == "paused"
        killswitch.resume()
        assert goals.get(g["id"])["status"] == "active"
    finally:
        goals.COMPONENT["stop"](rt)
        killswitch.resume()
    killswitch.pause()                                              # no callback left: nothing happens
    assert goals.get(g["id"])["status"] == "active"
    killswitch.resume()


@pytest.mark.asyncio
async def test_starting_while_paused_parks_active_goals(clk):
    from hub.autonomy import runtime
    g = mk()
    killswitch.pause()
    rt = runtime.build_runtime()
    goals.COMPONENT["start"](rt)
    try:
        assert goals.get(g["id"])["status"] == "paused"
    finally:
        goals.COMPONENT["stop"](rt)
        killswitch.resume()


# ------------------------------------------------------------------------------------------------- REST
def _client(admin: bool) -> TestClient:
    app = FastAPI()
    app.include_router(api_goals.router)
    scopes = frozenset({"client", "admin"} if admin else {"client"})

    @app.middleware("http")
    async def _principal(request, call_next):
        request.state.principal = api_auth.Principal("u", "owner", scopes, "legacy")
        return await call_next(request)
    return TestClient(app)


def test_rest_reads_need_no_admin_writes_do(clk):
    g = mk()
    plain = _client(False)
    assert plain.get("/api/goals").status_code == 200
    assert plain.get(f"/api/goals/{g['id']}").json()["goal"]["title"] == "Find a flight"
    assert plain.get(f"/api/goals/{g['id']}/notes").status_code == 200
    assert plain.post("/api/goals", json={"title": "x"}).status_code == 403
    assert plain.patch(f"/api/goals/{g['id']}", json={"status": "paused"}).status_code == 403
    assert plain.post(f"/api/goals/{g['id']}/notes", json={"text": "x"}).status_code == 403
    assert goals.get(g["id"])["status"] == "active"


def test_rest_admin_lifecycle(clk):
    c = _client(True)
    r = c.post("/api/goals", json={"title": "Reorganise notes", "spec": "by project", "budget": {"max_episodes": 4}})
    assert r.status_code == 201
    g = r.json()["goal"]
    assert g["status"] == "active" and g["origin"] == "user" and g["taint"] == "none"
    assert g["provenance"] == {"via": "rest"} and g["budget"]["max_episodes"] == 4
    gid = g["id"]
    assert c.patch(f"/api/goals/{gid}", json={"status": "paused"}).json()["goal"]["status"] == "paused"
    assert c.patch(f"/api/goals/{gid}", json={"status": "waiting"}).status_code == 422     # not a patchable status
    assert c.patch(f"/api/goals/{gid}", json={"status": "done"}).status_code == 409        # paused -> done is illegal
    assert c.patch(f"/api/goals/{gid}", json={"status": "active", "title": "Tidy notes",
                                              "budget": {"max_episodes": 6}}).json()["goal"]["title"] == "Tidy notes"
    assert c.post(f"/api/goals/{gid}/notes", json={"text": "remember the archive"}).status_code == 201
    body = c.get(f"/api/goals/{gid}").json()
    assert [n["kind"] for n in body["notes"]] == ["user"] and body["goal"]["budget"]["max_episodes"] == 6
    assert [x["id"] for x in c.get("/api/goals?status=active").json()["goals"]] == [gid]
    assert c.patch(f"/api/goals/{gid}", json={"status": "cancelled"}).json()["goal"]["status"] == "cancelled"
    assert c.patch(f"/api/goals/{gid}", json={"title": "late edit"}).status_code == 409    # terminal: not editable


def test_rest_errors(clk):
    c = _client(True)
    assert c.get("/api/goals/nope").status_code == 404
    assert c.patch("/api/goals/nope", json={"status": "paused"}).status_code == 404
    assert c.post("/api/goals", json={"title": ""}).status_code == 422
    assert c.post("/api/goals", json={"title": "x", "budget": {"max_episodes": 0}}).status_code == 422
    assert c.post("/api/goals", json={"title": "x" * 300}).status_code == 422
    assert c.get("/api/goals?status=weird").status_code == 422
    # a REST caller cannot smuggle origin/taint: the body model ignores them and the goal is a plain user goal
    g = c.post("/api/goals", json={"title": "x", "taint": "none", "origin": "trigger", "status": "done"}).json()["goal"]
    assert g["origin"] == "user" and g["status"] == "active"


def test_goal_event_stream_is_valid_for_the_ws_topic_list():
    assert "goals" in events.TOPICS and "autonomy" in events.TOPICS
