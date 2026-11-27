"""R2-05 A1 assignment store + merge. Temp DB, no network, no model."""
import pytest

from hub.study import assignments as A

DAY = 86400.0
T0 = 1_800_000_000.0


@pytest.fixture(autouse=True)
def _db(temp_db):
    yield


def test_dedupe_key_ignores_case_punctuation_and_same_day():
    a = A.dedupe_key("MATH 2414", "Homework #3!", T0)
    b = A.dedupe_key("math2414", "homework 3", T0 + 3600)
    assert a == b
    assert a != A.dedupe_key("MATH 2414", "Homework 4", T0)


def test_merge_adds_then_dedupes_across_sources():
    r1 = A.merge([{"title": "HW 3", "course": "MATH 2414", "due": T0}], "feeds", now=T0 - DAY)
    assert r1 == {"added": 1, "updated": 0, "skipped": 0}
    r2 = A.merge([{"title": "hw 3", "course": "math2414", "due": T0}], "courses", now=T0 - DAY)
    assert r2["added"] == 0
    assert len(A.list_open(now=T0 - DAY)) == 1


def test_manual_wins_and_done_is_never_revived():
    A.merge([{"title": "Essay", "course": "ENG", "due": T0}], "feeds", now=T0 - DAY)
    row = A.list_open(now=T0 - DAY)[0]
    assert A.update(row["id"], status="done")["ok"]
    A.merge([{"title": "Essay", "course": "ENG", "due": T0}], "feeds", now=T0 - DAY)
    assert A.list_open(now=T0 - DAY) == []
    r = A.add_manual("Lab report", "PHYS", T0 + DAY, now=T0 - DAY)
    assert r["ok"] and r["created"]
    A.merge([{"title": "Lab report", "course": "PHYS", "due": T0 + DAY, "notes": "x"}], "feeds", now=T0)
    rows = [x for x in A.list_open(now=T0 - DAY, days=30) if x["title"] == "Lab report"]
    assert rows[0]["source"] == "manual" and rows[0]["notes"] == ""


def test_bad_items_skipped_and_source_validated():
    r = A.merge([{"title": "", "due": T0}, "junk", {"title": "ok", "due": "never"}, {"title": "fine", "due": T0}],
                "tasks", now=T0 - DAY)
    assert r == {"added": 1, "updated": 0, "skipped": 3}
    with pytest.raises(ValueError):
        A.merge([], "evil")


def test_notes_update_and_iso_due_parsed():
    A.merge([{"title": "Quiz", "course": "C", "due": "2027-01-15"}], "feeds", now=0)
    assert A.list_open(now=0)[0]["due"] > 0
    r = A.merge([{"title": "Quiz", "course": "C", "due": "2027-01-15T23:00:00+00:00", "notes": "ch 4"}],
                "feeds", now=0)
    assert r["added"] == 0 and r["updated"] == 1
    assert A.list_open(now=0)[0]["notes"] == "ch 4"


def test_list_open_sorted_by_due_and_window():
    A.add_manual("b", "C", T0 + 2 * DAY, now=T0)
    A.add_manual("a", "C", T0 + DAY, now=T0)
    A.add_manual("far", "C", T0 + 90 * DAY, now=T0)
    rows = A.list_open(now=T0, days=14)
    assert [r["title"] for r in rows] == ["a", "b"]


def test_update_validation():
    assert not A.update(999, status="done")["ok"]
    A.add_manual("x", "C", T0, now=T0)
    rid = A.list_open(now=T0)[0]["id"]
    assert not A.update(rid, status="bogus")["ok"]
    assert A.update(rid, due=T0 + DAY, title="y")["ok"]
    assert A.list_open(now=T0)[0]["title"] == "y"
