"""NF-01 C1: course store. Temp DB only (fixture), no network."""
import pytest

from hub.study import courses


@pytest.fixture(autouse=True)
def _db(temp_db):
    yield


def test_add_find_and_dedupe():
    a = courses.add_course("MATH 2414", "Calculus II")
    assert a["ok"] and a["created"]
    b = courses.add_course("math-2414")
    assert b["id"] == a["id"] and not b["created"]
    assert courses.find_course("2414")["code"] == "MATH 2414"
    assert courses.find_course("calculus")["id"] == a["id"]
    assert courses.find_course("nope") is None


def test_ambiguous_substring_is_not_guessed():
    courses.add_course("MATH 2414")
    courses.add_course("PHYS 2414")
    assert courses.find_course("2414") is None
    assert courses.find_course("phys2414") is not None


def test_empty_course_rejected():
    assert not courses.add_course("  ")["ok"]


def test_draft_is_invisible_until_accepted_and_keeps_span():
    cid = courses.add_course("MATH 2414")["id"]
    courses.save_draft(cid, [{"field": "textbook", "value": "Stewart", "span": "Textbook: Stewart"}], "s.txt")
    assert courses.get_facts(cid) == []
    assert len(courses.get_facts(cid, status="draft")) == 1
    assert courses.accept_draft(cid) == {"ok": True, "saved": 1}
    got = courses.get_facts(cid, "textbook")
    assert got[0]["span"] == "Textbook: Stewart" and got[0]["source"] == "s.txt"
    assert not courses.accept_draft(cid)["ok"]


def test_accept_replaces_old_facts_and_discard_drops_draft():
    cid = courses.add_course("MATH 2414")["id"]
    courses.save_draft(cid, [{"field": "textbook", "value": "A", "span": "A"}])
    courses.accept_draft(cid)
    courses.save_draft(cid, [{"field": "textbook", "value": "B", "span": "B"}])
    assert courses.discard_draft(cid) == 1
    assert courses.get_facts(cid)[0]["value"] == "A"
    courses.save_draft(cid, [{"field": "textbook", "value": "B", "span": "B"}])
    courses.accept_draft(cid)
    assert [f["value"] for f in courses.get_facts(cid)] == ["B"]
