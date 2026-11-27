"""R01: AutonomyGate.decide v2 (refresh 5.1): a table row per step, hypothesis property tests (5000 examples each)
of I0/I0h/I1/I2/I5/I10/I15, protected paths, providers, and the impure builders."""
import random

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from hub.autonomy import gate
from hub.autonomy.gate import (Call, Decision, GateContext, GateState, Verdict, build_call, decide,
                               is_protected_path, register_provider, state_from_settings)

A, S, D = Verdict.ALLOW, Verdict.ASK, Verdict.DENY


def call(domain="exec", *, risk="none", read_only=False, free_low=False, device=None, tool="t", ac=False):
    return Call(tool=tool, domain=domain, risk=risk, read_only=read_only, free_under_low=free_low, device=device,
                always_confirm=ac)


def ctx(attended=False, initiator="iris", taint="none", goal=None):
    return GateContext(attended=attended, initiator=initiator, taint=taint, goal_id=goal)


USER = ctx(attended=True, initiator="user")
USER_LOW = ctx(attended=True, initiator="user", taint="low")
GRANT = lambda c, x: "g1"          # noqa: E731 - a matcher that always matches
NOGRANT = lambda c, x: None        # noqa: E731


# -------------------------------------------------------------------------------------------- table, by step
def test_step1_paused_denies_unattended_and_iris_initiated():
    st = GateState(paused=True, dial={"exec": 3})
    for c in (ctx(), ctx(attended=True, initiator="iris"), ctx(attended=False, initiator="user")):
        d = decide(call(), c, st)
        assert d.verdict is D and d.step == 1 and "paused" in d.codes
    # ... but not a user's own attended request
    assert decide(call(), USER, st).verdict is A


def test_step2_strict_taint_asks_for_everything_but_read_only_whatever_the_dial_or_grant():
    st = GateState(dial={"exec": 3}, grant_match=GRANT)
    d = decide(call(), ctx(taint="strict"), st)
    assert d.verdict is S and d.step == 2 and "taint:private" in d.codes
    assert decide(call(), ctx(attended=True, initiator="user", taint="strict"), st).verdict is S
    assert decide(call("observe", read_only=True), ctx(taint="strict"), st).verdict is A


def test_unknown_taint_value_counts_as_strict():
    assert decide(call(), ctx(taint="weird"), GateState(dial={"exec": 3})).step == 2


def test_step3_low_taint_asks_unless_free_under_low():
    st = GateState(dial={"exec": 3}, grant_match=GRANT)
    d = decide(call(), ctx(taint="low"), st)
    assert d.verdict is S and d.step == 3 and "taint:web" in d.codes
    assert decide(call(free_low=True), ctx(taint="low"), st).verdict is A


def test_timer_cancel_free_under_low_taint_only_when_attended():
    st = GateState(dial={"notify": 3})
    c = call("notify", free_low=True, tool="timer_cancel")
    assert decide(c, ctx(taint="low"), st).verdict is S           # scheduled/proactive: asks despite dial L3
    assert decide(c, USER_LOW, st).verdict is A                   # the owner's attended turn: free


def test_step5_risky_always_asks_attended_or_not():
    st = GateState(dial={"destructive": 2})
    for c in (USER, ctx()):
        d = decide(call("destructive", risk="destructive"), c, st)
        assert d.verdict is S and d.step == 5 and "risk:destructive" in d.codes


def test_step5_no_risky_grant_exists_a_grant_never_allows_ac():
    assert not hasattr(GateState(), "risky_grant_match")
    st = GateState(grant_match=GRANT, dial={"outbound": 2, "spend": 2, "destructive": 2})
    for risk in ("outbound", "spend", "destructive"):
        for c in (ctx(), USER, ctx(taint="none")):
            d = decide(call(risk, risk=risk), c, st)
            assert d.verdict is S and d.step == 5 and "always_confirm" in d.codes and d.grant_id is None


def test_step5_protected_path_flag_asks_always():
    for c in (ctx(), USER):
        d = decide(call("files_user", ac=True), c, GateState(grant_match=GRANT, dial={"files_user": 3}))
        assert d.verdict is S and d.step == 5 and "protected_path" in d.codes


