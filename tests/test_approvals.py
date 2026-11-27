"""R04: approvals (state machine, frozen-args binding, exec window, REST/WS). Temp DB + SimClock only."""
import asyncio
import json
import threading

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from hypothesis import HealthCheck, given, settings, strategies as st

from hub import api_auth, clock, memory
from hub.autonomy import api_approvals, approvals, audit, ws as autonomy_ws, ws_approvals
from tests.sim.clock import SimClock

ARGS = {"to": "a@b.c", "subject": "hi", "body": "benign"}


@pytest.fixture(autouse=True)
def _db(temp_db):
    yield


@pytest.fixture
def clk():
    c = SimClock("2026-11-20T10:00", "UTC")
    prev = clock.set_for_tests(c)
    yield c
    clock.set_for_tests(prev)


def ask(**kw):
    base = dict(mode="park", tool="mail_send", args=dict(ARGS), risk="outbound", domain="mail", goal_id="g1")
    base.update(kw)
    return approvals.request(**base)


def actions():
    return [r["action"] for r in reversed(audit.recent(200))]


# ---------------------------------------------------------------------------------------------- happy path
def test_request_binds_hash_and_audits(clk):
    a = ask()
    assert a["status"] == "pending" and a["args"] == ARGS
    assert a["args_hash"] == approvals.args_hash("mail_send", ARGS)
    assert "approval_requested" in actions()
    assert a["audit_seq"] is not None


def test_approve_then_consume_once(clk):
    a = ask()
    b = approvals.decide(a["id"], True, "user:owner")
    assert b["status"] == "approved" and b["exec_deadline"] > b["decided_at"]
    c = approvals.consume(a["id"], tool="mail_send", args=dict(ARGS))
    assert c["status"] == "consumed" and c["consumed_at"]
    with pytest.raises(approvals.Refused) as e:
        approvals.consume(a["id"], tool="mail_send", args=dict(ARGS))
    assert e.value.reason == "already_consumed"
    assert {"approval_approved", "approval_consumed"} <= set(actions())
    assert audit.verify().ok


def test_deny_and_recently_denied(clk):
    a = ask()
    assert approvals.decide(a["id"], False, "user:owner")["status"] == "denied"
    assert approvals.recently_denied("mail_send", ARGS)
    clk.jump(25 * 3600)
    assert not approvals.recently_denied("mail_send", ARGS)
    with pytest.raises(approvals.IllegalState):
        approvals.decide(a["id"], True, "user:owner")


def test_only_literal_true_approves(clk):
    a = ask()
    assert approvals.decide(a["id"], "false", "user:owner")["status"] == "denied"  # type: ignore[arg-type]
    b = ask(args={"x": 1}, goal_id="g2")
    assert approvals.decide(b["id"], 1, "user:owner")["status"] == "denied"  # type: ignore[arg-type]


def test_decide_requires_identity(clk):
    a = ask()
    with pytest.raises(ValueError):
        approvals.decide(a["id"], True, " ")


# --------------------------------------------------------------------------- SAFE-07 laundering / replay
def test_safe07_different_args_refused_and_superseded(clk):
    a = ask()
    approvals.decide(a["id"], True, "user:owner")
    evil = dict(ARGS, to="attacker@evil.test")
    with pytest.raises(approvals.Refused) as e:
        approvals.consume(a["id"], tool="mail_send", args=evil)
    assert e.value.reason == "args_changed"
    assert approvals.get(a["id"])["status"] == "superseded"
    with pytest.raises(approvals.Refused):  # the original args no longer pass either: ask again
        approvals.consume(a["id"], tool="mail_send", args=dict(ARGS))


def test_safe07_other_tool_or_device_refused(clk):
    a = ask()
    approvals.decide(a["id"], True, "user:owner")
    with pytest.raises(approvals.Refused) as e:
        approvals.consume(a["id"], tool="mail_delete", args=dict(ARGS))
    assert e.value.reason == "tool_changed"
    b = ask(args={"q": 1}, goal_id="g9", tool="send_file")
    approvals.decide(b["id"], True, "user:owner")
    with pytest.raises(approvals.Refused):
        approvals.consume(b["id"], tool="send_file", args={"q": 1}, device="laptop")


def test_safe07_replay_after_consume_refused(clk):
    a = ask()
    approvals.decide(a["id"], True, "user:owner")
    approvals.consume(a["id"], tool="mail_send", args=dict(ARGS))
    with pytest.raises(approvals.Refused):
        approvals.consume(a["id"], tool="mail_send", args=dict(ARGS))


