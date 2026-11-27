"""R2-02 Q1: deterministic capture classifier. Fixed clock, fake fallback; no model, no network."""
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import pytest

from hub.capture import parse as P

NY = ZoneInfo("America/New_York")
NOW = datetime(2026, 11, 23, 10, 0, tzinfo=NY)  # Monday

# (text, kind, due, title)  due: None | 'YYYY-MM-DD' (all day) | 'YYYY-MM-DDTHH:MM' (local wall clock)
CASES = [
    ("lab report due thu 5pm", "task", "2026-11-26T17:00", "lab report"),
    ("lab report due thursday at 5pm", "task", "2026-11-26T17:00", "lab report"),
    ("lab report due thurs 5:30pm", "task", "2026-11-26T17:30", "lab report"),
    ("submit essay by friday", "task", "2026-11-27", "submit essay"),
    ("submit essay by friday 11:59pm", "task", "2026-11-27T23:59", "submit essay"),
    ("buy milk tomorrow", "task", "2026-11-24", "buy milk"),
    ("buy milk tmrw", "task", "2026-11-24", "buy milk"),
    ("pay rent today", "task", "2026-11-23", "pay rent"),
    ("call mom tonight", "task", "2026-11-23T20:00", "call mom"),
    ("finish slides eod", "task", "2026-11-23T17:00", "finish slides"),
    ("finish slides end of day", "task", "2026-11-23T17:00", "finish slides"),
    ("email prof next week", "task", "2026-11-30", "email prof"),
    ("read chapter 4 next thursday", "task", "2026-12-03", "read chapter 4"),
    ("read chapter 4 next mon", "task", "2026-11-30", "read chapter 4"),
    ("renew passport dec 3", "task", "2026-12-03", "renew passport"),
    ("renew passport december 3rd", "task", "2026-12-03", "renew passport"),
    ("renew passport 3 dec", "task", "2026-12-03", "renew passport"),
    ("renew passport 12/3", "task", "2026-12-03", "renew passport"),
    ("renew passport 12/3/2027", "task", "2027-12-03", "renew passport"),
    ("renew passport 2026-12-03", "task", "2026-12-03", "renew passport"),
    ("book flights jan 5", "task", "2027-01-05", "book flights"),
    ("book flights nov 1", "task", "2027-11-01", "book flights"),
    ("send invoice in 3 days", "task", "2026-11-26", "send invoice"),
    ("send invoice in 2 weeks", "task", "2026-12-07", "send invoice"),
    ("check oven in 30 minutes", "task", "2026-11-23T10:30", "check oven"),
    ("check oven in 2 hours", "task", "2026-11-23T12:00", "check oven"),
    ("take out trash at 5", "task", "2026-11-23T17:00", "take out trash"),
    ("take out trash at 9am", "task", "2026-11-24T09:00", "take out trash"),
    ("pick up laundry 17:45", "task", "2026-11-23T17:45", "pick up laundry"),
    ("pick up laundry noon", "task", "2026-11-23T12:00", "pick up laundry"),
    ("need to study sunday", "task", "2026-11-29", "need to study"),
    ("write report mon", "task", "2026-11-30", "write report"),
    ("order textbook wed 3pm", "task", "2026-11-25T15:00", "order textbook"),
    ("turn in form sat", "task", "2026-11-28", "turn in form"),
    ("pay tuition fri at noon", "task", "2026-11-27T12:00", "pay tuition"),
    ("clean room tue 8 pm", "task", "2026-11-24T20:00", "clean room"),
    ("fix bike on the 28th", None, None, None),  # day-of-month alone is not parsed; must not crash
    ("lunch with Sam friday 12:30pm", "event", "2026-11-27T12:30", "lunch with Sam"),
    ("dentist appointment tue 2pm", "event", "2026-11-24T14:00", "dentist appointment"),
    ("team meeting tomorrow 3pm", "event", "2026-11-24T15:00", "team meeting"),
    ("standup wed 9:15am", "event", "2026-11-25T09:15", "standup"),
    ("coffee with Priya thu at 4", "event", "2026-11-26T16:00", "coffee with Priya"),
    ("interview dec 1 10am", "event", "2026-12-01T10:00", "interview"),
    ("office hours fri 1pm", "event", "2026-11-27T13:00", "office hours"),
    ("flight to Austin dec 20 6:40am", "event", "2026-12-20T06:40", "flight to Austin"),
    ("exam 2026-12-10 9am", "event", "2026-12-10T09:00", "exam"),
    ("dinner tonight 7pm", "event", "2026-11-23T19:00", "dinner"),
    ("event: movie night sat 8pm", "event", "2026-11-28T20:00", "movie night"),
    ("todo: laundry", "task", None, "laundry"),
    ("task - water plants", "task", None, "water plants"),
    ("remind me to call the bank friday", "task", "2026-11-27", "call the bank"),
    ("reminder: renew parking permit", "task", None, "renew parking permit"),
    ("note: wifi password is on the fridge", "note", None, "wifi password is on the fridge"),
    ("note: meeting friday went well", "note", "2026-11-27", None),
    ("great idea for the robotics project", "note", None, None),
    ("movie recommendation: Dune", "note", None, None),
    ("idea", "note", None, "idea"),
    ("remember the blue folder", "note", None, None),
    ("need to email advisor", "task", None, "need to email advisor"),
    ("must finish lab", "task", None, "must finish lab"),
    ("have to pay parking ticket", "task", None, "have to pay parking ticket"),
    ("buy batteries", "task", None, "buy batteries"),
    ("fix the printer", "task", None, "fix the printer"),
    ("study for calc quiz", "task", None, "study for calc quiz"),
    ("   buy   milk    tomorrow  ", "task", "2026-11-24", "buy milk"),
    ("BUY MILK TOMORROW", "task", "2026-11-24", "BUY MILK"),
    ("Buy milk, tomorrow.", "task", "2026-11-24", "Buy milk"),
    ("pay rent by dec 1", "task", "2026-12-01", "pay rent"),
    ("submit proposal friday 5 pm", "task", "2026-11-27T17:00", "submit proposal"),
    ("submit proposal fri @ 5pm", "task", "2026-11-27T17:00", "submit proposal"),
    ("finish lab by midnight", "task", "2026-11-24T00:00", "finish lab"),
    ("send email 9:00", "task", "2026-11-24T09:00", "send email"),
    ("send email 11:00", "task", "2026-11-23T11:00", "send email"),
    ("pay bill 10:00", "task", "2026-11-24T10:00", "pay bill"),  # exactly now is already past
    ("call dentist monday", "task", "2026-11-30", "call dentist"),
    ("clean garage this saturday", "task", "2026-11-28", "clean garage"),
    ("write thank you notes sun 10am", "task", "2026-11-29T10:00", "write thank you notes"),
    ("read paper in 1 week", "task", "2026-11-30", "read paper"),
    ("order cake 12/25", "task", "2026-12-25", "order cake"),
    ("order cake 1/2", "task", "2027-01-02", "order cake"),
    ("book room sept 9", "task", "2027-09-09", "book room"),
    ("fix bug may 4th", "task", "2027-05-04", "fix bug"),
]


