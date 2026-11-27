"""NF-09 alarms (hub side): storage, calendar-relative recompute, DST, tools, scheduler hook.

Fake calendar provider, temp DB (conftest never lets tests touch the real one), no clocks or network.
"""
import json
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from hub import alarms, events, scheduler

CHI = ZoneInfo("America/Chicago")


@pytest.fixture(autouse=True)
def _env(temp_db, monkeypatch):
    monkeypatch.setattr(alarms, "TZ", CHI)
    alarms.set_event_provider(None)
    yield
    alarms.set_event_provider(None)


def local(y, mo, d, h, mi=0):
    return datetime(y, mo, d, h, mi, tzinfo=CHI)


def utc(dt):
    return dt.astimezone(timezone.utc)


class Cal:
    def __init__(self, evs):
        self.evs = list(evs)

    def __call__(self, start, end):
        return [dict(e) for e in self.evs]


# ------------------------------------------------------------------ absolute alarms

def test_set_list_cancel_roundtrip():
    now = utc(local(2026, 11, 20, 20))
    r = alarms.add(label="wake", when="07:00", device="laptop", now=now)
    assert r["ok"] and r["fire_local"].startswith("2026-11-21 07:00")
    assert [a["id"] for a in alarms.list_alarms()] == [r["id"]]
    assert alarms.cancel(r["id"])["ok"]
    assert alarms.list_alarms() == []
    assert not alarms.cancel(r["id"])["ok"]


def test_validation():
    assert not alarms.add(label="x", when="", now=utc(local(2026, 11, 20, 9)))["ok"]
    assert not alarms.add(label="x", when="banana", now=utc(local(2026, 11, 20, 9)))["ok"]
    assert not alarms.add(label="x", when="07:00", repeat="fortnightly", now=utc(local(2026, 11, 20, 9)))["ok"]
    assert not alarms.add(label="x", event="class", day="tomorrow")["ok"]  # no calendar connected


def test_due_alarm_fires_once_and_is_marked_fired():
    now = utc(local(2026, 11, 20, 6))
    r = alarms.add(label="wake", when="07:00", now=now)
    assert alarms.claim_due(utc(local(2026, 11, 20, 6, 59))) == []
    due = alarms.claim_due(utc(local(2026, 11, 20, 7, 0)))
    assert [d["id"] for d in due] == [r["id"]]
    assert alarms.claim_due(utc(local(2026, 11, 20, 7, 5))) == []
    assert alarms.list_alarms() == []


def test_snooze_and_dismiss():
    r = alarms.add(label="wake", when="07:00", now=utc(local(2026, 11, 20, 6)))
    alarms.claim_due(utc(local(2026, 11, 20, 7)))
    s = alarms.snooze(r["id"], minutes=9, now=utc(local(2026, 11, 20, 7, 1)))
    assert s["ok"] and s["fire_local"].endswith("07:10")
    assert alarms.claim_due(utc(local(2026, 11, 20, 7, 10)))[0]["id"] == r["id"]
    assert alarms.dismiss(r["id"])["ok"]
    assert alarms.list_alarms() == []


# ------------------------------------------------------------------ DST

def test_daily_repeat_keeps_wall_clock_across_spring_forward():
    # US DST starts 2027-03-14 02:00 local. A 07:00 daily alarm must stay 07:00 local, not drift to 08:00.
    r = alarms.add(label="wake", when="07:00", repeat="daily", now=utc(local(2027, 3, 12, 20)))
    assert r["fire_local"].startswith("2027-03-13 07:00")
    alarms.claim_due(utc(local(2027, 3, 13, 7, 0)))
    nxt = alarms.list_alarms()[0]
    fire = datetime.fromisoformat(nxt["fire_at"]).astimezone(CHI)
    assert (fire.year, fire.month, fire.day, fire.hour, fire.minute) == (2027, 3, 14, 7, 0)
    alarms.claim_due(utc(local(2027, 3, 14, 7, 0)))
    fire2 = datetime.fromisoformat(alarms.list_alarms()[0]["fire_at"]).astimezone(CHI)
    assert (fire2.day, fire2.hour) == (15, 7)


def test_daily_repeat_keeps_wall_clock_across_fall_back():
    r = alarms.add(label="wake", when="07:00", repeat="daily", now=utc(local(2026, 10, 31, 20)))
    alarms.claim_due(utc(local(2026, 11, 1, 7, 0)))  # 2026-11-01 is the fall-back day
    fire = datetime.fromisoformat(alarms.list_alarms()[0]["fire_at"]).astimezone(CHI)
    assert (fire.day, fire.hour, fire.minute) == (2, 7, 0)
    assert r["ok"]


# ------------------------------------------------------------------ calendar-relative