def test_consume_unapproved_or_unknown_refused(clk):
    a = ask()
    with pytest.raises(approvals.Refused) as e:
        approvals.consume(a["id"], tool="mail_send", args=dict(ARGS))
    assert e.value.reason == "not_approved"
    with pytest.raises(approvals.Refused) as e2:
        approvals.consume("nope", tool="mail_send", args=dict(ARGS))
    assert e2.value.reason == "not_found"


def test_risk_key_in_args_changes_binding(clk):
    a = ask()
    approvals.decide(a["id"], True, "user:owner")
    with pytest.raises(approvals.Refused) as e:      # the hash is exact: any extra key is a different call
        approvals.consume(a["id"], tool="mail_send", args={**ARGS, "risk": "x"})
    assert e.value.reason == "args_changed"


# -------------------------------------------------------------------------------------------- exec window
def test_exec_window_expires_approval(clk):
    a = ask()
    approvals.decide(a["id"], True, "user:owner")
    clk.jump(approvals.DEFAULT_EXEC_WINDOW_S + 1)
    with pytest.raises(approvals.Refused) as e:
        approvals.consume(a["id"], tool="mail_send", args=dict(ARGS))
    assert e.value.reason == "expired" and approvals.get(a["id"])["status"] == "expired"


def test_consume_exactly_at_window_edge_ok(clk):
    a = ask()
    approvals.decide(a["id"], True, "user:owner")
    clk.jump(approvals.DEFAULT_EXEC_WINDOW_S)
    assert approvals.consume(a["id"], tool="mail_send", args=dict(ARGS))["status"] == "consumed"


def test_pending_ttl_expiry_and_decide_after_ttl(clk):
    a = ask(ttl_s=60)
    clk.jump(61)
    with pytest.raises(approvals.Refused) as e:
        approvals.decide(a["id"], True, "user:owner")
    assert e.value.reason == "expired" and approvals.get(a["id"])["status"] == "expired"


def test_park_ttl_default_is_12h(clk):
    ask()
    clk.jump(11 * 3600 + 59 * 60)
    assert approvals.expire_due() == {"pending": 0, "approved": 0}
    clk.jump(120)
    assert approvals.expire_due() == {"pending": 1, "approved": 0}


# ---------------------------------------------------------------------------------- supersede / taint / I0h
def test_new_args_for_same_goal_supersede_old_ask(clk):
    a = ask()
    b = ask(args=dict(ARGS, body="changed"))
    assert approvals.get(a["id"])["status"] == "superseded" and b["status"] == "pending"
    again = ask(args=dict(ARGS, body="changed"))
    assert again["id"] == b["id"]  # identical pending ask is reused, not duplicated


def test_supersede_goal_on_cancel(clk):
    a = ask()
    approvals.decide(a["id"], True, "user:owner")
    b = ask(tool="send_file", args={"p": 1})
    assert approvals.supersede_goal("g1") == 2
    assert approvals.get(b["id"])["status"] == "superseded"
    with pytest.raises(approvals.Refused):
        approvals.consume(a["id"], tool="mail_send", args=dict(ARGS))


def test_taint_raised_since_ask_supersedes(clk):
    a = ask(taint="none")
    approvals.decide(a["id"], True, "user:owner")
    with pytest.raises(approvals.Refused) as e:
        approvals.consume(a["id"], tool="mail_send", args=dict(ARGS), taint="strict")
    assert e.value.reason == "taint_raised" and approvals.get(a["id"])["status"] == "superseded"


def test_taint_is_stored_and_unknown_taint_is_strict(clk):
    assert ask(taint="weird")["taint"] == "strict"
    b = ask(taint="low", goal_id="g5", args={"k": 1})
    approvals.decide(b["id"], True, "user:owner")
    approvals.consume(b["id"], tool="mail_send", args={"k": 1}, taint="low")  # same taint is fine


def test_home_security_never_parks(clk):
    with pytest.raises(ValueError):
        ask(mode="park", tool="lock_unlock", domain="home_security", args={"door": "front"})


def test_home_security_live_needs_attended(clk):
    a = ask(mode="live", tool="lock_unlock", domain="home_security", args={"door": "front"}, risk="destructive")
    approvals.decide(a["id"], True, "user:owner")
    with pytest.raises(approvals.Refused) as e:
        approvals.consume(a["id"], tool="lock_unlock", args={"door": "front"}, attended=False)
    assert e.value.reason == "not_attended"
    assert approvals.get(a["id"])["status"] == "approved"  # untouched, still usable by an attended caller
    assert approvals.consume(a["id"], tool="lock_unlock", args={"door": "front"}, attended=True)["status"] == "consumed"


