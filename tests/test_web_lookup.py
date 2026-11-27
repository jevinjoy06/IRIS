"""Web-lookup honesty: IRIS HAS web_search, must use it for current info, and must never
claim 'no internet' / 'Tavily isn't connected' (real session 897f78be, 2026-11-19)."""
from unittest.mock import AsyncMock

import pytest

from hub import capabilities, events, models
from hub.agent import prompts, runner, triage, webneed
from tests.test_agent import _ctx, _dispatch, _res, _script


@pytest.fixture(autouse=True)
def _reset(temp_db):
    events.reset_for_tests()
    yield
    events.reset_for_tests()


@pytest.fixture
def key(monkeypatch):
    monkeypatch.setenv("TAVILY_API_KEY", "tvly-test")


@pytest.fixture
def nokey(monkeypatch):
    monkeypatch.delenv("TAVILY_API_KEY", raising=False)


@pytest.mark.parametrize("text", [
    "how is the weather today", "what's the latest news on the Mars mission?",
    "what's the price of bitcoin right now?", "who won the game last night?",
    "search the web for the best pizza places in Brooklyn", "you should, i gave you tavily",
])
def test_needs_web_positive(text):
    assert webneed.needs_web(text)


@pytest.mark.parametrize("text", [
    "tell me a joke", "what is TCP", "good morning", "open notepad",
    "how much RAM am I using right now?", "what's on my clipboard", "why is the build failing",
])
def test_needs_web_negative(text):
    assert not webneed.needs_web(text)


def test_refusal_followup_and_query():
    hist = [{"role": "user", "content": "how is the weather today"},
            {"role": "assistant", "content": "I can't fetch live weather data."}]
    assert webneed.refusal_followup("why not iris?", hist)
    assert webneed.refusal_followup("you should i gave you tavily", hist)
    assert not webneed.refusal_followup("thanks", [{"role": "assistant", "content": "Done."}])
    assert webneed.search_query("you should i gave you tavily", hist) == "how is the weather today"
    assert webneed.search_query("search the web for pizza in Brooklyn") == "pizza in Brooklyn"
    assert webneed.refuses_web("Tavily isn't connected. I can't use it or any external search tools")
    assert webneed.refuses_web("I don't have real-time internet access")
    assert not webneed.refuses_web("41 degrees and cloudy.")


@pytest.mark.asyncio
async def test_triage_routes_web_needs_to_task_without_model(monkeypatch):
    chat = AsyncMock(return_value={"kind": "reply", "needs": []})  # a model that would say "reply"
    monkeypatch.setattr(models, "chat_json", chat)
    d = await triage.classify("how is the weather today")
    assert d.kind == "task" and d.needs == ["web"]
    hist = [{"role": "user", "content": "how is the weather today"},
            {"role": "assistant", "content": "I can't fetch live weather data."}]
    d = await triage.classify("why not iris?", hist)
    assert d.kind == "task"
    chat.assert_not_called()


@pytest.mark.asyncio
async def test_guard_forces_web_search_before_a_refusal(monkeypatch, key):
    calls = _script(monkeypatch, [
        _res("I can't fetch live weather data."),
        _res("41 and cloudy."),
    ])
    seen = []
    _dispatch(monkeypatch, lambda n, a: seen.append((n, a)) or {"ok": True, "results": [{"title": "w"}]})
    ctx, _ = _ctx()
    res = await runner.run_task("how is the weather today", ctx)
    assert seen == [("web_search", {"query": "how is the weather today"})]
    assert res.answer == "41 and cloudy."
    assert "live web search result" in calls[1]["messages"][-1]["content"]
    assert "web_search" in res.tools_used


@pytest.mark.asyncio
async def test_guard_skipped_when_model_already_searched(monkeypatch, key):
    _script(monkeypatch, [
        _res(tool_calls=[{"name": "web_search", "arguments": {"query": "weather"}}]),
        _res("Cloudy."),
    ])
    seen = []
    _dispatch(monkeypatch, lambda n, a: seen.append(n) or {"ok": True})
    ctx, _ = _ctx()
    res = await runner.run_task("how is the weather today", ctx)
    assert seen == ["web_search"] and res.answer == "Cloudy."


@pytest.mark.asyncio
async def test_unconfigured_says_so_instead_of_no_internet(monkeypatch, nokey):
    _script(monkeypatch, [_res("I don't have internet access.")])
    seen = []
    _dispatch(monkeypatch, lambda n, a: seen.append(n) or {"ok": True})
    ctx, _ = _ctx()
    res = await runner.run_task("what's the latest news on spacex", ctx)
    assert res.answer == webneed.NOT_CONFIGURED_MSG and "TAVILY" not in res.answer and ".env" not in res.answer
    assert seen == []


@pytest.mark.asyncio
async def test_non_web_task_unaffected(monkeypatch, key):
    _script(monkeypatch, [_res("It is 3pm."), _res(tool_calls=[{"name": "system_info", "arguments": {}}]),
                          _res("3pm.")])
    seen = []
    _dispatch(monkeypatch, lambda n, a: seen.append(n) or {"ok": True})
    ctx, _ = _ctx()
    await runner.run_task("what time is it", ctx)
    assert seen == ["system_info"]


def test_capabilities_dynamic_status(monkeypatch):
    names = {"web_search", "web_fetch", "file_read"}
    monkeypatch.setenv("TAVILY_API_KEY", "k")
    on = capabilities.capabilities_summary(names, False)
    assert "live web search (Tavily): connected" in on and "HAVE internet access" in on
    monkeypatch.delenv("TAVILY_API_KEY")
    off = capabilities.capabilities_summary(names, False)
    assert "NOT set up" in off and "Tavily key" in off
    assert "look things up on the live web" not in off
    gone = capabilities.capabilities_summary({"file_read"}, False)
    assert "NOT set up" in gone


def test_prompts_state_internet_access():
    assert "You HAVE internet access" in prompts.AGENT_GUIDE
    assert "MUST call web_search FIRST" in prompts.AGENT_GUIDE
    assert "never say you have no internet" in prompts.REPLY_GUIDE.lower()


@pytest.mark.asyncio
async def test_tavily_key_error_ends_with_the_exact_message(monkeypatch, key):
    _script(monkeypatch, [_res(tool_calls=[{"name": "web_search", "arguments": {"query": "weather"}}])])
    _dispatch(monkeypatch, lambda n, a: {"ok": False, "error": "TAVILY_API_KEY not set"})
    ctx, _ = _ctx()
    res = await runner.run_task("how is the weather today", ctx)
    assert res.answer == webneed.NOT_CONFIGURED_MSG
