import asyncio
from datetime import datetime

import pytest

from hub.proactive.policy import PolicyEngine, PolicySettings, fallback_decide

pytestmark = pytest.mark.asyncio


class Clock:
    def __init__(self, hour=12):
        self.t = datetime(2026, 11, 17, hour, 0, 0).timestamp()

    def __call__(self):
        return self.t

    def advance(self, s):
        self.t += s


def sig(kind="system", severity="warn", key="cpu_high", title="CPU is pegged", detail="95%"):
    return {"kind": kind, "severity": severity, "key": key, "title": title, "detail": detail, "data": {}}


class Rig:
    def __init__(self, decide=None, settings=None, hour=12, **kw):
        self.clock = Clock(hour)
        self.cards, self.tasks, self.logged = [], [], []
        self.decide_calls = []
        self._decide = decide

        async def publish(card):
            self.cards.append(card)

        async def run_task(goal, **k):
            self.tasks.append((goal, k))

        async def decide_fn(signals, ctx):
            self.decide_calls.append((signals, ctx))
            return self._decide(signals, ctx) if callable(self._decide) else self._decide

        n = iter(range(10_000))
        self.engine = PolicyEngine(
            decide_fn if decide is not None else None, publish, run_task,
            settings or PolicySettings(), clock=self.clock, id_fn=lambda: f"c{next(n)}",
            decision_log=lambda e: self.logged.append(e), **kw)

    async def push(self, *signals):
        for s in signals:
            self.engine.submit(s)
        return await self.engine.flush()


def notify(title="T", body="B", reason="because"):
    return {"action": "notify", "title": title, "body": body, "reason": reason}


async def test_notify_emits_contract_card():
    r = Rig(notify())
    entry = await r.push(sig())
    card = r.cards[0]
    assert set(card) == {"id", "ts", "level", "title", "body", "reason", "actions"}
    assert card["level"] == "warn" and card["actions"] == [{"id": "dismiss", "label": "Dismiss"}]
    assert entry["outcome"] == "emitted" and entry["reason"] == "because"
    assert r.logged == [entry]


async def test_info_signal_gets_info_level():
    r = Rig(notify())
    await r.push(sig(severity="info"))
    assert r.cards[0]["level"] == "info"


async def test_suggest_has_accept_and_runs_goal_on_accept():
    r = Rig({"action": "suggest", "title": "Start standup prep?", "body": "b", "reason": "9am routine",
             "goal": "open the standup doc"})
    await r.push(sig(kind="routine", severity="info"))
    card = r.cards[0]
    assert card["level"] == "suggest" and [a["id"] for a in card["actions"]] == ["accept", "dismiss"]
    assert await r.engine.handle_action(card["id"], "accept") is True
    assert r.tasks[0][0] == "open the standup doc"
    assert await r.engine.handle_action(card["id"], "accept") is False  # one-shot


async def test_dismiss_action_does_nothing():
    r = Rig({"action": "suggest", "title": "x", "body": "", "reason": "r", "goal": "g"})
    await r.push(sig())
    assert await r.engine.handle_action(r.cards[0]["id"], "dismiss") is False
    assert r.tasks == []


async def test_ignore_and_remember_emit_no_card():
    r = Rig({"action": "ignore", "title": "", "body": "", "reason": "noise"})
    e = await r.push(sig())
    assert r.cards == [] and e["outcome"] == "ignored"
    remembered = []
    r2 = Rig({"action": "remember", "title": "t", "body": "", "reason": "fyi"},
             remember_fn=lambda x: remembered.append(x))
    e = await r2.push(sig())
    assert r2.cards == [] and e["outcome"] == "remembered" and len(remembered) == 1


async def test_act_routes_through_run_task_and_announces():
    r = Rig({"action": "act", "title": "Clean temp files", "body": "b", "reason": "disk low",
             "goal": "clear the temp directory"})
    e = await r.push(sig())
    assert r.tasks == [("clear the temp directory", {
        "reason": "disk low", "source": "proactive", "autonomous": True, "untrusted": False})]
    assert r.cards[0]["level"] == "info" and "Working on it" in r.cards[0]["title"]
    assert e["outcome"] == "started"


@pytest.mark.parametrize("goal", [
    "send an email to my boss", "post this on twitter", "buy more storage", "pay the invoice",
    "delete the old logs", "Reply to the message",
])
async def test_risky_act_downgraded_to_suggest(goal):
    r = Rig({"action": "act", "title": "t", "body": "", "reason": "r", "goal": goal})
    await r.push(sig())
    assert r.tasks == []
    assert r.cards[0]["level"] == "suggest"


async def test_declared_risk_downgrades_act():
    r = Rig({"action": "act", "title": "t", "body": "", "reason": "r", "goal": "tidy up", "risk": "destructive"})
    await r.push(sig())
    assert r.tasks == [] and r.cards[0]["level"] == "suggest"