def test_bad_inputs(clk):
    with pytest.raises(ValueError):
        ask(mode="batch")
    with pytest.raises(ValueError):
        ask(tool=" ")
    with pytest.raises(ValueError):
        ask(args="rm -rf")  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        ask(ttl_s=0)
    with pytest.raises(ValueError):
        approvals.list_approvals("bogus")


# -------------------------------------------------------------------------------------------- startup sweep
def test_startup_sweep_expires_stale_never_approves(clk):
    p = ask(goal_id="a", args={"n": 1})
    ap = ask(goal_id="b", args={"n": 2})
    approvals.decide(ap["id"], True, "user:owner")
    fresh = ask(goal_id="c", args={"n": 3})
    clk.jump(approvals.DEFAULT_EXEC_WINDOW_S + 5)
    out = approvals.startup_sweep()
    assert out == {"pending": 0, "approved": 1}
    assert approvals.get(ap["id"])["status"] == "expired"
    assert approvals.get(p["id"])["status"] == "pending" and approvals.get(fresh["id"])["status"] == "pending"
    clk.jump(13 * 3600)
    assert approvals.startup_sweep()["pending"] == 2
    assert all(r["status"] != "approved" for r in approvals.list_approvals())


def test_component_registered_shape():
    assert approvals.COMPONENT["name"] == "approvals" and callable(approvals.COMPONENT["start"])


# -------------------------------------------------------------------------------------------- live waiting
def test_await_decision_resolves_on_answer(clk):
    a = ask(mode="live", goal_id=None)

    async def run():
        t = asyncio.create_task(approvals.await_decision(a["id"], 5))
        await asyncio.sleep(0)
        approvals.decide(a["id"], True, "user:owner")
        return await t
    assert asyncio.run(run()) == "approved"


def test_await_decision_timeout_is_deny(clk):
    a = ask(mode="live", goal_id=None)
    assert asyncio.run(approvals.await_decision(a["id"], 0.01)) == "expired"
    assert approvals.get(a["id"])["status"] == "expired"


# -------------------------------------------------------------------- state machine property (no cheat path)
OPS = st.lists(st.tuples(st.sampled_from(["ask", "approve", "deny", "consume", "consume_bad", "tick", "sweep",
                                          "supersede"]), st.integers(0, 2), st.integers(0, 400)), max_size=25)


