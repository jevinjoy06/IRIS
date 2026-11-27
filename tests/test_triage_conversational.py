"""FQ-16: messages that are pure conversation ('reply with only X', recall of this chat) must not go to the agent."""
from unittest.mock import AsyncMock, patch

import pytest

from hub.agent import triage


@pytest.mark.parametrize("text", [
    "Reply with only the word READY.", "Reply with only that word.", "Respond with just OK", "Say only yes or no.",
])
@pytest.mark.asyncio
async def test_answer_format_instruction_is_a_reply_without_model(text):
    with patch("hub.agent.triage.models.chat_json", new=AsyncMock(side_effect=AssertionError("no LLM"))):
        res = await triage.classify(text)
    assert res.kind == "reply"


@pytest.mark.asyncio
async def test_recall_from_this_conversation_is_a_reply_without_model():
    hist = [{"role": "user", "content": "Remember the codeword PINEAPPLE for this conversation."},
            {"role": "assistant", "content": "OK"}]
    with patch("hub.agent.triage.models.chat_json", new=AsyncMock(side_effect=AssertionError("no LLM"))):
        res = await triage.classify("And what is the codeword again? Reply with only that word.", hist)
    assert res.kind == "reply"


@pytest.mark.asyncio
async def test_reply_only_with_a_capability_still_goes_to_the_model():
    with patch("hub.agent.triage.models.chat_json", new=AsyncMock(return_value={"kind": "task", "needs": ["system"]})):
        res = await triage.classify("Check my CPU and reply with only the number.")
    assert res.kind == "task"