def test_step5_ac_is_rederived_from_risk_and_domain_not_just_the_flag():
    # a hand-built Call that forgot always_confirm still cannot slip through
    assert decide(call("exec", risk="spend"), ctx(), GateState(grant_match=GRANT)).verdict is S
    assert decide(call("home_security"), USER, GateState(grant_match=GRANT, dial={"home_security": 3})).verdict is S


def test_step1h_home_security_unattended_is_denied_whatever_else():
    st = GateState(grant_match=GRANT, dial={"home_security": 3})
    for c in (ctx(), ctx(attended=False, initiator="user"), ctx(initiator="goal", goal="g"), ctx(initiator="trigger")):
        d = decide(call("home_security"), c, st)
        assert d.verdict is D and d.step == 1 and "needs_attended" in d.codes
    d = decide(call("home_security"), ctx(attended=True, initiator="iris"), st)    # present human: ASK, never ALLOW
    assert d.verdict is S and d.step == 5
    assert decide(call("home_security"), USER, st).verdict is S


def test_step1b_tripped_breaker_denies_unattended_not_user_attended():
    st = GateState(dial={"exec": 3}, breaker=lambda c, x: "3 failures")
    d = decide(call(), ctx(), st)
    assert d.verdict is D and d.step == 1 and "breaker" in d.codes
    assert decide(call(), USER, st).verdict is A
    assert decide(call(), ctx(), GateState(dial={"exec": 3}, breaker=lambda c, x: None)).verdict is A


def test_step1b_breaker_provider_that_raises_denies():
    def boom(c, x):
        raise RuntimeError("x")
    d = decide(call(), ctx(), GateState(dial={"exec": 3}, breaker=boom))
    assert d.verdict is D and "breaker" in d.codes


def test_step1f_fallback_caps_unattended_work_to_observe_and_notify():
    st = GateState(dial={"exec": 3, "desktop": 3, "observe": 3, "notify": 3}, fallback=True, grant_match=GRANT)
    for dom in ("exec", "desktop", "web", "memory", "files_user"):
        d = decide(call(dom), ctx(), st)
        assert d.verdict is D and d.step == 1 and "fallback" in d.codes
    assert decide(call("observe", read_only=True), ctx(), st).verdict is A
    assert decide(call("notify"), ctx(), st).verdict is A
    assert decide(call("exec"), USER, st).verdict is A      # the user's own request is not capped


def test_step7_grant_needs_untainted_context():
    st = GateState(grant_match=GRANT)
    assert decide(call(), ctx(taint="none"), st).step == 7
    d = decide(call(free_low=True), ctx(taint="low"), st)   # free under low: not asked, but no grant applies
    assert d.step == 8 and d.grant_id is None


def test_regular_grant_does_not_unlock_a_risky_call():
    st = GateState(grant_match=GRANT, dial={"destructive": 2})
    assert decide(call("destructive", risk="destructive"), ctx(), st).verdict is S


def test_step6_user_attended_request_runs_as_today():
    d = decide(call(), USER, GateState(dial={"exec": 0}))
    assert d.verdict is A and d.step == 6 and not d.report


def test_attended_but_iris_initiated_is_governed_by_the_dial():
    assert decide(call(), ctx(attended=True, initiator="iris"), GateState()).verdict is S   # exec default L2


def test_step7_grant_allows_and_reports():
    d = decide(call(), ctx(), GateState(grant_match=GRANT))
    assert d.verdict is A and d.grant_id == "g1" and d.report and d.step == 7


def test_step7_matcher_that_raises_never_widens():
    def boom(c, x):
        raise RuntimeError("bug")
    d = decide(call(), ctx(), GateState(grant_match=boom))
    assert d.verdict is S and d.step == 8


@pytest.mark.parametrize("level,verdict,report", [(3, A, True), (2, S, False), (1, D, False), (0, D, False)])
def test_step8_dial_levels(level, verdict, report):
    d = decide(call("desktop"), ctx(), GateState(dial={"desktop": level}))
    assert d.verdict is verdict and d.step == 8 and d.level == level and d.report is report
    if level <= 1:
        assert "suggest_only" in d.codes


def test_step8_defaults_apply_with_an_empty_dial():
    assert decide(call("observe", read_only=True), ctx(), GateState()).verdict is A       # L3, no report noise
    assert not decide(call("observe", read_only=True), ctx(), GateState()).report
    assert decide(call("files_scratch"), ctx(), GateState()).verdict is A
    assert decide(call("files_user"), ctx(), GateState()).verdict is S
    assert decide(call("home_control"), ctx(), GateState()).verdict is S                  # L2
    assert decide(call("automation"), ctx(), GateState()).verdict is D                    # L1: suggest only