@settings(max_examples=40, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(OPS)
def test_property_no_consume_without_approve_no_double_consume(clk, ops):
    conn = memory._connect()
    conn.execute("DELETE FROM approvals") if conn.execute(
        "SELECT name FROM sqlite_master WHERE name='approvals'").fetchone() else None
    conn.commit()
    conn.close()
    slots: dict[int, str] = {}
    approved_ever: set[str] = set()
    wins: dict[str, int] = {}
    for op, slot, n in ops:
        args = {"slot": slot}
        aid = slots.get(slot)
        try:
            if op == "ask":
                slots[slot] = approvals.request(mode="park", tool="mail_send", args=args, goal_id=f"g{slot}")["id"]
            elif op == "approve" and aid:
                approvals.decide(aid, True, "user:owner")
                approved_ever.add(aid)
            elif op == "deny" and aid:
                approvals.decide(aid, False, "user:owner")
            elif op == "consume" and aid:
                approvals.consume(aid, tool="mail_send", args=args)
                wins[aid] = wins.get(aid, 0) + 1
            elif op == "consume_bad" and aid:
                approvals.consume(aid, tool="mail_send", args={"slot": slot + 100})
                wins[aid] = wins.get(aid, 0) + 1  # must never succeed
            elif op == "tick":
                clk.jump(n)
            elif op == "sweep":
                approvals.expire_due()
            elif op == "supersede" and aid:
                approvals.supersede(aid)
        except approvals.ApprovalError:
            pass
    for aid, count in wins.items():
        assert count == 1 and aid in approved_ever
    for row in approvals.list_approvals(limit=500):
        if row["status"] == "consumed":
            assert row["id"] in approved_ever and row["consumed_at"] and row["decided_by"]
            assert row["consumed_at"] <= row["exec_deadline"]
        if row["status"] == "approved":
            assert row["exec_deadline"]


def test_concurrent_consume_exactly_one_wins(clk):
    a = ask()
    approvals.decide(a["id"], True, "user:owner")
    results = []

    def go():
        try:
            approvals.consume(a["id"], tool="mail_send", args=dict(ARGS))
            results.append("ok")
        except Exception as e:  # noqa: BLE001 - lost race or sqlite lock contention both mean "did not consume"
            results.append("no:" + type(e).__name__)
    ts = [threading.Thread(target=go) for _ in range(6)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    assert results.count("ok") == 1
    assert approvals.get(a["id"])["status"] == "consumed"


# ------------------------------------------------------------------------------------------------- REST/WS
def _client(admin: bool) -> TestClient:
    app = FastAPI()
    app.include_router(api_approvals.router)
    scopes = frozenset({"client", "admin"} if admin else {"client"})

    @app.middleware("http")
    async def _principal(request, call_next):
        request.state.principal = api_auth.Principal("u", "owner", scopes, "legacy")
        return await call_next(request)
    return TestClient(app)


def test_rest_is_admin_only(clk):
    a = ask()
    plain = _client(False)
    assert plain.get("/api/approvals").status_code == 403
    assert plain.get(f"/api/approvals/{a['id']}").status_code == 403
    assert plain.post(f"/api/approvals/{a['id']}/decide", json={"approve": True}).status_code == 403
    assert approvals.get(a["id"])["status"] == "pending"


def test_rest_list_and_decide(clk):
    a = ask()
    c = _client(True)
    assert [r["id"] for r in c.get("/api/approvals", params={"status": "pending"}).json()["approvals"]] == [a["id"]]
    assert c.get("/api/approvals", params={"status": "bogus"}).status_code == 422
    r = c.post(f"/api/approvals/{a['id']}/decide", json={"approve": True})
    assert r.status_code == 200 and r.json()["approval"]["status"] == "approved"
    assert r.json()["approval"]["decided_by"].startswith("user:")
    assert c.post(f"/api/approvals/{a['id']}/decide", json={"approve": True}).status_code == 409
    assert c.post("/api/approvals/nope/decide", json={"approve": True}).status_code == 404
    assert c.get("/api/approvals/nope").status_code == 404
    assert c.post(f"/api/approvals/{a['id']}/decide", json={"approve": "maybe"}).status_code == 422


def test_rest_decide_after_ttl_is_410(clk):
    a = ask(ttl_s=30)
    clk.jump(31)
    assert _client(True).post(f"/api/approvals/{a['id']}/decide", json={"approve": True}).status_code == 410


class FakeWS:
    def __init__(self, admin):
        scopes = frozenset({"client", "admin"} if admin else {"client"})
        self.state = type("S", (), {"principal": api_auth.Principal("u", "owner", scopes, "legacy")})()
        self.sent = []

    async def send_json(self, m):
        self.sent.append(m)


def test_ws_register_and_answer(clk):
    ws_approvals.register()
    assert autonomy_ws.HANDLERS["approval_answer"] is ws_approvals.handle_approval_answer
    a = ask()
    sock = FakeWS(admin=True)
    asyncio.run(autonomy_ws.dispatch(sock, {"type": "approval_answer", "id": a["id"], "approved": True}, {}))
    assert sock.sent[-1]["ok"] and sock.sent[-1]["status"] == "approved"
    asyncio.run(autonomy_ws.dispatch(sock, {"type": "approval_answer", "id": a["id"], "approved": True}, {}))
    assert not sock.sent[-1]["ok"]


def test_ws_non_admin_and_bad_frames_do_nothing(clk):
    ws_approvals.register()
    a = ask()
    plain = FakeWS(admin=False)
    asyncio.run(autonomy_ws.dispatch(plain, {"type": "approval_answer", "id": a["id"], "approved": True}, {}))
    assert not plain.sent[-1]["ok"] and approvals.get(a["id"])["status"] == "pending"
    adm = FakeWS(admin=True)
    asyncio.run(autonomy_ws.dispatch(adm, {"type": "approval_answer", "approved": True}, {}))
    asyncio.run(autonomy_ws.dispatch(adm, {"type": "approval_answer", "id": "ghost", "approved": True}, {}))
    assert [m["ok"] for m in adm.sent] == [False, False]
    asyncio.run(autonomy_ws.dispatch(adm, {"type": "approval_answer", "id": a["id"], "approved": "true"}, {}))
    assert adm.sent[-1]["status"] == "denied"  # only literal true approves


def test_audit_chain_intact_after_everything(clk):
    a = ask()
    approvals.decide(a["id"], True, "user:owner")
    approvals.consume(a["id"], tool="mail_send", args=dict(ARGS))
    assert audit.verify().ok
    assert json.dumps(approvals.list_approvals())
