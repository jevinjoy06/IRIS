"""NF-15 R1: repair-intent matcher (pure). Positives per action, ASR noise, false-positive guards."""
import time

import pytest

from hub.agent import repair

S = {"has_last_answer": True}

POSITIVE = [
    ("what?", "repeat"), ("What", "repeat"), ("huh", "repeat"), ("pardon?", "repeat"),
    ("say that again", "repeat"), ("Say it again please", "repeat"), ("hey iris say again", "repeat"),
    ("repeat that", "repeat"), ("can you repeat that", "repeat"), ("could you repeat that?", "repeat"),
    ("what did you say", "repeat"), ("what was that", "repeat"), ("I didn't catch that", "repeat"),
    ("one more time", "repeat"), ("come again", "repeat"), ("again", "repeat"), ("I missed that.", "repeat"),
    ("slower", "slower"), ("slow down", "slower"), ("speak slower", "slower"), ("Iris, slow down.", "slower"),
    ("too fast", "slower"), ("talk slower please", "slower"),
    ("faster", "faster"), ("speed up", "faster"), ("speak faster", "faster"), ("too slow", "faster"),
    ("shorter", "shorter"), ("make it shorter", "shorter"), ("keep it short", "shorter"),
    ("too long", "shorter"), ("be brief", "shorter"), ("the short version", "shorter"),
    ("stop", "stop"), ("stop talking", "stop"), ("quiet", "stop"), ("be quiet", "stop"),
    ("shush", "stop"), ("that's enough", "stop"), ("thats enough", "stop"), ("enough", "stop"),
    ("hey iris stop", "stop"), ("ok stop", "stop"),
    ("never mind", "cancel"), ("nevermind", "cancel"), ("cancel", "cancel"), ("cancel that", "cancel"),
    ("forget it", "cancel"), ("scratch that", "cancel"), ("ignore that", "cancel"), ("hey iris never mind", "cancel"),
    ("undo", "undo"), ("undo that", "undo"), ("take that back", "undo"), ("revert that", "undo"),
    ("put that on screen", "show"), ("show me that", "show"), ("put it on screen", "show"),
    ("show that on screen", "show"), ("display that", "show"), ("can I see that", "show"),
]

ASR_NOISE = [
    ("say that agane", "repeat"), ("repeet that", "repeat"), ("slow dwn", "slower"),
    ("never mine", "cancel"), ("put that on scren", "show"), ("make it shortr", "shorter"),
]

NEGATIVE = [
    "stop the timer", "stop the music", "stop the build", "cancel my 3pm meeting", "cancel the alarm",
    "what time is it", "what is the weather", "what's the capital of France", "what did I say yesterday",
    "repeat after me hello world", "say hello to my friend", "slow down the video", "make it shorter than 200 words please",
    "undo the last commit in my repo", "show me my calendar", "show me that file in explorer please open",
    "put that in my notes", "forget that my sister is named Maia", "never mind the timer, set an alarm",
    "again and again and again and again and again and again", "play it again", "tell me a joke",
    "remind me to stop by the store", "", "   ", "hello", "thanks",
]


@pytest.mark.parametrize("text,action", POSITIVE)
def test_positive(text, action):
    got = repair.match(text, S)
    assert got is not None and got.action == action, text


@pytest.mark.parametrize("text,action", ASR_NOISE)
def test_asr_noise(text, action):
    got = repair.match(text, S)
    assert got is not None and got.action == action, text


@pytest.mark.parametrize("text", NEGATIVE)
def test_negative(text):
    assert repair.match(text, S) is None, text


def test_phrase_count_meets_bar():
    assert len(POSITIVE) + len(ASR_NOISE) + len(NEGATIVE) >= 60


def test_first_message_what_is_not_a_repair():
    # nothing to repeat yet: leave it for the normal path
    assert repair.match("what?", {"has_last_answer": False}) is None
    assert repair.match("repeat that", {"has_last_answer": False}) is None
    # stop / cancel / slower still apply with no prior answer
    assert repair.match("stop", {"has_last_answer": False}).action == "stop"


def test_without_state_matches_everything():
    assert repair.match("what?").action == "repeat"


def test_forget_that_is_left_to_memory_intent():
    assert repair.match("forget that", S) is None


def test_fast():
    t = time.perf_counter()
    for _ in range(200):
        repair.match("say that agane", S)
        repair.match("what is the weather in Austin tomorrow", S)
    assert (time.perf_counter() - t) / 400 < 0.005