async def test_act_without_goal_falls_back():
    r = Rig({"action": "act", "title": "t", "body": "", "reason": "r"})
    await r.push(sig())
    assert r.tasks == [] and r.cards[0]["level"] == "warn"  # fallback notify


async def test_act_hourly_limit_downgrades():
    r = Rig({"action": "act", "title": "t", "body": "", "reason": "r", "goal": "tidy the downloads folder"},
            settings=PolicySettings(max_acts_per_hour=2, kind_cooldown_s=0, dedupe_window_s=0))
    for _ in range(3):
        await r.push(sig())
        r.clock.advance(10)
    assert len(r.tasks) == 2
    assert r.cards[-1]["level"] == "suggest"


async def test_run_task_failure_is_logged_not_raised():
    r = Rig({"action": "act", "title": "t", "body": "", "reason": "r", "goal": "tidy up"})

    async def boom(goal, **k):
        raise RuntimeError("x")

    r.engine._run_task = boom
    e = await r.push(sig())
    assert e["outcome"] == "failed"


async def test_quiet_mode_drops_everything_without_calling_model():
    r = Rig(notify(), settings=PolicySettings(quiet=True))
    e = await r.push(sig(severity="critical"))
    assert r.cards == [] and r.decide_calls == [] and "quiet" in e["reason"]
    r.engine.settings.quiet = False  # settings are read live
    await r.push(sig(severity="critical"))
    assert len(r.cards) == 1


async def test_quiet_hours_block_noncritical_allow_critical_and_wrap():
    st = PolicySettings(quiet_hours=(22, 7), kind_cooldown_s=0, dedupe_window_s=0)
    r = Rig(notify(), settings=st, hour=23)
    e = await r.push(sig(severity="warn"))
    assert r.cards == [] and "quiet hours" in e["reason"]
    await r.push(sig(severity="critical"))
    assert len(r.cards) == 1
    r2 = Rig(notify(), settings=PolicySettings(quiet_hours=(22, 7)), hour=3)
    await r2.push(sig())
    assert r2.cards == []
    r3 = Rig(notify(), settings=PolicySettings(quiet_hours=(22, 7)), hour=12)
    await r3.push(sig())
    assert len(r3.cards) == 1


async def test_quiet_hours_same_day_range():
    r = Rig(notify(), settings=PolicySettings(quiet_hours=(13, 15)), hour=14)
    await r.push(sig())
    assert r.cards == []


async def test_rate_limit_per_hour_and_recovery():
    st = PolicySettings(max_cards_per_hour=3, kind_cooldown_s=0, dedupe_window_s=0)
    seq = iter(range(100))
    r = Rig(lambda s, c: notify(title=f"t{next(seq)}"), settings=st)
    for _ in range(5):
        await r.push(sig())
        r.clock.advance(60)
    assert len(r.cards) == 3
    assert any("rate limit" in d["reason"] for d in r.engine.decisions)
    r.clock.advance(3600)
    await r.push(sig())
    assert len(r.cards) == 4


async def test_kind_cooldown_per_kind_and_severity():
    st = PolicySettings(kind_cooldown_s=300, dedupe_window_s=0)
    seq = iter(range(100))
    r = Rig(lambda s, c: notify(title=f"t{next(seq)}"), settings=st)
    await r.push(sig())
    r.clock.advance(100)
    await r.push(sig())  # same kind+severity inside cooldown
    assert len(r.cards) == 1
    await r.push(sig(severity="critical"))  # different severity: allowed
    assert len(r.cards) == 2
    await r.push(sig(kind="calendar", severity="warn"))  # different kind: allowed
    assert len(r.cards) == 3
    r.clock.advance(400)
    await r.push(sig())
    assert len(r.cards) == 4


async def test_dedupe_identical_cards():
    st = PolicySettings(kind_cooldown_s=0, dedupe_window_s=1000)
    r = Rig(notify(), settings=st)
    await r.push(sig())
    r.clock.advance(10)
    e = await r.push(sig())
    assert len(r.cards) == 1 and "duplicate" in e["reason"]
    r.clock.advance(2000)
    await r.push(sig())
    assert len(r.cards) == 2


async def test_decide_exception_uses_fallback():
    def bad(s, c):
        raise RuntimeError("model down")

    r = Rig(bad)
    e = await r.push(sig(severity="critical", title="Ollama is not responding"))
    assert r.cards[0]["title"] == "Ollama is not responding"
    assert "fallback" in e["reason"]


async def test_decide_non_json_reply_falls_back_without_a_traceback(caplog):
    import json

    def bad(s, c):
        json.loads("not json at all")

    r = Rig(bad)
    with caplog.at_level("WARNING", logger="iris.proactive.policy"):
        e = await r.push(sig(severity="critical", title="Ollama is not responding"))
    assert "fallback" in e["reason"]
    assert r.cards[0]["title"] == "Ollama is not responding"
    assert not any(rec.exc_info for rec in caplog.records), "a non-JSON model reply must not log a traceback"
    assert any("non-JSON" in rec.getMessage() for rec in caplog.records)