def test_calendar_relative_alarm_45_minutes_before_first_class_tomorrow():
    cal = Cal([
        {"id": "e2", "title": "Chem lab", "start": local(2026, 11, 21, 13).isoformat()},
        {"id": "e1", "title": "Calc II", "start": local(2026, 11, 21, 9, 30).isoformat()},
    ])
    alarms.set_event_provider(cal)
    r = alarms.add(label="class", event="first", day="tomorrow", minutes_before=45, now=utc(local(2026, 11, 20, 21)))
    assert r["ok"] and r["fire_local"].startswith("2026-11-21 08:45")
    assert r["event_title"] == "Calc II"


def test_event_moved_recomputes_and_posts_a_card():
    cal = Cal([{"id": "e1", "title": "Calc II", "start": local(2026, 11, 21, 9, 30).isoformat()}])
    alarms.set_event_provider(cal)
    now = utc(local(2026, 11, 20, 21))
    r = alarms.add(label="class", event="first", day="tomorrow", minutes_before=45, now=now)
    cal.evs[0]["start"] = local(2026, 11, 21, 11).isoformat()
    sub = events.subscribe(["signals"])
    changes = alarms.recompute(now)
    assert changes == [{"id": r["id"], "kind": "moved"}]
    fire = datetime.fromisoformat(alarms.list_alarms()[0]["fire_at"]).astimezone(CHI)
    assert (fire.hour, fire.minute) == (10, 15)
    topic, payload = sub.queue.get_nowait()
    assert payload["type"] == "alarm_card" and payload["kind"] == "moved" and "Calc II" in payload["text"]
    events.unsubscribe(sub)
    assert alarms.recompute(now) == []  # idempotent


def test_event_cancelled_keeps_alarm_and_says_so():
    cal = Cal([{"id": "e1", "title": "Calc II", "start": local(2026, 11, 21, 9, 30).isoformat()}])
    alarms.set_event_provider(cal)
    now = utc(local(2026, 11, 20, 21))
    r = alarms.add(label="class", event="first", day="tomorrow", minutes_before=45, now=now)
    cal.evs.clear()
    changes = alarms.recompute(now)
    assert changes == [{"id": r["id"], "kind": "event_cancelled"}]
    a = alarms.list_alarms()[0]
    assert a["event_state"] == "cancelled"
    assert datetime.fromisoformat(a["fire_at"]).astimezone(CHI).hour == 8  # still rings; owner decides
    assert alarms.recompute(now) == []  # told once, not every tick


def test_calendar_failure_leaves_alarms_untouched():
    cal = Cal([{"id": "e1", "title": "Calc II", "start": local(2026, 11, 21, 9, 30).isoformat()}])
    alarms.set_event_provider(cal)
    now = utc(local(2026, 11, 20, 21))
    alarms.add(label="class", event="first", day="tomorrow", minutes_before=45, now=now)

    def boom(start, end):
        raise RuntimeError("calendar offline")

    alarms.set_event_provider(boom)
    assert alarms.recompute(now) == []
    assert alarms.list_alarms()[0]["event_state"] == "ok"


# ------------------------------------------------------------------ tick + signals + tools + scheduler

def test_tick_publishes_ring_signal_for_the_chosen_device():
    sub = events.subscribe(["signals"])
    alarms.add(label="wake", when="07:00", device="laptop", now=utc(local(2026, 11, 20, 6)))
    while not sub.queue.empty():
        sub.queue.get_nowait()  # drop the sync message from add()
    fired = alarms.tick(utc(local(2026, 11, 20, 7, 0, )))
    assert len(fired) == 1
    _, payload = sub.queue.get_nowait()
    assert payload["type"] == "alarm" and payload["device"] == "laptop" and payload["label"] == "wake"
    events.unsubscribe(sub)


def test_changes_publish_a_full_sync_for_client_local_copies():
    sub = events.subscribe(["signals"])
    r = alarms.add(label="wake", when="07:00", now=utc(local(2026, 11, 20, 6)))
    _, payload = sub.queue.get_nowait()
    assert payload["type"] == "alarm_sync" and [a["id"] for a in payload["alarms"]] == [r["id"]]
    events.unsubscribe(sub)


def test_tools_dispatch_through_registry():
    from hub.tools import registry

    names = {t["function"]["name"] for t in registry.TOOL_DEFINITIONS}
    assert {"alarm_set", "alarm_list", "alarm_cancel"} <= names
    out = json.loads(registry.dispatch("alarm_set", {"when": "in 2 hours", "label": "nap"}))
    assert out["ok"]
    listed = json.loads(registry.dispatch("alarm_list", {}))
    assert listed["alarms"][0]["label"] == "nap"
    assert json.loads(registry.dispatch("alarm_cancel", {"id": out["id"]}))["ok"]


def test_scheduler_tick_hook_runs_alarm_tick_and_swallows_errors(monkeypatch):
    calls = []
    monkeypatch.setattr(alarms, "tick", lambda now=None: calls.append(now) or [])
    scheduler._tick_alarms()
    assert len(calls) == 1

    def boom(now=None):
        raise RuntimeError("x")

    monkeypatch.setattr(alarms, "tick", boom)
    scheduler._tick_alarms()  # must not raise
