"""FQ-17: stable-fact questions are answered on the reply path deterministically (the model-based triage sometimes
sent them to the agent, which stalled with 'I need a specific task or question to act on')."""
import pytest

from hub.agent import webneed


@pytest.mark.parametrize("text", [
    "What's the capital of Australia?",
    "What temperature does water boil at in Fahrenheit?",
    "Who wrote Pride and Prejudice?",
    "What's the time complexity of quicksort on average?",
    "What is a mutex?",
    "Define entropy in one sentence.",
])
def test_stable_fact_questions_are_knowledge(text):
    assert webneed.is_knowledge_question(text) is True


@pytest.mark.parametrize("text", [
    "What's the weather in Austin?", "What's the capital of my project folder?", "Who won the big game last night?",
    "What's the latest news?", "What is the current population of Australia?",
])
def test_live_or_local_questions_are_not_knowledge(text):
    assert webneed.is_knowledge_question(text) is False
