"""NF-04 F1: importers, dedupe, and the AI-drafts-wait-for-review rule. Temp DB only."""
import pytest

from hub.study import cards

NOW = 1_800_000_000.0


@pytest.fixture(autouse=True)
def _db(temp_db):
    yield


NOTE = """# Calc II notes
Derivative of sin x :: cos x
not a card line
  Integral of 1/x :: ln|x| + C

#card
What is the ratio test?
Limit of |a(n+1)/a(n)|; converges if < 1.
Used for factorial series.

#card
only one line
"""


def test_parse_qa_lines_and_blocks():
    pairs = cards.parse_qa(NOTE)
    assert pairs[0] == ("Derivative of sin x", "cos x")
    assert pairs[1][0] == "Integral of 1/x"
    assert pairs[2][0] == "What is the ratio test?" and "factorial" in pairs[2][1]
    assert len(pairs) == 3


def test_parse_csv_skips_header_and_handles_quotes():
    pairs = cards.parse_csv('front,back\n"a, b",c\nlonely\n"x\ny",z\n')
    assert pairs == [("a, b", "c"), ("x\ny", "z")]
    assert cards.parse_any("x,a", "deck.csv") == [("x", "a")]
    assert cards.parse_any("q :: a", "deck.md") == [("q", "a")]


def test_owner_import_is_active_and_dedupes():
    r = cards.add_cards("calc", cards.parse_qa(NOTE), now=NOW)
    assert (r["added"], r["status"]) == (3, "active")
    again = cards.add_cards("calc", cards.parse_qa(NOTE), now=NOW)
    assert (again["added"], again["duplicates"]) == (0, 3)
    assert cards.add_cards("calc", [("", "x"), ("y", "")])["skipped"] == 2


def test_ai_cards_are_drafts_never_quizzed_until_approved():
    r = cards.add_cards("calc", [("2+2?", "4"), ("Wrong card", "wrong")], origin="ai", source="notes/x.md", now=NOW)
    assert r["status"] == "draft"
    assert cards.due_cards("calc", NOW) == []
    drafts = cards.list_drafts("calc")
    assert len(drafts) == 2
    assert cards.approve([drafts[0]["id"]]) == 1
    assert [c["front"] for c in cards.due_cards("calc", NOW)] == ["2+2?"]
    assert cards.reject([drafts[1]["id"]]) == 1
    assert cards.list_drafts() == []


def test_unknown_origin_is_treated_as_ai():
    assert cards.add_cards("d", [("q", "a")], origin="owner; DROP")["status"] == "draft"
    assert cards.add_cards("d", [("q2", "a")], origin="")["status"] == "draft"


def test_approve_cannot_touch_active_cards_or_bad_ids():
    cards.add_cards("d", [("q", "a")], now=NOW)
    cid = cards.due_cards("d", NOW)[0]["id"]
    assert cards.approve([cid, "x", True, 999]) == 0
    assert cards.reject([cid]) == 0
    assert cards.get(cid)["status"] == "active"


def test_review_updates_and_due_selection():
    cards.add_cards("d", [("q1", "a1"), ("q2", "a2")], now=NOW)
    c1, c2 = cards.due_cards("d", NOW)
    cards.review(c1["id"], cards.GOOD, NOW)
    assert [c["front"] for c in cards.due_cards("d", NOW + 10)] == ["q2"]
    assert {c["front"] for c in cards.due_cards("d", NOW + 5 * 86400)} == {"q1", "q2"}
    assert cards.get(c1["id"])["reps"] == 1
    with pytest.raises(LookupError):
        cards.review(9999, cards.GOOD, NOW)


def test_new_card_limit():
    cards.add_cards("d", [(f"q{i}", "a") for i in range(15)], now=NOW)
    assert len(cards.due_cards("d", NOW, new_limit=10)) == 10