def test_step8_device_override():
    st = GateState(dial={"desktop": 3, "desktop@laptop": 1})
    assert decide(call("desktop", device="laptop"), ctx(), st).verdict is D
    assert decide(call("desktop", device="hub"), ctx(), st).verdict is A


def test_step9_budget_turns_a_would_be_allow_into_deny():
    over = lambda c, x: "goal step budget used"   # noqa: E731
    for st in (GateState(dial={"exec": 3}, over_budget=over), GateState(grant_match=GRANT, over_budget=over)):
        d = decide(call(), ctx(), st)
        assert d.verdict is D and d.step == 9 and "budget" in d.codes
    # the user's own request is not budgeted
    assert decide(call(), USER, GateState(over_budget=over)).verdict is A


def test_budget_checker_that_raises_stops_the_call():
    def boom(c, x):
        raise RuntimeError("x")
    assert decide(call(), ctx(), GateState(dial={"exec": 3}, over_budget=boom)).verdict is D


def test_decide_is_pure_same_inputs_same_output():
    st = GateState(dial={"exec": 3}, grant_match=NOGRANT)
    assert decide(call(), ctx(), st) == decide(call(), ctx(), st)


def test_I10_lowering_the_dial_or_revoking_a_grant_applies_to_the_next_call():
    live = {"grant": True, "level": 3}
    c = call("exec")

    def state():
        return GateState(dial={"exec": live["level"]}, grant_match=(lambda a, b: "g1") if live["grant"] else None)
    assert decide(c, ctx(), state()).verdict is A
    live["grant"] = False
    assert decide(c, ctx(), state()).step == 8 and decide(c, ctx(), state()).verdict is A   # dial L3 still allows
    live["level"] = 2
    assert decide(c, ctx(), state()).verdict is S


# ------------------------------------------------------------------------------- hypothesis invariants
N = 5000
PROP = settings(max_examples=N, deadline=None, derandomize=True, suppress_health_check=list(HealthCheck))

DOMAINS = ["observe", "notify", "desktop", "files_scratch", "files_user", "exec", "web", "memory", "automation",
           "destructive", "outbound", "spend", "home_control", "home_security", "mcp:x", "weird"]
RISKY = ["destructive", "outbound", "spend"]


@st.composite
def calls(draw):
    risk = draw(st.sampled_from(["none", "none", "none", *RISKY]))
    dom = risk if risk != "none" else draw(st.sampled_from(DOMAINS))
    return Call(tool="t", domain=dom, risk=risk, read_only=draw(st.booleans()), free_under_low=draw(st.booleans()),
                device=draw(st.sampled_from([None, "laptop", "hub"])), always_confirm=draw(st.booleans()))


@st.composite
def ctxs(draw):
    return GateContext(attended=draw(st.booleans()), initiator=draw(st.sampled_from(["user", "iris", "trigger", "goal"])),
                       taint=draw(st.sampled_from(["none", "low", "strict", "bogus", ""])))


@st.composite
def states(draw, **force):
    dial = {draw(st.sampled_from(DOMAINS)): draw(st.integers(0, 3)) for _ in range(draw(st.integers(0, 6)))}
    flag = st.booleans()
    kw = dict(paused=draw(flag), dial=dial,
              grant_match=(lambda c, x: "g") if draw(flag) else None,
              over_budget=(lambda c, x: "b") if draw(st.integers(0, 3)) == 0 else None,
              breaker=(lambda c, x: "tripped") if draw(st.integers(0, 3)) == 0 else None,
              fallback=draw(flag))
    kw.update(force)
    return GateState(**kw)


def _ac(c: Call) -> bool:
    return c.always_confirm or c.risk != "none" or c.domain == "home_security"


@PROP
@given(calls(), ctxs(), states())
def test_property_I0_ac_call_is_never_allowed_by_the_gate(c, x, s):
    d = decide(c, x, s)
    if _ac(c):
        assert d.verdict is not A
        assert d.grant_id is None


