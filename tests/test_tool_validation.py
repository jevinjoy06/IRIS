"""Friendly validation errors for tool calls (QA small-bug batch)."""
import json

import pytest

from hub import memory
from hub.agent import risk
from hub.tools import browse, registry


async def _call(name, args):
    return json.loads(await registry.async_dispatch(name, args, None))


@pytest.mark.asyncio
@pytest.mark.parametrize("seconds", [0, -5, 999999, "abc", 1.5, True])
async def test_timer_set_rejects_bad_durations(seconds):
    out = await _call("timer_set", {"seconds": seconds, "message": "x"})
    assert out["ok"] is False and out["error"]
    assert "KeyError" not in out["error"] and "Traceback" not in out["error"]


@pytest.mark.asyncio
async def test_timer_set_accepts_numeric_string_and_valid_range(monkeypatch):
    started = []
    monkeypatch.setattr(registry.timers, "set_timer_task", lambda *a: started.append(a) or _noop())
    out = await _call("timer_set", {"seconds": "30", "message": "tea"})
    assert out["ok"] is True and out["fires_in_seconds"] == 30


async def _noop():
    return None


@pytest.mark.asyncio
async def test_missing_required_argument_is_friendly_for_every_tool():
    out = await _call("notify", {"title": "hi"})
    assert out == {"ok": False, "error": "missing required argument message for tool notify"}
    out = await _call("file_read", {})
    assert out["error"] == "missing required argument path for tool file_read"
    out = await _call("web_fetch", {"max_chars": 10})
    assert out["error"] == "missing required argument url for tool web_fetch"
    sync = json.loads(registry.dispatch("clipboard_write", {}))
    assert sync["error"] == "missing required argument text for tool clipboard_write"


def test_notify_title_is_optional_and_empty_message_is_rejected(monkeypatch):
    from hub.tools import notifications
    monkeypatch.setattr(notifications, "PLYER_AVAILABLE", False)
    assert notifications.send_notification("", "")["error"].startswith("message is required")
    assert json.loads(registry.dispatch("notify", {"message": "hello"}))["ok"] is True


@pytest.mark.asyncio
async def test_bad_enum_and_type_errors_name_the_argument():
    out = await _call("memory_write", {"content": "x", "tier": "bogus"})
    assert "tier" in out["error"] and "core, relevant, archive" in out["error"]
    out = await _call("github", {"action": "explode"})
    assert "action" in out["error"] and "must be one of" in out["error"]
    out = await _call("file_search", {"query": "x", "max_results": "many"})
    assert "max_results" in out["error"]


def test_memory_write_fact_rejects_bad_tier_without_integrity_error(temp_db):
    with pytest.raises(ValueError, match="invalid tier"):
        memory.write_fact("x", tier="bogus")
    # a valid tier is saved directly; the tool path additionally requires evidence in the user's own turn
    assert memory.write_fact("ok fact", tier="relevant") > 0
    out = json.loads(registry.dispatch("memory_write", {"content": "ok fact"}))
    assert out["ok"] is False and out["error"] and "IntegrityError" not in out["error"]


@pytest.mark.parametrize("name,asks", [
    ("notepad", False), ("Calc", False), ("calc.exe", False), ("explorer", False), ("chrome", False),
    ("settings", False), ("ms-settings:", False),
    ("powershell", True), ("C:\\Users\\x\\evil.exe", True), ("totally-unknown-app", True),
    ("calc & del x", True), ("https://evil.example", True), ("cmd", True),
])
def test_app_open_asks_unless_well_known(name, asks):
    level, reason = risk.assess("app_open", {"name": name, "risk": "none"})
    assert (level != "none") is asks, (name, level, reason)
    if asks:
        assert reason


@pytest.mark.asyncio
async def test_web_browse_blocked_redirect_is_ok_false(monkeypatch):
    async def fake_render(url, **kw):
        return {"final_url": "chrome-error://chromewebdata/", "title": "", "text": "",
                "blocked": "blocked: evil.test resolves to a private/local address (10.0.0.1)"}

    async def fine(url):
        return None

    monkeypatch.setattr(browse, "_render_page", fake_render)
    monkeypatch.setattr(browse.web_fetch, "check_url", fine)
    out = await browse.browse("https://redirector.example/")
    assert out["ok"] is False and "private/local address" in out["error"]
