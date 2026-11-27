"""A request to read a named page skips the triage model call (QA: 38 s for 'what's on example.com')."""
import pytest

from hub import models
from hub.agent import triage


@pytest.mark.asyncio
async def test_page_request_is_a_web_task_without_a_model_call(monkeypatch):
    async def boom(*a, **k):
        raise AssertionError("triage must not call a model for an explicit page request")

    monkeypatch.setattr(models, "chat_json", boom)
    for text in ("what's on example.com", "summarize https://example.org/a", "read news.ycombinator.com"):
        t = await triage.classify(text)
        assert t.kind == "task" and t.needs == ["web"] and not t.fallback


@pytest.mark.asyncio
async def test_non_page_text_still_goes_to_the_classifier(monkeypatch):
    calls = []

    async def fake(role, prompt, **k):
        calls.append(prompt)
        return {"kind": "reply", "needs": []}

    monkeypatch.setattr(models, "chat_json", fake)
    assert (await triage.classify("tell me about your favorite book please")).kind == "reply"
    assert len(calls) == 1
