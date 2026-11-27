"""Q1 delivery: severity aliases, per-key cooldown, feedback sink, speech/toast delivery,
unattended notify without an approval card (fail-closed otherwise)."""
import pytest

from hub import events, settings
from hub.agent import risk
from hub.proactive import engine as pe
from hub.proactive import feedback
from hub.proactive.clock import FakeClock
from hub.proactive.policy import PolicyEngine, PolicySettings, fallback_decide, normalize_severity
from hub.proactive.plays import store

pytestmark = pytest.mark.asyncio


def sig(kind="calendar", severity="high", key="cal:e1:x:15", title="Design review in 3 min"):
    return {"kind": kind, "severity": severity, "key": key, "title": title, "detail": "Room 4", "data": {}}


def test_urgency_labels_map_to_severity():
    assert normalize_severity("high") == "warn"
    assert normalize_severity("medium") == "info" and normalize_severity("low") == "info"
    assert normalize_severity("critical") == "critical" and normalize_severity("nonsense") == "info"
    d = fallback_decide([sig()])
    assert d["action"] == "notify"           # a `high` meeting signal is no longer treated as info


async def test_high_meeting_signal_renders_as_warn_card():
    cards = []

    async def pub(c):
        cards.append(c)

    async def run(*a, **k):
        pass

    eng = PolicyEngine(None, pub, run, PolicySettings(), id_fn=lambda: "id1")
    eng.submit(sig())
    await eng.flush()
    assert cards[0]["level"] == "warn"


async def test_cooldown_no_longer_cross_suppresses_unrelated_items():
    cards = []

    async def pub(c):
        cards.append(c)

    async def run(*a, **k):
        pass

    n = iter(range(100))
    eng = PolicyEngine(None, pub, run, PolicySettings(kind_cooldown_s=300), id_fn=lambda: str(next(n)))
    eng.submit(sig(key="cal:e1:x:15", title="Class A in 3 min"))
    await eng.flush()
    eng.submit(sig(key="cal:e2:y:15", title="Class B in 4 min"))
    await eng.flush()
    assert len(cards) == 2
    eng.submit(sig(key="cal:e1:x:15", title="Class A in 3 min again"))
    await eng.flush()
    assert len(cards) == 2                    # the same item is still cooled down


async def test_feedback_rows_written_and_snooze_clamped(temp_db):
    clock = FakeClock("2026-11-19T08:00:00")
    card = {"id": "n1", "play": "morning", "key": "2026-11-19", "title": "t"}
    row = feedback.record("n1", "snooze", until=clock.time() + 10 ** 9, card=card, clock=clock)
    assert row["play"] == "morning" and row["until"] <= clock.time() + 7 * 86400 + 1
    feedback.record("n1", "dismiss", card=card, clock=clock)
    assert feedback.counts("morning") == {"snooze": 1, "dismiss": 1}
    assert feedback.due_snoozes(clock) == []
    clock.advance(days=8)
    due = feedback.due_snoozes(clock)
    assert len(due) == 1 and due[0]["card"]["title"] == "t"
    assert feedback.due_snoozes(clock) == []


async def test_runtime_handle_feedback_learns_from_known_card(temp_db):
    rt = pe.ProactiveRuntime(decide_fn=None)
    card = {"id": "c9", "play": "premeeting", "key": "k", "title": "x", "level": "info", "actions": []}
    await rt.publish_card(card)
    row = rt.handle_feedback({"type": "nudge_feedback", "nudge_id": "c9", "verdict": "less"})
    assert row and row["play"] == "premeeting"
    assert store.get_stats("premeeting")["less"] == 1
    assert rt.handle_feedback({"nudge_id": 5, "verdict": "less"}) is None
    assert rt.handle_feedback({"nudge_id": "c9", "verdict": "bogus"}) is None


async def test_speak_and_toast_delivery(temp_db, monkeypatch):
    settings.update({"proactive_toast": True})
    rt = pe.ProactiveRuntime(decide_fn=None)
    spoken, toasts = [], []

    async def fake_speak(text):
        spoken.append(text)
        return True

    monkeypatch.setattr(rt, "speak", fake_speak)
    from hub.tools import notifications
    monkeypatch.setattr(notifications, "send_notification", lambda t, m: toasts.append((t, m)) or {"ok": True})
    from hub import server
    monkeypatch.setattr(server, "_connected_clients", set())     # nobody connected: OS toast on the hub
    await rt.publish_card({"id": "a", "title": "Battery low", "body": "12 percent", "toast": True,
                           "speak": True, "speech": "Battery is low", "level": "warn", "actions": []})
    assert spoken == ["Battery is low"] and toasts == [("Battery low", "12 percent")]
    await rt.publish_card({"id": "b", "title": "FYI", "level": "info", "actions": []})
    assert len(spoken) == 1 and len(toasts) == 1                  # plain cards neither speak nor toast


async def test_read_action_speaks_stored_text_without_a_model(temp_db, monkeypatch):
    rt = pe.ProactiveRuntime(decide_fn=None)
    said = []

    async def fake_speak(text):
        said.append(text)
        return True

    monkeypatch.setattr(rt, "speak", fake_speak)
    await rt.publish_card({"id": "m1", "title": "Good morning", "speech": "Good morning. Lab at 9.",
                           "level": "info", "actions": []})
    assert await pe.handle_action("m1", "read", rt) is True
    assert said == ["Good morning. Lab at 9."]
    assert await pe.handle_action("unknown", "read", rt) is False


async def test_new_settings_keys_and_json_validation(temp_db):
    conf = settings.get_all()
    assert conf["quiet_hours"] == "23:00-07:30" and conf["proactive_interrupts_per_day"] == 4
    assert conf["plays_enabled"] is True and conf["premeeting_lead_min"] == 20
    settings.update({"places": '[{"name":"Lab","match":"sci","travel_min":8}]'})
    with pytest.raises(ValueError):
        settings.update({"places": "not json"})
    with pytest.raises(ValueError):
        settings.update({"repos_watch": '{"a":1}'})


# ---- unattended notify
def test_notify_is_safe_unattended_but_nothing_else_widened():
    assert risk.extra_gate("notify", {"message": "hi"}, autonomous=True, tainted=False,
                           allow_autonomous_exec=False) is None
    # taint still wins: third-party text in context never gets a free notify under the strict level
    assert risk.extra_gate("notify", {"message": "hi"}, autonomous=True, tainted=True,
                           allow_autonomous_exec=False)
    for tool in ("timer_set", "memory_write", "execute_command", "run_python", "schedule", "brand_new_tool"):
        assert risk.extra_gate(tool, {}, autonomous=True, tainted=False, allow_autonomous_exec=False), tool


async def test_unattended_notify_runs_without_an_approval_card(monkeypatch):
    from hub.agent import runner
    from tests.test_autonomous_risk import _confirmer, _res, _script

    _script(monkeypatch, [_res(tool_calls=[{"name": "notify", "arguments": {"title": "t", "message": "m"}}]),
                          _res("done")])
    from hub.tools import notifications
    sent = []
    monkeypatch.setattr(notifications, "send_notification", lambda t, m: sent.append(m) or {"ok": True})
    c = _confirmer(False)
    await runner.run_task("tell me", runner.TaskContext(confirmer=c, require_tool=False, learn=False),
                          autonomous=True)
    assert c.seen == [] and sent == ["m"]
