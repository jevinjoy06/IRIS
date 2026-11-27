"""NF-04 F1: FSRS-4 scheduler against reference vectors (hand-computed from the published v4 formulas, default w)."""
import pytest

from hub.study import cards

NOW = 1_800_000_000.0
DAY = 86400.0


def first(rating):
    return cards.schedule({"reps": 0}, rating, NOW)


def test_first_review_initial_stability_and_difficulty():
    assert [first(r)["stability"] for r in (1, 2, 3, 4)] == pytest.approx([0.4, 0.6, 2.4, 5.8])
    assert first(3)["difficulty"] == pytest.approx(4.93)
    assert first(1)["difficulty"] == pytest.approx(4.93 + 2 * 0.94)
    assert first(4)["difficulty"] == pytest.approx(4.93 - 0.94)
    assert first(4)["reps"] == 1 and first(1)["lapses"] == 0


def test_first_review_due_dates():
    assert first(1)["due"] == NOW + 600                      # again: back in ten minutes
    assert first(4)["due"] == NOW + 6 * DAY                  # S=5.8 -> I = round(5.8) = 6 days
    assert first(3)["due"] == NOW + 2 * DAY


def _reviewed(s=5.8, d=4.93, days_ago=5.8):
    return {"reps": 1, "lapses": 0, "stability": s, "difficulty": d, "last_review": NOW - days_ago * DAY}


def test_good_after_stability_days_reference_vector():
    # R = 0.9 exactly when elapsed == S; hand-computed S' = 17.8375
    out = cards.schedule(_reviewed(), cards.GOOD, NOW)
    assert out["stability"] == pytest.approx(17.8375, abs=1e-3)
    assert out["difficulty"] == pytest.approx(4.93)
    assert out["due"] == pytest.approx(NOW + 18 * DAY)


def test_hard_reference_vector_and_ordering():
    hard = cards.schedule(_reviewed(), cards.HARD, NOW)
    good = cards.schedule(_reviewed(), cards.GOOD, NOW)
    easy = cards.schedule(_reviewed(), cards.EASY, NOW)
    assert hard["stability"] == pytest.approx(9.2909, abs=1e-3)
    assert hard["stability"] < good["stability"] < easy["stability"]
    assert hard["difficulty"] > good["difficulty"] > easy["difficulty"]


def test_lapse_shrinks_stability_counts_lapse_and_retries_soon():
    out = cards.schedule(_reviewed(), cards.AGAIN, NOW)
    d_new = cards.next_difficulty(4.93, 1)
    expected = 2.18 * d_new ** -0.05 * ((5.8 + 1) ** 0.34 - 1) * 2.718281828459045 ** (1.26 * (1 - 0.9))
    assert out["stability"] == pytest.approx(expected, rel=1e-6)
    assert out["stability"] < 5.8 and out["lapses"] == 1 and out["due"] == NOW + 600


def test_retrievability_and_difficulty_bounds():
    assert cards.retrievability(0, 3) == 1
    assert cards.retrievability(9 * 3 * 1 / 1, 3) == pytest.approx(0.5)
    d = 4.93
    for _ in range(50):
        d = cards.next_difficulty(d, 1)
    assert d <= 10
    for _ in range(200):
        d = cards.next_difficulty(d, 4)
    assert d >= 1


def test_bad_rating_rejected():
    with pytest.raises(ValueError):
        cards.schedule({"reps": 0}, 5, NOW)