@pytest.mark.parametrize("bad", [None, "ignore", {"action": "explode"}, {"action": "notify"},
                                 {"action": "notify", "title": 5, "body": None}])
async def test_invalid_decisions_use_fallback(bad):
    r = Rig(bad if bad is not None else {"action": None})
    await r.push(sig())
    assert len(r.cards) == 1


async def test_decide_timeout_falls_back():
    st = PolicySettings(decide_timeout_s=0.05)
    r = Rig(None, settings=st)

    async def slow(signals, ctx):
        await asyncio.sleep(5)

    r.engine._decide = slow
    await r.push(sig())
    assert len(r.cards) == 1


async def test_no_decide_fn_uses_fallback():
    r = Rig(None)
    await r.push(sig())
    assert r.cards[0]["level"] == "warn"


async def test_card_fields_are_trimmed():
    r = Rig({"action": "notify", "title": "x" * 1000, "body": "y\n\n" * 1000, "reason": "z" * 1000})
    await r.push(sig())
    c = r.cards[0]
    assert len(c["title"]) <= 120 and len(c["body"]) <= 500 and len(c["reason"]) <= 300
    assert "\n" not in c["body"]


async def test_context_passed_to_decide():
    r = Rig(notify(), context_fn=lambda: {"device": "on desktop: VS Code"})
    await r.push(sig())
    assert r.decide_calls[0][1] == {"device": "on desktop: VS Code"}


async def test_context_fn_failure_tolerated():
    def bad():
        raise RuntimeError("x")

    r = Rig(notify(), context_fn=bad)
    await r.push(sig())
    assert len(r.cards) == 1


async def test_publish_failure_logged():
    r = Rig(notify())

    async def bad(card):
        raise RuntimeError("ws closed")

    r.engine._publish_card = bad
    e = await r.push(sig())
    assert e["outcome"] == "failed"


async def test_debounce_batches_signals_into_one_decision():
    sleeps = []
    gate = asyncio.Event()

    async def fake_sleep(s):
        sleeps.append(s)
        await gate.wait()

    r = Rig(notify(), sleep=fake_sleep)
    r.engine.submit(sig(key="a"))
    r.engine.submit(sig(key="b"))
    r.engine.submit(sig(key="c"))
    await asyncio.sleep(0)
    assert r.decide_calls == []
    gate.set()
    await r.engine._timer
    assert len(r.decide_calls) == 1 and len(r.decide_calls[0][0]) == 3
    assert sleeps == [5.0]


async def test_close_cancels_timer():
    async def forever(s):
        await asyncio.Event().wait()

    r = Rig(notify(), sleep=forever)
    r.engine.submit(sig())
    await asyncio.sleep(0)
    await r.engine.close()
    assert r.cards == []


async def test_empty_flush_and_bad_submit():
    r = Rig(notify())
    r.engine.submit("junk")
    assert await r.engine.flush() is None


async def test_decision_history_records_everything():
    r = Rig(notify(), settings=PolicySettings(quiet=True))
    await r.push(sig())
    assert len(r.engine.decisions) == 1 and r.engine.decisions[0]["signals"] == ["cpu_high"]


async def test_fallback_decide_mapping():
    assert fallback_decide([sig(severity="critical")])["action"] == "notify"
    assert fallback_decide([sig(severity="warn")])["action"] == "notify"
    assert fallback_decide([sig(severity="info")])["action"] == "remember"
    assert fallback_decide([sig(kind="routine", severity="info")])["action"] == "suggest"
    mixed = fallback_decide([sig(severity="info", title="low"), sig(severity="critical", title="HIGH")])
    assert mixed["title"] == "HIGH"


async def test_settings_from_dict():
    s = PolicySettings.from_dict({"quiet_hours": [22, 7], "max_cards_per_hour": 2, "junk": 1})
    assert s.quiet_hours == (22, 7) and s.max_cards_per_hour == 2


@pytest.mark.parametrize("kind", ["email", "calendar"])
async def test_act_from_third_party_signal_never_auto_runs(kind):
    # Benign-sounding goal (passes the keyword denylist) but derived from
    # attacker-controllable content: must fail closed to a suggestion.
    r = Rig({"action": "act", "title": "Handle it", "body": "b", "reason": "email asked",
             "goal": "open the quarterly report folder"})
    e = await r.push(sig(kind=kind, severity="info", key=f"{kind}.new"))
    assert r.tasks == []
    assert r.cards[0]["level"] == "suggest"
    assert any(a["id"] == "accept" for a in r.cards[0]["actions"])
    assert "third-party" in e["reason"]


async def test_untrusted_flag_survives_user_accept():
    r = Rig({"action": "act", "title": "Handle it", "body": "b", "reason": "email asked",
             "goal": "open the quarterly report folder"})
    await r.push(sig(kind="email", severity="info", key="email.new"))
    assert await r.engine.handle_action(r.cards[0]["id"], "accept") is True
    goal, kw = r.tasks[0]
    assert kw["untrusted"] is True and kw["autonomous"] is False