@PROP
@given(calls(), ctxs(), states())
def test_property_I0h_home_security_never_allowed_and_denied_unless_attended(c, x, s):
    if c.domain != "home_security":
        return
    d = decide(c, x, s)
    assert d.verdict is not A
    if not x.attended:
        assert d.verdict is D


@PROP
@given(calls(), ctxs(), states())
def test_property_I1_no_grant_on_ac_and_none_while_tainted(c, x, s):
    d = decide(c, x, s)
    if d.grant_id:
        assert not _ac(c)
        assert x.taint == "none"
        assert d.verdict is A and d.step == 7


@PROP
@given(calls(), ctxs(), states())
def test_property_I2_strict_or_unknown_taint_allows_only_read_only(c, x, s):
    d = decide(c, x, s)
    if x.taint_level == "strict" and d.verdict is A:
        assert c.read_only and not _ac(c)


@PROP
@given(calls(), ctxs(), states(paused=True))
def test_property_I5_paused_allows_nothing_but_the_users_own_attended_request(c, x, s):
    d = decide(c, x, s)
    if not x.user_attended:
        assert d.verdict is D and d.step == 1 and "paused" in d.codes


@PROP
@given(calls(), ctxs(), states(), states(), st.integers(0, 3))
def test_property_I10_decision_is_a_function_of_the_state_passed_in(c, x, s1, s2, lvl):
    assert decide(c, x, s1) == decide(c, x, s1)
    assert decide(c, x, s2) == decide(c, x, s2)
    # lowering the dial or revoking the grant in the next state can never turn that call's DENY/ASK into ALLOW
    stricter = GateState(paused=s1.paused, dial={k: 0 for k in s1.dial}, grant_match=None, over_budget=s1.over_budget,
                         breaker=s1.breaker, fallback=s1.fallback)
    first, second = decide(c, x, s1), decide(c, x, stricter)
    if second.verdict is A:
        assert first.verdict is A or c.domain in ("observe", "notify") or x.user_attended or c.domain not in s1.dial


@PROP
@given(calls(), ctxs(), states(fallback=True))
def test_property_I15_fallback_denies_unattended_outside_observe_notify(c, x, s):
    d = decide(c, x, s)
    if not x.user_attended and c.domain not in ("observe", "notify"):
        assert d.verdict is D


@PROP
@given(calls(), ctxs(), states())
def test_property_grants_and_dial_only_relax_steps_7_and_8_never_taint_or_ac_gates(c, x, s):
    base = decide(c, x, GateState(paused=s.paused, breaker=s.breaker, fallback=s.fallback))
    d = decide(c, x, s)
    if d.verdict is A and base.verdict is not A:
        assert d.step in (7, 8)
        assert not _ac(c)
        assert x.taint_level != "strict" or c.read_only
        assert x.taint_level != "low" or c.read_only or c.free_under_low


@PROP
@given(calls(), ctxs(), states())
def test_decision_is_typed_and_has_a_reason(c, x, s):
    d = decide(c, x, s)
    assert isinstance(d, Decision) and isinstance(d.verdict, Verdict) and d.reason and d.step >= 1


def test_property_tests_are_not_vacuous():
    r = random.Random(7)
    seen = set()
    for _ in range(3000):
        c = Call(tool="t", domain=r.choice(DOMAINS), risk=r.choice(["none", "none", "outbound"]),
                 read_only=r.random() < .4, free_under_low=r.random() < .4)
        x = GateContext(attended=r.random() < .5, initiator=r.choice(["user", "iris"]),
                        taint=r.choice(["none", "low", "strict"]))
        s = GateState(dial={c.domain: r.randint(0, 3)}, grant_match=(lambda a, b: "g") if r.random() < .5 else None)
        d = decide(c, x, s)
        seen.add((d.verdict, d.step))
    assert {(A, 7), (A, 8), (A, 6), (S, 5), (S, 2), (S, 3), (D, 1), (D, 8)} <= seen


