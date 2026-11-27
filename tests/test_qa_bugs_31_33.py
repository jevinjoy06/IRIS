"""Regressions for QA round 8: BUG-31 (forget leaves variants), BUG-32 (knowledge follow-up forced to web),
BUG-33 (pure coding question ran a tool)."""
import asyncio

import pytest

from hub import memory
from hub.agent import prompts, triage, webneed


# ------------------------------------------------------------------ BUG-31

def _live_rows():
    with memory._connect() as conn:
        return [r["content"] for r in conn.execute("SELECT content FROM facts WHERE tier != 'archive'")]


def test_forget_removes_every_variant_of_the_fact(temp_db):
    for text in ("User's favorite color is teal", "User's favourite colour is teal",
                 "Favorite color: teal", "The user likes teal as their favorite colour"):
        with memory._connect() as conn:       # direct inserts: write_fact would merge exact duplicates
            conn.execute("INSERT INTO facts (tier, content, importance, tags, created_at) VALUES ('relevant', ?, 0.5, '[]', ?)",
                         (text, memory._now()))
    memory.write_fact("User's cat is named Biscuit", source="user_said")
    memory.write_fact("User's favorite color was blue before", source="user_said")
    removed = memory.forget_facts("my favourite colour is teal")
    assert len(removed) >= 3
    left = _live_rows()
    assert not any("teal" in r.lower() for r in left)
    assert "User's cat is named Biscuit" in left          # unrelated facts survive


def test_forget_also_removes_archived_duplicates_beyond_the_old_limit(temp_db):
    for tier in ("relevant", "archive", "core", "relevant", "relevant"):
        with memory._connect() as conn:
            conn.execute("INSERT INTO facts (tier, content, importance, tags, created_at) VALUES (?, 'User likes jazz music', 0.5, '[]', ?)",
                         (tier, memory._now()))
    removed = memory.forget_facts("jazz music", limit=1)
    assert len(removed) == 5
    with memory._connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM facts WHERE content LIKE '%jazz%'").fetchone()[0] == 0


def test_forget_keeps_negations_and_other_values(temp_db):
    memory.write_fact("User has a car", source="user_said")
    memory.write_fact("User does not have a car", source="user_said")
    memory.write_fact("User's favorite color is blue", source="user_said")
    memory.write_fact("User's favorite color is teal", source="user_said")
    memory.forget_facts("favourite colour teal")
    left = _live_rows()
    assert "User's favorite color is blue" in left and "User's favorite color is teal" not in left
    memory.forget_facts("has a car")
    assert "User does not have a car" in _live_rows()


def test_forget_with_no_usable_words_removes_nothing(temp_db):
    memory.write_fact("User likes tea", source="user_said")
    assert memory.forget_facts("that") == [] and memory.forget_facts("") == []
    assert _live_rows() == ["User likes tea"]


# ------------------------------------------------------------------ BUG-32

TALLEST = [{"role": "user", "content": "what's the tallest mountain in the world?"},
           {"role": "assistant", "content": "Mount Everest.", "route": "reply"}]


@pytest.mark.parametrize("text", ["How tall is it?", "how tall is that", "where is it?", "and how old is it?"])
def test_followup_to_answered_knowledge_question_is_not_web(text):
    assert webneed.knowledge_followup(text, TALLEST) is True
    assert webneed.needs_web(text) is False


@pytest.mark.parametrize("text", ["how tall is it today?", "what's the weather there", "how tall is it right now",
                                  "search the web for how tall it is", "open it", "what's the latest on it"])
def test_current_info_followups_still_go_to_web_or_tools(text):
    assert webneed.knowledge_followup(text, TALLEST) is False


def test_followup_needs_a_just_answered_knowledge_turn():
    assert webneed.knowledge_followup("How tall is it?", None) is False
    assert webneed.knowledge_followup("How tall is it?", [{"role": "user", "content": "x"}]) is False
    refused = [{"role": "user", "content": "what's the tallest mountain?"},
               {"role": "assistant", "content": "I can't access the internet to look that up."}]
    assert webneed.knowledge_followup("How tall is it?", refused) is False
    weather = [{"role": "user", "content": "what's the weather in Boston?"}, {"role": "assistant", "content": "Sunny."}]
    assert webneed.knowledge_followup("how warm is it?", weather) is False


def test_triage_routes_followup_to_reply_without_a_model_call(monkeypatch):
    async def boom(*a, **k):
        raise AssertionError("no model call expected")
    monkeypatch.setattr(triage.models, "chat_json", boom)
    d = asyncio.run(triage.classify("How tall is it?", TALLEST))
    assert d.kind == "reply"


# ------------------------------------------------------------------ BUG-33

@pytest.mark.parametrize("text", [
    "how do I reverse a Python list?", "reverse a python list", "what's the difference between a list and a tuple in python",
    "write a python function to reverse a string", "how do I sort a dictionary by value in python",
    "explain recursion", "what is a lambda in python", "how to loop through an array in javascript",
])
def test_pure_coding_question_is_a_direct_reply(text, monkeypatch):
    assert webneed.is_knowledge_question(text) is True
    async def boom(*a, **k):
        raise AssertionError("no model call expected")
    monkeypatch.setattr(triage.models, "chat_json", boom)
    assert asyncio.run(triage.classify(text, [])).kind == "reply"


@pytest.mark.parametrize("text", [
    "run python to reverse a list of 1 to 10", "use python to work out the 25th fibonacci number",
    "how do I reverse the list in my script.py", "reverse the lines in this file", "what's the latest python release",
    "install python", "open the python docs", "how much RAM do I have", "write a python script to a file on my desktop",
])
def test_requests_that_need_tools_are_not_knowledge_questions(text):
    assert webneed.is_knowledge_question(text) is False


def test_agent_guide_says_answer_knowledge_directly():
    g = prompts.AGENT_GUIDE
    assert "answered DIRECTLY" in g and "no run_python" in g and "never a markdown block" in g
