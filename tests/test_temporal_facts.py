"""R3-06 time-scoped facts: scope phrases -> expires_at, expired user facts -> archive, old rows untouched."""
import shutil
import sqlite3
from datetime import datetime, timedelta, timezone

import pytest

from hub import memory
from hub import memory_quality as mq

# Frozen clock: Wednesday 2026-11-18 10:00 UTC.
NOW = datetime(2026, 11, 18, 10, 0, tzinfo=timezone.utc)


def eod(y, m, d):
    return datetime(y, m, d, 23, 59, 59, tzinfo=timezone.utc)


POSITIVE = [
    ("I'm in Austin this week", eod(2026, 11, 22)),
    ("I am at my parents' house this week", eod(2026, 11, 22)),
    ("This week I'm working from the library", eod(2026, 11, 22)),
    ("I'm traveling for work this week.", eod(2026, 11, 22)),
    ("I've got a cold this week", eod(2026, 11, 22)),
    ("I'm busy this weekend", eod(2026, 11, 22)),
    ("I'm at the lake house this weekend", eod(2026, 11, 22)),
    ("This weekend I'm visiting my sister", eod(2026, 11, 22)),
    ("I'm on vacation this month", eod(2026, 11, 30)),
    ("I'm dieting this month", eod(2026, 11, 30)),
    ("This month I'm living in Boston", eod(2026, 11, 30)),
    ("I'm taking organic chemistry this semester", eod(2026, 12, 15)),
    ("I'm working at the lab this semester", eod(2026, 12, 15)),
    ("This semester I'm commuting by bus", eod(2026, 12, 15)),
    ("I'm in Austin until Friday", eod(2026, 11, 20)),
    ("I'm staying at a hotel until Friday", eod(2026, 11, 20)),
    ("I'm out of town till Friday", eod(2026, 11, 20)),
    ("I am away until Monday", eod(2026, 11, 23)),
    ("I'm off work until Monday", eod(2026, 11, 23)),
    ("I'm sick until Thursday", eod(2026, 11, 19)),
    ("I'm in Chicago until Sunday", eod(2026, 11, 22)),
    ("I'm at a conference through Saturday", eod(2026, 11, 21)),
    ("I'm vegetarian until Wednesday", eod(2026, 11, 18)),
    ("I'm on a trip until Tuesday", eod(2026, 11, 24)),
    ("I'm staying in Denver for the next 3 days", NOW + timedelta(days=3)),
    ("I'm house sitting for the next 5 days", NOW + timedelta(days=5)),
    ("I'm fasting for the next 2 days", NOW + timedelta(days=2)),
    ("I'm in Rome for the next 2 weeks", NOW + timedelta(days=14)),
    ("I'm away for the next 1 week", NOW + timedelta(days=7)),
    ("I'm testing a new diet for the next 10 days", NOW + timedelta(days=10)),
    ("I'm at the dentist for the next 3 hours", NOW + timedelta(hours=3)),
    ("I'm in a meeting today", eod(2026, 11, 18)),
    ("I'm home sick today", eod(2026, 11, 18)),
    ("Today I'm working from the cafe", eod(2026, 11, 18)),
    ("I'm skipping the gym today", eod(2026, 11, 18)),
    ("I'm out with friends tonight", eod(2026, 11, 18)),
    ("I'm cooking dinner for my parents tonight", eod(2026, 11, 18)),
    ("Tonight I'm studying at the library", eod(2026, 11, 18)),
    ("I'm at the airport right now", eod(2026, 11, 18)),
    ("I'm in Austin right now", eod(2026, 11, 18)),
    ("Right now I'm at my desk", eod(2026, 11, 18)),
]

NEGATIVE = [
    "I now work at Acme",
    "I now live in Boston",
    "Now I prefer tea over coffee",
    "I live in Austin",
    "I work at Acme",
    "My cat is named Biscuit",
    "I'm studying math at Northeastern",
    "I go to the gym every week",
    "I call my mom every weekend",
    "I pay rent every month",
    "I'm allergic to peanuts",
    "I was born in March",
    "My sister's birthday is next week",
    "I'll visit Austin next month",
    "I have been working here since last semester",
    "I like today's weather forecast app",
    "My favorite day is Friday",
    "I like Fridays",
    "I prefer short answers",
    "I run a business that never sleeps tonightly",
    "Austin is the capital of Texas",
    "I'm vegetarian",
]


