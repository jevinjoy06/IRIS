"""R3-13 adaptive voice output: exact profile table, cap bounds, reset, speech_budget."""
from datetime import datetime

import numpy as np
import pytest

from hub.agent.speech import speakable, speech_budget
from voice.output_profile import (CAP_MAX, CAP_MIN, BrevityLearner, compute_profile,
                                  noise_gain_db, time_bucket)

DAY = datetime(2026, 11, 20, 14, 0)
NIGHT = datetime(2026, 11, 20, 1, 0)
QUIET = "23:00-07:30"


def _noise(rms: float, n: int = 16000) -> np.ndarray:
    return np.full(n, rms, dtype=np.float32)


@pytest.mark.parametrize("now,quiet,rms,gain,rate,cap", [
    (DAY, QUIET, None, 0.0, 1.0, None),        # daytime, nothing known
    (NIGHT, QUIET, None, -8.0, 0.95, 25),      # quiet hours
    (NIGHT, "", None, 0.0, 1.0, None),         # no setting -> never quiet
    (DAY, QUIET, 0.001, -6.0, 1.0, None),      # -60 dBFS: silent room, floor -6
    (DAY, QUIET, 0.0316227766, 0.0, 1.0, None),  # -30 dBFS: midpoint
    (DAY, QUIET, 0.1, 2.0, 1.0, None),         # -20 dBFS
])
def test_profile_table(now, quiet, rms, gain, rate, cap):
    p = compute_profile(now, quiet, None if rms is None else _noise(rms))
    assert p.gain_db == pytest.approx(gain, abs=0.01)
    assert p.rate == pytest.approx(rate)
    assert p.word_cap == cap


def test_noise_gain_bounds():
    assert noise_gain_db(_noise(0.0)) == -6.0
    assert noise_gain_db(_noise(1.0)) == 6.0
    assert noise_gain_db(np.array([], dtype=np.float32)) == 0.0
    assert noise_gain_db(None) == 0.0


def test_quiet_and_noise_add():
    p = compute_profile(NIGHT, QUIET, _noise(1.0))
    assert p.gain_db == pytest.approx(-2.0)


def test_time_buckets():
    assert [time_bucket(datetime(2026, 1, 1, h)) for h in (2, 8, 14, 20)] == \
        ["night", "morning", "afternoon", "evening"]


def test_learner_shorter_then_detail_exact():
    b = BrevityLearner()
    assert b.cap("morning", "chat") == 60
    b.nudge("morning", "chat", "shorter")
    assert b.cap("morning", "chat") == 48  # EMA 0.5 toward 0.6x
    b.nudge("morning", "chat", "more_detail")
    assert b.cap("morning", "chat") == 60  # toward 1.5x of 48 = 72
    assert b.cap("evening", "chat") == 60  # other buckets untouched


def test_cap_bounds_and_reset():
    b = BrevityLearner()
    for _ in range(50):
        b.nudge("night", "q", "shorter")
    assert b.cap("night", "q") == CAP_MIN == 15
    for _ in range(80):
        b.nudge("night", "q", "more_detail")
    assert b.cap("night", "q") == CAP_MAX == 120
    b.reset()
    assert b.cap("night", "q") == 60


def test_learner_ignores_unknown_kind():
    b = BrevityLearner()
    b.nudge("night", "q", "louder")
    assert b.cap("night", "q") == 60


def test_profile_takes_tighter_cap():
    assert compute_profile(NIGHT, QUIET, None, learned_cap=15).word_cap == 15
    assert compute_profile(NIGHT, QUIET, None, learned_cap=100).word_cap == 25
    assert compute_profile(DAY, QUIET, None, learned_cap=40).word_cap == 40


def test_speech_budget():
    t = "One two three. Four five six. Seven eight nine."
    assert speech_budget(t, None) == t
    assert speech_budget(t, 0) == t
    assert speech_budget(t, 100) == t
    assert speech_budget(t, 6) == "One two three. Four five six."
    assert speech_budget(t, 7) == "One two three. Four five six."
    assert speech_budget("a b c d e f g h", 3) == "a b c."
    assert speech_budget("", 5) == ""


@pytest.mark.asyncio
async def test_speakable_budget_kwarg():
    out = await speakable("One two three. Four five six.", rewrite=False, speech_budget=3)
    assert out == "One two three."