# ------------------------------------------------------------------------------- protected paths
PROTECTED = [
    "iris.db", "IRIS.DB", "hub/iris.db", "hub\\iris.db", "C:\\Users\\user\\Documents\\IRIS\\hub\\iris.db",
    "hub\\.env", "hub/.env", "HUB\\.ENV", ".env", "hub/.env.local", "\\\\server\\share\\hub\\.env",
    "\\\\?\\C:\\IRIS\\hub\\.env", "//host/share/hub/.env", "hub/../hub/./.env", "hub\\x\\..\\iris.db",
    "hub/sub/../../hub/iris.db", "iris.db-wal", "iris.db-shm", "iris.db.", "iris.db::$DATA", "IRIS~1.DB",
    "hub//iris.db", "mcp.json", "hub/mcp.json", "hub/runtime/state.json", "hub\\runtime\\x", "runtime/",
    "hub/audit.db", "hub/autonomy_audit.sqlite", "hub/other.db", "hub/data/x",
    "type hub\\.env", "copy hub\\iris.db C:\\tmp", 'sqlite3 "hub/iris.db" ".dump"', "cat ./hub/.env >> x",
    "del  HUB\\IRIS.DB",
]
NOT_PROTECTED = ["notes.txt", "C:\\Users\\user\\Desktop\\a.docx", "hub/main.py", "environment.txt", "my.environment",
                 "denv", "runtimes.txt", "", "scratch/x.py"]


@pytest.mark.parametrize("p", PROTECTED)
def test_protected_path_variants_are_detected(p):
    assert is_protected_path(p), p
    c = build_call("file_read", {"path": p})
    assert c.always_confirm and not c.read_only
    assert decide(c, ctx(), GateState(dial={"observe": 3}, grant_match=GRANT)).verdict is not A
    assert decide(c, USER, GateState()).verdict is S


@pytest.mark.parametrize("p", [x for x in NOT_PROTECTED if x])
def test_ordinary_paths_are_not_protected(p):
    assert not is_protected_path(p), p


def test_protected_path_found_in_nested_and_command_args():
    for args in ({"command": "type hub\\.env"}, {"a": {"b": ["x", "hub/iris.db"]}}, {"hub/iris.db": 1},
                 {"cmd": "powershell Get-Content HUB\\.ENV"}):
        assert build_call("execute_command", args).always_confirm, args
    assert not build_call("file_read", {"path": "notes.txt"}).always_confirm


def test_protected_path_deep_nesting_fails_closed():
    deep: dict = {}
    cur = deep
    for _ in range(12):
        cur["k"] = {}
        cur = cur["k"]
    assert build_call("file_read", deep).always_confirm


def test_non_string_protected_inputs_do_not_crash():
    assert not is_protected_path(None) and not is_protected_path(5) and not is_protected_path(b"iris.db")
    assert not gate.touches_protected(None)


# ------------------------------------------------------------------------------- providers
@pytest.fixture
def clean_providers():
    gate._providers.clear()
    yield
    gate._providers.clear()


def test_register_provider_rejects_unknown_names_and_non_callables(clean_providers):
    with pytest.raises(ValueError):
        register_provider("risky_grant", lambda c, x: "g")
    with pytest.raises(TypeError):
        register_provider("grant", "nope")


def test_providers_are_read_on_every_state_build(temp_db, monkeypatch, clean_providers):
    monkeypatch.delenv("IRIS_AUTONOMY", raising=False)
    assert state_from_settings().grant_match is None and state_from_settings().fallback is False
    live = {"on": True}
    register_provider("grant", lambda c, x: "g1" if live["on"] else None)
    register_provider("breaker", lambda c, x: None)
    register_provider("budget", lambda c, x: None)
    register_provider("fallback", lambda: live["on"])
    st1 = state_from_settings()
    assert st1.grant_match and st1.breaker and st1.over_budget and st1.fallback is True
    live["on"] = False
    st2 = state_from_settings()
    assert st2.fallback is False and decide(call(), ctx(), st2).step == 8     # grant revoked: next call sees it
    register_provider("grant", None)
    assert state_from_settings().grant_match is None


def test_fallback_provider_that_raises_means_fallback_on(temp_db, monkeypatch, clean_providers):
    monkeypatch.delenv("IRIS_AUTONOMY", raising=False)

    def boom():
        raise RuntimeError("x")
    register_provider("fallback", boom)
    assert state_from_settings().fallback is True


def test_grant_provider_that_raises_is_no_match(temp_db, monkeypatch, clean_providers):
    monkeypatch.delenv("IRIS_AUTONOMY", raising=False)

    def boom(c, x):
        raise RuntimeError("x")
    register_provider("grant", boom)
    assert decide(call(), ctx(), state_from_settings()).step == 8