def test_table_has_at_least_60_phrases():
    assert len(POSITIVE) + len(NEGATIVE) >= 60


@pytest.mark.parametrize("text,expected", POSITIVE)
def test_positive(text, expected):
    got = mq.temporal_scope(text, NOW)
    assert got is not None, text
    assert got == expected, (text, got)


@pytest.mark.parametrize("text", NEGATIVE)
def test_negative(text):
    assert mq.temporal_scope(text, NOW) is None


def test_semester_boundaries():
    spring = datetime(2026, 2, 10, 9, 0, tzinfo=timezone.utc)
    assert mq.temporal_scope("I'm in lab this semester", spring) == eod(2026, 5, 15)
    late = datetime(2026, 12, 20, 9, 0, tzinfo=timezone.utc)
    assert mq.temporal_scope("I'm in lab this semester", late) == eod(2027, 5, 15)


def test_semester_end_from_course_workspace():
    got = mq.temporal_scope("I'm in lab this semester", NOW, semester_end=datetime(2026, 12, 11, tzinfo=timezone.utc))
    assert got == eod(2026, 12, 11)


def test_hostile_input_is_bounded():
    assert mq.temporal_scope("until " * 50_000, NOW) is None
    assert mq.temporal_scope(None, NOW) is None


def test_vet_still_ok_and_unchanged():
    v = mq.vet("User is in Austin this week", user_text="I'm in Austin this week")
    assert v["ok"] and v["expires_days"] is None


# ---- write path / migration (always on a temp DB or a COPY, never the live one) ----------------------------------

@pytest.fixture
def mem(tmp_path, monkeypatch):
    monkeypatch.setattr(memory, "_DB_PATH", tmp_path / "iris.db")
    memory.init_db()
    return memory


def _row(fid):
    with memory._connect() as c:
        return dict(c.execute("SELECT * FROM facts WHERE id=?", (fid,)).fetchone())


def test_user_said_scope_sets_expires_at(mem):
    fid = mem.write_fact("User is in Austin this week", source="user_said")
    assert _row(fid)["expires_at"] is not None


def test_durable_user_fact_has_no_expiry(mem):
    fid = mem.write_fact("User now works at Acme", source="user_said")
    assert _row(fid)["expires_at"] is None


def test_explicit_expires_at_wins(mem):
    fid = mem.write_fact("User is in Austin this week", source="user_said", expires_at="2030-01-01T00:00:00+00:00")
    assert _row(fid)["expires_at"] == "2030-01-01T00:00:00+00:00"


def test_inferred_not_given_temporal_expiry(mem):
    fid = mem.write_fact("User is in Austin this week", source="inferred")
    assert _row(fid)["expires_at"] is None


def test_expired_user_fact_is_archived_not_deleted(mem):
    fid = mem.write_fact("User is in Austin this week", source="user_said",
                         expires_at=(datetime.now(timezone.utc) - timedelta(days=1)).isoformat())
    assert mem.search_facts("Austin") == []          # expired facts are not served
    mem.purge_expired()
    r = _row(fid)
    assert r["tier"] == "archive"
    assert any(f["id"] == fid for f in mem.list_facts(include_archived=True))


def test_expired_inferred_fact_still_deleted(mem):
    fid = mem.write_fact("User may like jazz music", source="inferred",
                         expires_at=(datetime.now(timezone.utc) - timedelta(days=1)).isoformat())
    mem.purge_expired()
    with mem._connect() as c:
        assert c.execute("SELECT 1 FROM facts WHERE id=?", (fid,)).fetchone() is None


def test_old_rows_untouched_on_a_copy(mem, tmp_path):
    a = mem.write_fact("User is studying math at Northeastern", source="user_said")
    b = mem.write_fact("User may like jazz music", source="inferred")
    with mem._connect() as c:
        before = [dict(r) for r in c.execute("SELECT * FROM facts ORDER BY id")]
    copy = tmp_path / "copy.db"
    shutil.copy(mem._DB_PATH, copy)
    mem._DB_PATH = copy
    mem.init_db()                       # re-run migrations on the copy
    mem.purge_expired()
    with mem._connect() as c:
        after = [dict(r) for r in c.execute("SELECT * FROM facts ORDER BY id")]
    assert before == after and {a, b} == {r["id"] for r in after}
    cols = {r[1] for r in sqlite3.connect(copy).execute("PRAGMA table_info(facts)")}
    assert "expires_at" in cols         # additive: no new columns needed
