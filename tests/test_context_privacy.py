"""Clipboard privacy hardening for the device context sensor."""
import importlib.util
from pathlib import Path
from unittest.mock import MagicMock

import pytest

_PATH = Path(__file__).resolve().parent.parent / "clients" / "laptop" / "context_sensor.py"
_spec = importlib.util.spec_from_file_location("context_sensor_privacy_under_test", _PATH)
cs = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(cs)


def _ctx(window, clip, state, now, process="app.exe", **kw):
    return cs.build_context(window, process, 0, clip, ["1password"], preview_enabled=True,
                            state=state, now=now, **kw)


def _win_env(monkeypatch, clip="text", sensitive=False, window=("Notepad", "notepad.exe")):
    monkeypatch.setattr(cs.sys, "platform", "win32")
    monkeypatch.setattr(cs, "_win_foreground", lambda: window)
    monkeypatch.setattr(cs, "_win_idle_seconds", lambda: 0)
    monkeypatch.setattr(cs, "_read_clipboard_text", lambda: clip)
    monkeypatch.setattr(cs, "_win_clipboard_sensitive", lambda: sensitive)


def test_password_copied_in_private_app_stays_redacted_after_switch():
    st = cs.PrivacyState()
    first = _ctx("1Password", "hunter2", st, 0, "1Password.exe")
    assert first["clipboard_preview"] is None and first["clipboard_hash"] is None
    later = _ctx("Notepad", "hunter2", st, 1000)  # well past the 60 s window
    assert later["clipboard_preview"] is None and later["clipboard_hash"] is None
    fresh = _ctx("Notepad", "shopping list", st, 1001)
    assert fresh["clipboard_preview"] == "shopping list" and fresh["clipboard_hash"]


def test_preview_suppressed_for_60s_after_private_app():
    st = cs.PrivacyState()
    _ctx("1Password", None, st, 100, "1Password.exe")
    assert _ctx("Notepad", "other", st, 130)["clipboard_preview"] is None
    assert _ctx("Notepad", "other", st, 161)["clipboard_preview"] == "other"


def test_sensitive_marker_suppresses_preview_and_hash():
    st = cs.PrivacyState()
    ctx = _ctx("Notepad", "s3cret", st, 0, sensitive_clipboard=True)
    assert ctx["clipboard_preview"] is None and ctx["clipboard_hash"] is None
    again = _ctx("Notepad", "s3cret", st, 5)  # marker not reported this time
    assert again["clipboard_preview"] is None


def test_preview_opt_in_off_by_default(monkeypatch):
    ctx = cs.build_context("w", "p", 0, "text", [])
    assert ctx["clipboard_preview"] is None and ctx["clipboard_hash"]
    _win_env(monkeypatch)
    assert cs.make_reader({})()["clipboard_preview"] is None
    assert cs.make_reader({"context_clipboard_preview": "yes"})()["clipboard_preview"] is None
    assert cs.make_reader({"context_clipboard_preview": True})()["clipboard_preview"] == "text"


def test_make_reader_sensitive_marker_blocks_preview(monkeypatch):
    _win_env(monkeypatch, clip="pw", sensitive=True)
    ctx = cs.make_reader({"context_clipboard_preview": True})()
    assert ctx["clipboard_preview"] is None and ctx["clipboard_hash"] is None


def test_make_reader_private_copy_then_switch(monkeypatch):
    _win_env(monkeypatch, clip="pw", window=("Vault", "Bitwarden.exe"))
    reader = cs.make_reader({"context_clipboard_preview": True})
    assert reader()["clipboard_preview"] is None
    monkeypatch.setattr(cs, "_win_foreground", lambda: ("Notepad", "notepad.exe"))
    monkeypatch.setattr(cs.time, "monotonic", lambda: 10_000.0)
    out = reader()
    assert out["clipboard_preview"] is None and out["clipboard_hash"] is None


def test_win_clipboard_sensitive_formats(monkeypatch):
    if cs.sys.platform != "win32":
        pytest.skip("windows only")
    import ctypes

    user32 = MagicMock()
    ids = {"ExcludeClipboardContentFromMonitorProcessing": 1, "CanIncludeInClipboardHistory": 2}
    user32.RegisterClipboardFormatW.side_effect = lambda n: ids[n]
    monkeypatch.setattr(ctypes, "windll", MagicMock(user32=user32, kernel32=MagicMock()), raising=False)
    user32.IsClipboardFormatAvailable.side_effect = lambda f: f == 1
    assert cs._win_clipboard_sensitive() is True
    user32.IsClipboardFormatAvailable.side_effect = lambda f: False
    assert cs._win_clipboard_sensitive() is False


def test_win_clipboard_sensitive_fails_closed(monkeypatch):
    if cs.sys.platform != "win32":
        pytest.skip("windows only")
    import ctypes

    user32 = MagicMock()
    user32.RegisterClipboardFormatW.side_effect = OSError("x")
    monkeypatch.setattr(ctypes, "windll", MagicMock(user32=user32), raising=False)
    assert cs._win_clipboard_sensitive() is True


def test_lru_eviction_keeps_in_use_private_hash(monkeypatch):
    monkeypatch.setattr(cs, "MAX_REDACTED_HASHES", 4)
    st = cs.PrivacyState()
    _ctx("1Password", "the-password", st, 0, "1Password.exe")
    # fill past the cap with OTHER private clipboards while re-checking the password
    for i in range(10):
        _ctx("1Password", f"other-{i}", st, 1000 + i, "1Password.exe")
        assert _ctx("Notepad", "the-password", st, 5000 + i)["clipboard_preview"] is None
    assert len(st.redacted) == 4
    # oldest unrefreshed entries were evicted individually, not wholesale
    assert _ctx("Notepad", "the-password", st, 9000)["clipboard_hash"] is None


def test_eviction_is_per_entry_not_clear(monkeypatch):
    monkeypatch.setattr(cs, "MAX_REDACTED_HASHES", 3)
    st = cs.PrivacyState()
    for i in range(5):
        st.add(f"h{i}")
    assert list(st.redacted) == ["h2", "h3", "h4"]