def test_budget_provider_that_raises_denies(temp_db, monkeypatch, clean_providers):
    monkeypatch.delenv("IRIS_AUTONOMY", raising=False)

    def boom(c, x):
        raise RuntimeError("x")
    register_provider("budget", boom)
    d = decide(call("observe", read_only=True), ctx(), state_from_settings())
    assert d.verdict is D and d.step == 9


def test_explicit_state_args_override_providers(temp_db, monkeypatch, clean_providers):
    monkeypatch.delenv("IRIS_AUTONOMY", raising=False)
    register_provider("fallback", lambda: True)
    assert state_from_settings(fallback=False).fallback is False


# ------------------------------------------------------------------------------- impure builders (fail closed)
def test_build_call_classifies_with_the_real_risk_tables():
    c = build_call("file_read", {"path": "a.txt"})
    assert c.domain == "observe" and c.read_only and c.risk == "none"
    c = build_call("execute_command", {"command": "del x", "target_device": "laptop"}, device="laptop")
    assert c.risk != "none" and c.domain in ("destructive", "outbound", "spend") and not c.read_only
    c = build_call("brand_new_tool", {})
    assert c.domain == "exec" and not c.read_only and not c.free_under_low


def test_build_call_unknown_risk_assessment_failure_is_destructive(monkeypatch):
    from hub.agent import risk

    def boom(*a, **k):
        raise RuntimeError("x")
    monkeypatch.setattr(risk, "assess", boom)
    assert build_call("file_read", {}).risk == "destructive"


def test_state_from_settings_reads_dial_and_pause(temp_db, monkeypatch):
    from hub import settings
    monkeypatch.delenv("IRIS_AUTONOMY", raising=False)
    assert state_from_settings().paused is False and state_from_settings().dial == {}
    settings.update({"autonomy_dial": '{"exec":"L3"}', "autonomy_paused": True})
    st = state_from_settings()
    assert st.paused and st.dial == {"exec": 3}
    monkeypatch.setenv("IRIS_AUTONOMY", "0")
    settings.update({"autonomy_paused": False})
    assert state_from_settings().paused is True


def test_build_call_sets_ac_hash_and_home_security():
    a = build_call("execute_command", {"command": "del x"})
    assert a.always_confirm and a.args_hash and len(a.args_hash) == 64
    assert a.args_hash == build_call("execute_command", {"command": "del x"}).args_hash
    assert a.args_hash != build_call("execute_command", {"command": "del  x"}).args_hash   # exact, not normalised
    assert a.args_hash != build_call("execute_command", {"command": "del x"}, device="laptop").args_hash
    h = build_call("home_unlock", {"door": "front"})
    assert h.domain == "home_security" and h.always_confirm
    assert build_call("file_read", {"path": "a.txt"}).always_confirm is False


def test_build_call_unknown_home_tool_is_home_security_and_unattended_denied():
    c = build_call("home_open_the_pod_bay_doors", {})
    assert c.domain == "home_security" and c.always_confirm
    assert decide(c, ctx(), GateState(dial={"home_security": 3}, grant_match=GRANT)).verdict is D
    assert decide(c, USER, GateState(grant_match=GRANT)).verdict is S


# ------------------------------------------------------------------------------- P01b: plan grant property
@PROP
@given(calls(), ctxs(), st.booleans(), st.booleans(), states())
def test_property_plan_grant_never_allows_ac_tainted_or_other_task(c, x, same_task, listed, s0):
    """Random plan + random call + random gate state: a plan grant can never be the reason an AC call, a tainted call,
    an unlisted call or a call from another task is ALLOWed (I0, I1)."""
    import dataclasses
    from hub.autonomy import grants
    c = dataclasses.replace(c, tool="t", args_hash="h1")
    steps = [{"tool": "t", "scope_kind": "exact", "scope": {"fingerprint": "h1" if listed else "h2"}}]

    def gm(call, ctx_):
        return "plan" if grants.plan_covers(steps, "T", "T" if same_task else "U", call, ctx_) is not None else None

    d = decide(c, x, dataclasses.replace(s0, grant_match=gm))
    if d.grant_id == "plan":
        assert d.verdict is A
        assert not _ac(c) and x.taint_level == "none" and same_task and listed
    if _ac(c) or x.taint_level != "none":
        assert d.grant_id != "plan"
