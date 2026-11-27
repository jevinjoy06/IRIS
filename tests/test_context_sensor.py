import importlib.util
import json
from pathlib import Path
from unittest.mock import MagicMock

import pytest

_PATH = Path(__file__).resolve().parent.parent / "clients" / "laptop" / "context_sensor.py"
_spec = importlib.util.spec_from_file_location("context_sensor_under_test", _PATH)
cs = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(cs)


def test_build_context_shape_and_preview_cap():
    ctx = cs.build_context("Doc - VS Code", "Code.exe", 12, "x" * 500, [], preview_enabled=True)
    assert ctx["type"] == "context"
    assert ctx["window"] == "Doc - VS Code" and ctx["process"] == "Code.exe"
    assert ctx["idle_s"] == 12
    assert len(ctx["clipboard_preview"]) == 80
    assert len(ctx["clipboard_hash"]) == 16


def test_build_context_no_clipboard():
    ctx = cs.build_context("w", "p", 0, None, [])
    assert ctx["clipboard_hash"] is None and ctx["clipboard_preview"] is None


def test_preview_whitespace_flattened():
    ctx = cs.build_context("w", "p", 0, "a\n\n  b\tc", [], preview_enabled=True)
    assert ctx["clipboard_preview"] == "a b c"


def test_privacy_app_hides_preview_and_title_keeps_hash():
    ctx = cs.build_context("Vault", "1Password.exe", 0, "hunter2", ["1password"], preview_enabled=True)
    assert ctx["clipboard_preview"] is None
    assert ctx["window"] == ""
    assert ctx["clipboard_hash"] is None


def test_privacy_matches_window_title_case_insensitive():
    assert cs.is_private_app("My BANK - Chrome", "chrome.exe", ["bank"])
    assert not cs.is_private_app("Docs", "chrome.exe", ["bank", "  ", 5])


def test_negative_idle_clamped():
    assert cs.build_context("w", "p", -5, None, [])["idle_s"] == 0


def test_make_reader_disabled_by_config():
    assert cs.make_reader({"context_sensor": False}) is None


def test_make_reader_non_windows(monkeypatch):
    monkeypatch.setattr(cs.sys, "platform", "linux")
    assert cs.make_reader({}) is None


def test_start_sensor_noop_when_disabled():
    assert cs.start_sensor({"context_sensor": False}, None) is None


def test_make_reader_windows_with_mocked_win32(monkeypatch):
    monkeypatch.setattr(cs.sys, "platform", "win32")
    monkeypatch.setattr(cs, "_win_foreground", lambda: ("Main.py - VS Code", "Code.exe"))
    monkeypatch.setattr(cs, "_win_idle_seconds", lambda: 7)
    monkeypatch.setattr(cs, "_read_clipboard_text", lambda: "hello")
    monkeypatch.setattr(cs, "_win_clipboard_sensitive", lambda: False)
    ctx = cs.make_reader({"context_clipboard_preview": True})()
    assert ctx["window"] == "Main.py - VS Code" and ctx["idle_s"] == 7
    assert ctx["clipboard_preview"] == "hello"


def test_make_reader_custom_denylist(monkeypatch):
    monkeypatch.setattr(cs.sys, "platform", "win32")
    monkeypatch.setattr(cs, "_win_foreground", lambda: ("Secret thing", "x.exe"))
    monkeypatch.setattr(cs, "_win_idle_seconds", lambda: 0)
    monkeypatch.setattr(cs, "_read_clipboard_text", lambda: "pw")
    monkeypatch.setattr(cs, "_win_clipboard_sensitive", lambda: False)
    ctx = cs.make_reader({"context_privacy_apps": ["secret"], "context_clipboard_preview": True})()
    assert ctx["clipboard_preview"] is None


def test_win_foreground_with_mocked_ctypes(monkeypatch):
    if cs.sys.platform != "win32":
        pytest.skip("windows only")
    import ctypes

    user32 = MagicMock()
    user32.GetForegroundWindow.return_value = 0
    monkeypatch.setattr(ctypes, "windll", MagicMock(user32=user32), raising=False)
    assert cs._win_foreground() == ("", "")


def test_read_clipboard_failure_returns_none(monkeypatch):
    import sys as _sys

    broken = MagicMock()
    broken.paste.side_effect = RuntimeError("locked")
    monkeypatch.setitem(_sys.modules, "pyperclip", broken)
    assert cs._read_clipboard_text() is None


class FakeClock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t


def _sensor(readings, clock, sent):
    it = iter(readings)

    async def send(s):
        sent.append(json.loads(s))

    return cs.ContextSensor(send, lambda: next(it), clock=clock)


def _c(window="a", idle=0, clip=None):
    return cs.build_context(window, "p.exe", idle, clip, [], preview_enabled=True)


@pytest.mark.asyncio
async def test_first_tick_sends_then_unchanged_suppressed():
    clock, sent = FakeClock(), []
    s = _sensor([_c(), _c(idle=3), _c(idle=6)], clock, sent)
    assert await s.tick() is True
    clock.t = 3
    assert await s.tick() is False
    clock.t = 6
    assert await s.tick() is False
    assert len(sent) == 1


@pytest.mark.asyncio
async def test_window_change_sends():
    clock, sent = FakeClock(), []
    s = _sensor([_c("a"), _c("b")], clock, sent)
    await s.tick()
    clock.t = 3
    assert await s.tick() is True
    assert sent[1]["window"] == "b"


@pytest.mark.asyncio
async def test_clipboard_change_sends():
    clock, sent = FakeClock(), []
    s = _sensor([_c(clip="one"), _c(clip="two")], clock, sent)
    await s.tick()
    assert await s.tick() is True


@pytest.mark.asyncio
async def test_heartbeat_after_interval():
    clock, sent = FakeClock(), []
    s = _sensor([_c()] * 3, clock, sent)
    await s.tick()
    clock.t = 59
    assert await s.tick() is False
    clock.t = 61
    assert await s.tick() is True


@pytest.mark.asyncio
async def test_idle_bucket_transition_sends():
    clock, sent = FakeClock(), []
    s = _sensor([_c(idle=5), _c(idle=45)], clock, sent)
    await s.tick()
    assert await s.tick() is True


@pytest.mark.asyncio
async def test_read_error_is_swallowed():
    sent = []

    async def send(s):
        sent.append(s)

    def boom():
        raise OSError("win32 failed")

    assert await cs.ContextSensor(send, boom).tick() is False
    assert sent == []


@pytest.mark.asyncio
async def test_run_stops_when_send_fails():
    async def send(s):
        raise ConnectionError("closed")

    sensor = cs.ContextSensor(send, lambda: _c(), interval=0)
    await sensor.run()  # returns instead of raising