@pytest.mark.parametrize("text,kind,due,title", CASES, ids=[c[0][:40] for c in CASES])
def test_phrasings(text, kind, due, title):
    r = P.parse(text, now=NOW, tz=NY)
    if kind is None:
        assert r["kind"] in P.KINDS  # only has to be safe
        return
    assert r["kind"] == kind, r
    if due is None:
        assert r["due"] is None, r
    elif "T" in due:
        assert r["due"][:16] == due and not r["all_day"], r
    else:
        assert r["due"] == due and r["all_day"], r
    if title is not None:
        assert r["title"] == title, r


def test_at_least_80_phrasings():
    assert len(CASES) >= 80


def test_shape_and_garbage_never_raises():
    for junk in ("", None, "   ", 12345, "a" * 5000, "\x00\x01", "12/45", "feb 31", "at 99", "99pm"):
        r = P.parse(junk, now=NOW, tz=NY)
        assert set(r) >= {"kind", "title", "due", "all_day", "has_attendees", "confidence", "source"}
        assert len(r["title"]) <= 1000 and r["kind"] in P.KINDS


def test_text_is_capped():
    assert len(P.parse("x" * 5000, now=NOW, tz=NY)["title"]) <= 300


def test_attendees_flagged():
    r = P.parse("lunch with bob@example.com friday 1pm", now=NOW, tz=NY)
    assert r["has_attendees"] and r["kind"] == "event"
    assert not P.parse("lunch friday 1pm", now=NOW, tz=NY)["has_attendees"]


