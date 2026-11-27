"""LR-3 (webneed over-forcing) and LR-4 (short follow-ups, close-intent false matches). Pure functions, no models/DB."""
import asyncio
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from hub import brain  # noqa: E402
from hub.agent import webneed  # noqa: E402


@pytest.mark.parametrize("text", [
    "how much is 15% of 80", "what is the latest commit in my repo", "what is on my calendar this week",
    "average these test scores", "list the prices column in budget.xlsx", "remind me tonight at 9",
    "check the news on my laptop", "summarize https://newsletter.example.com/post",
    "read me my latest text messages from my phone",
])
def test_local_asks_do_not_need_web(text):
    assert webneed.needs_web(text) is False


@pytest.mark.parametrize("text", [
    "how is the weather today", "what's the latest news", "price of bitcoin", "who won the game last night",
    "search the web for rust async", "how much is a tesla model 3", "what are the headlines",
])
def test_real_current_asks_still_need_web(text):
    assert webneed.needs_web(text) is True


def test_knowledge_followup_only_after_reply_path_turn():
    q = {"role": "user", "content": "What's the tallest mountain?"}
    assert webneed.knowledge_followup("how tall is it?", [q, {"role": "assistant", "content": "Everest.", "route": "reply"}]) is True
    assert webneed.knowledge_followup("how tall is it?", [q, {"role": "assistant", "content": "Everest.", "route": "task"}]) is False
    assert webneed.knowledge_followup("how tall is it?", [q, {"role": "assistant", "content": "Everest."}]) is False


def test_followup_about_tool_results_is_not_a_reply():
    hist = [{"role": "user", "content": "What's using the most CPU?"},
            {"role": "assistant", "content": "Chrome is.", "route": "task"}]
    assert webneed.knowledge_followup("How much memory is that one using?", hist) is False
    assert webneed.knowledge_followup("Did that help?", hist) is False


@pytest.mark.parametrize("text", [
    "can you see your own logs", "install setup all set up the venv", "the tests that were good",
    "what does the bye function do", "I'll see you in the logs",
])
def test_close_intent_no_false_matches(text):
    assert asyncio.run(brain._detect_close_intent(text)) is False


@pytest.mark.parametrize("text", ["bye", "Goodbye!", "ok, see you later", "that's all", "thanks, bye", "all set."])
def test_close_intent_true_closers(text):
    assert asyncio.run(brain._detect_close_intent(text)) is True
