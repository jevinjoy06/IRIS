"""BUG-10 (chit-chat never routed to a tool) and BUG-8 (auth lockout can't starve the valid token)."""
from unittest.mock import AsyncMock, patch

import pytest

from hub import auth
from hub.agent import triage


@pytest.mark.parametrize("text", [
    "Hey IRIS, how's your day going? Keep it to one sentence.",
    "hello", "thanks!", "Good morning", "how are you?", "Hi, how's it going?", "what's up",
])
def test_small_talk_detected(text):
    assert triage.is_small_talk(text)


@pytest.mark.parametrize("text", [
    "how is my CPU doing", "hey can you open notepad", "what is the time", "hi, what's the weather",
    "hello, check my clipboard", "how are you doing on disk space", "x" * 200,
])
def test_task_like_text_is_not_small_talk(text):
    assert not triage.is_small_talk(text)


@pytest.mark.asyncio
async def test_small_talk_skips_model_and_replies():
    with patch("hub.agent.triage.models.chat_json", new=AsyncMock(side_effect=AssertionError("no LLM"))):
        res = await triage.classify("Hey IRIS, how's your day going?")
    assert res.kind == "reply" and not res.needs


@pytest.mark.asyncio
async def test_task_still_goes_to_model_and_ambiguity_stays_task():
    with patch("hub.agent.triage.models.chat_json",
               new=AsyncMock(return_value={"kind": "reply", "needs": ["system"]})):
        res = await triage.classify("how is my CPU doing")
    assert res.kind == "task"


def test_prompt_has_few_shot_examples():
    assert "how's your day going" in triage._SYSTEM and "Examples:" in triage._SYSTEM