def test_dst_spring_forward_keeps_wall_clock():
    # 2026-03-08 is the US spring-forward Sunday. Sat evening is EST (-5), Mon is EDT (-4).
    now = datetime(2026, 3, 6, 9, 0, tzinfo=NY)
    sat = P.parse("lab due sat 5pm", now=now, tz=NY)["due"]
    mon = P.parse("lab due mon 5pm", now=now, tz=NY)["due"]
    assert sat.endswith("T17:00:00-05:00"), sat
    assert mon.endswith("T17:00:00-04:00"), mon


def test_dst_fall_back_keeps_wall_clock():
    # 2026-11-01 fall back: Sat Oct 31 is EDT, Mon Nov 2 is EST.
    now = datetime(2026, 10, 29, 9, 0, tzinfo=NY)
    assert P.parse("lab due sat 5pm", now=now, tz=NY)["due"].endswith("T17:00:00-04:00")
    assert P.parse("lab due mon 5pm", now=now, tz=NY)["due"].endswith("T17:00:00-05:00")


def test_nonexistent_wall_time_moves_forward():
    now = datetime(2026, 3, 6, 9, 0, tzinfo=NY)
    r = P.parse("alarm test sun 2:30am", now=now, tz=NY)["due"]  # 02:30 does not exist on 2026-03-08
    assert r.startswith("2026-03-08T03:30:00") and r.endswith("-04:00"), r


def test_ambiguous_wall_time_takes_first():
    now = datetime(2026, 10, 29, 9, 0, tzinfo=NY)
    r = P.parse("alarm test sun 1:30am", now=now, tz=NY)["due"]  # 01:30 happens twice on 2026-11-01
    assert r.startswith("2026-11-01T01:30:00") and r.endswith("-04:00"), r


def test_in_hours_across_dst_is_a_real_duration():
    now = datetime(2026, 3, 8, 0, 30, tzinfo=NY)  # EST, 1.5 h before the gap
    r = datetime.fromisoformat(P.parse("check oven in 3 hours", now=now, tz=NY)["due"])
    assert (r.astimezone(timezone.utc) - now.astimezone(timezone.utc)).total_seconds() == 3 * 3600


def test_naive_now_is_treated_as_local():
    r = P.parse("buy milk tomorrow", now=datetime(2026, 11, 23, 10, 0), tz=NY)
    assert r["due"] == "2026-11-24"


class Fallback:
    def __init__(self, answer=None, boom=False):
        self.answer, self.boom, self.calls = answer, boom, []

    def __call__(self, text, now_iso):
        self.calls.append((text, now_iso))
        if self.boom:
            raise RuntimeError("model down")
        return self.answer


UNSURE = "the thing about the robotics club budget and the other stuff we discussed"


def test_fallback_only_when_unsure():
    fb = Fallback({"kind": "task", "title": "x", "due": None})
    P.parse("buy milk tomorrow", now=NOW, tz=NY, fallback=fb)  # confident
    P.parse("todo: x", now=NOW, tz=NY, fallback=fb)  # explicit prefix
    assert fb.calls == []
    r = P.parse(UNSURE, now=NOW, tz=NY, fallback=fb)
    assert len(fb.calls) == 1 and r["source"] == "model" and r["kind"] == "task"


def test_fallback_valid_event_with_due():
    fb = Fallback({"kind": "event", "title": "Robotics budget", "due": "2026-11-25T15:00:00-05:00"})
    r = P.parse(UNSURE, now=NOW, tz=NY, fallback=fb)
    assert r["kind"] == "event" and r["due"].startswith("2026-11-25T15:00") and r["title"] == "Robotics budget"


def test_fallback_event_without_due_becomes_task():
    r = P.parse(UNSURE, now=NOW, tz=NY, fallback=Fallback({"kind": "event", "title": "t", "due": None}))
    assert r["kind"] == "task"


@pytest.mark.parametrize("bad", [None, "task", [], {"kind": "delete", "title": "t"}, {"kind": "task"},
                                 {"kind": "task", "title": "  "}, {"kind": "task", "title": "t" * 400},
                                 {"kind": "task", "title": "t", "due": "next tuesday-ish"}])
def test_fallback_off_schema_is_ignored(bad):
    r = P.parse(UNSURE, now=NOW, tz=NY, fallback=Fallback(bad))
    assert r["source"] == "rules+model-refused" and r["kind"] == "note" and r["title"] == UNSURE


def test_fallback_exception_keeps_rules_result():
    r = P.parse(UNSURE, now=NOW, tz=NY, fallback=Fallback(boom=True))
    assert r["source"] == "rules" and r["kind"] == "note"
