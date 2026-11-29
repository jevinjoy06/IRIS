"""Media / system control: the fixed helper (clients/laptop/devtools_helper.py), the hub
tool wrapper (hub/tools/devtools.py) and the device agent's `devtool` message.

All Win32 calls are mocked: nothing here presses a key, opens a browser or locks a screen."""
import asyncio
import json
import posixpath
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "clients" / "laptop"))
import devtools_helper as H  # noqa: E402
import agent  # noqa: E402

from hub import devices  # noqa: E402
from hub.tools import devtools, registry  # noqa: E402


# ----------------------------------------------------------------------------- build_argv
@pytest.mark.parametrize("tool,args,expected", [
    ("media_control", {"action": "play_pause"}, ["media", "play_pause"]),
    ("media_control", {"action": " NEXT "}, ["media", "next"]),
    ("volume", {"action": "up"}, ["volume", "up", "5"]),
    ("volume", {"action": "down", "steps": 3}, ["volume", "down", "3"]),
    ("volume", {"action": "down", "steps": 9999}, ["volume", "down", "10"]),
    ("volume", {"action": "up", "steps": -4}, ["volume", "up", "1"]),
    ("volume", {"action": "mute"}, ["volume", "mute"]),
    ("volume", {"action": "set", "level": 40}, ["volume", "set", "40"]),
    ("volume", {"action": "set", "level": "55"}, ["volume", "set", "55"]),
    ("volume", {"action": "set", "level": 10**9}, ["volume", "set", "100"]),
    ("volume", {"action": "set", "level": -50}, ["volume", "set", "0"]),
    ("open_url", {"url": "https://github.com/x"}, ["open_url", "https://github.com/x"]),
    ("open_url", {"url": "github.com"}, ["open_url", "https://github.com"]),
    ("window_action", {"title": "Notepad", "action": "minimize"}, ["window", "minimize", "Notepad"]),
    ("lock_screen", {}, ["lock"]),
])
def test_build_argv_ok(tool, args, expected):
    assert H.build_argv(tool, args) == expected


@pytest.mark.parametrize("tool,args,needle", [
    ("media_control", {"action": "format_c"}, "action must be one of"),
    ("media_control", {}, "action must be one of"),
    ("volume", {"action": "set"}, "needs a level"),
    ("volume", {"action": "set", "level": "loud"}, "level must be"),
    ("volume", {"action": "set", "level": float("nan")}, "level must be"),
    ("volume", {"action": "set", "level": float("inf")}, "level must be"),
    ("volume", {"action": "set", "level": True}, "level must be"),
    ("volume", {"action": "up", "steps": "lots"}, "steps must be"),
    ("volume", {"action": "explode"}, "action must be one of"),
    ("open_url", {"url": ""}, "url is required"),
    ("open_url", {"url": "file:///C:/Windows/win.ini"}, "only http"),
    ("open_url", {"url": "javascript:alert(1)"}, "only http"),
    ("open_url", {"url": "data:text/html,<script>alert(1)</script>"}, "only http"),
    ("open_url", {"url": "ftp://example.com/x"}, "only http"),
    ("open_url", {"url": "https://user:pw@example.com/"}, "credentials"),
    ("open_url", {"url": "https://example.com/a b"}, "spaces"),
    ("open_url", {"url": "https://example.com/\nCALC"}, "control characters"),
    ("open_url", {"url": "https:///nohost"}, "no host"),
    ("open_url", {"url": "x" * 5000}, "too long"),
    ("open_url", {"url": ["https://a.com"]}, "url is required"),
    ("window_action", {"title": "x", "action": "kill"}, "action must be one of"),
    ("window_action", {"title": "", "action": "close"}, "title is required"),
    ("window_action", {"title": "a\x00b", "action": "close"}, "control characters"),
    ("window_action", {"title": "t" * 500, "action": "close"}, "too long"),
    ("nope", {}, "unknown devtools tool"),
])
def test_build_argv_rejects(tool, args, needle):
    with pytest.raises(H.HelperError) as e:
        H.build_argv(tool, args)
    assert needle in str(e.value) and str(e.value).strip()


def test_unicode_and_shell_metachars_pass_only_as_inert_argv_elements():
    argv = H.build_argv("window_action", {"title": "Café ☕ & calc.exe; rm -rf /", "action": "minimize"})
    assert argv == ["window", "minimize", "Café ☕ & calc.exe; rm -rf /"]  # one argv element, never a shell string


@pytest.mark.parametrize("argv", [
    [], ["media"], ["media", "a", "b"], ["rm", "-rf", "/"], ["volume", "set"], ["window", "close"],
    ["lock", "now"], ["open_url"], ["open_url", "a", "b"], "media play_pause", ["media", 5],
    ["media", "next\x00"],
])
def test_argv_to_call_rejects_malformed(argv):
    with pytest.raises(H.HelperError):
        H.argv_to_call(argv)


# ----------------------------------------------------------------------------- helper actions (mocked)
@pytest.fixture
def user32():
    m = MagicMock()
    m.LockWorkStation.return_value = 1
    with patch.object(H, "_user32", return_value=m):
        yield m


def test_media_presses_the_right_key(user32):
    r = H.run(["media", "next"])
    assert r["ok"] and [c.args[0] for c in user32.keybd_event.call_args_list] == [0xB0, 0xB0]  # down + up


def test_volume_up_presses_bounded_steps(user32):
    r = H.run(["volume", "up", "50"])           # direct argv bypassing the hub: still clamped
    assert r["ok"] and r["steps"] == 10 and user32.keybd_event.call_count == 20


def test_volume_set_clamps_and_uses_pycaw_when_available(user32):
    with patch.object(H, "_pycaw_set", return_value=True) as p:
        r = H.run(["volume", "set", "999"])
    p.assert_called_once_with(100)
    assert r == {"ok": True, "action": "set", "level": 100, "method": "pycaw"}
    user32.keybd_event.assert_not_called()


def test_volume_set_falls_back_to_keys_going_down_first(user32):
    with patch.object(H, "_pycaw_set", return_value=False):
        r = H.run(["volume", "set", "30"])
    keys = [c.args[0] for c in user32.keybd_event.call_args_list if c.args[2] == 1]
    assert r["ok"] and r["approximate"] and keys == [0xAE] * 50 + [0xAF] * 15


def test_volume_mute_is_one_keypress(user32):
    assert H.run(["volume", "mute"])["ok"] and user32.keybd_event.call_count == 2


def test_open_url_uses_webbrowser_not_a_shell():
    with patch("webbrowser.open", return_value=True) as wb:
        r = H.run(["open_url", "https://github.com/"])
    wb.assert_called_once_with("https://github.com/", new=2)
    assert r["ok"]


def test_open_url_rejects_file_scheme_without_calling_browser():
    with patch("webbrowser.open") as wb:
        r = H.run(["open_url", "file:///etc/passwd"])
    wb.assert_not_called()
    assert not r["ok"] and "only http" in r["error"]


def test_open_url_reports_no_browser():
    with patch("webbrowser.open", return_value=False):
        assert "no default browser" in H.run(["open_url", "https://a.com"])["error"]


def test_window_close_posts_wm_close_on_single_match(user32):
    with patch.object(H, "_find_windows", return_value=[(42, "Untitled - Notepad")]):
        r = H.run(["window", "close", "notepad"])
    user32.PostMessageW.assert_called_once_with(42, H.WM_CLOSE, 0, 0)
    assert r["ok"] and r["window"] == "Untitled - Notepad"


def test_window_minimize_uses_showwindow(user32):
    with patch.object(H, "_find_windows", return_value=[(7, "Calc")]):
        assert H.run(["window", "minimize", "calc"])["ok"]
    user32.ShowWindow.assert_called_once_with(7, 6)


def test_window_ambiguous_refuses_and_lists(user32):
    with patch.object(H, "_find_windows", return_value=[(1, "A - Chrome"), (2, "B - Chrome")]):
        r = H.run(["window", "close", "chrome"])
    user32.PostMessageW.assert_not_called()
    assert not r["ok"] and "2 windows match" in r["error"] and len(r["matches"]) == 2


def test_window_not_found(user32):
    with patch.object(H, "_find_windows", return_value=[]):
        assert "no visible window" in H.run(["window", "close", "zzz"])["error"]


def test_lock_calls_lockworkstation(user32):
    assert H.run(["lock"])["ok"]
    user32.LockWorkStation.assert_called_once()


def test_lock_failure_has_error(user32):
    user32.LockWorkStation.return_value = 0
    assert "LockWorkStation failed" in H.run(["lock"])["error"]


def test_non_windows_gives_clear_error():
    with patch.object(sys, "platform", "linux"):
        r = H.run(["media", "next"])
    assert not r["ok"] and "only implemented for Windows" in r["error"]


def test_main_prints_json_and_exit_code(capsys):
    assert H.main(["bogus"]) == 1
    assert json.loads(capsys.readouterr().out)["ok"] is False


# ----------------------------------------------------------------------------- hub wrapper
@pytest.fixture(autouse=True)
def _devices():
    devices.reset_for_tests()
    yield
    devices.reset_for_tests()


def _hub_with_laptop():
    hub_id = devices.register_hub_self()
    ws = MagicMock()
    ws.send_json = AsyncMock()
    devices.register_agent("laptop-1", "Laptop", ws)
    return hub_id, ws


@pytest.mark.asyncio
async def test_hub_local_runs_helper_with_argv(monkeypatch):
    hub_id, _ = _hub_with_laptop()
    run_local = AsyncMock(return_value={"ok": True, "action": "play_pause"})
    monkeypatch.setattr(devtools, "_run_local", run_local)
    r = await devtools.run("media_control", {"action": "play_pause"}, hub_id)
    run_local.assert_awaited_once_with(["media", "play_pause"])
    assert r["ok"] and r["device"] == hub_id


@pytest.mark.asyncio
async def test_validation_error_never_reaches_a_device(monkeypatch):
    hub_id, ws = _hub_with_laptop()
    run_local = AsyncMock()
    monkeypatch.setattr(devtools, "_run_local", run_local)
    r = await devtools.run("open_url", {"url": "javascript:alert(1)", "target_device": "laptop-1"}, hub_id)
    assert not r["ok"] and "only http" in r["error"]
    run_local.assert_not_called()
    ws.send_json.assert_not_called()


@pytest.mark.asyncio
async def test_remote_device_gets_devtool_message_and_reply_routes_back():
    hub_id, ws = _hub_with_laptop()

    async def reply(msg):
        assert msg["type"] == "devtool" and msg["argv"] == ["volume", "set", "35"]
        from hub.tools import remote_exec
        remote_exec.resolve_exec_result(msg["request_id"], ws, {"ok": True, "level": 35,
                                                                "type": "exec_result",
                                                                "request_id": msg["request_id"]})
    ws.send_json.side_effect = reply
    r = await devtools.run("volume", {"action": "set", "level": 35, "target_device": "laptop-1"}, hub_id)
    assert r["ok"] and r["level"] == 35 and r["device"] == "laptop-1" and "request_id" not in r


@pytest.mark.asyncio
async def test_remote_timeout_mentions_agent_update(monkeypatch):
    hub_id, ws = _hub_with_laptop()
    monkeypatch.setattr(devtools, "HELPER_TIMEOUT_S", 0.05)
    monkeypatch.setattr(devtools, "REMOTE_BUFFER_S", 0)
    r = await devtools.run("lock_screen", {"target_device": "laptop-1"}, hub_id)
    assert not r["ok"] and "did not respond" in r["error"]


@pytest.mark.asyncio
async def test_unknown_device_error_lists_devices():
    hub_id, _ = _hub_with_laptop()
    r = await devtools.run("media_control", {"action": "next", "target_device": "ghost"}, hub_id)
    assert not r["ok"] and "ghost" in r["error"]


@pytest.mark.asyncio
async def test_failure_without_error_gets_one(monkeypatch):
    hub_id, _ = _hub_with_laptop()
    monkeypatch.setattr(devtools, "_run_local", AsyncMock(return_value={"ok": False}))
    r = await devtools.run("lock_screen", {}, hub_id)
    assert r["error"]


@pytest.mark.asyncio
async def test_defaults_to_hub_when_no_origin(monkeypatch):
    devices.register_hub_self()
    monkeypatch.setattr(devtools, "_run_local", AsyncMock(return_value={"ok": True}))
    assert (await devtools.run("media_control", {"action": "stop"}, None))["ok"]


@pytest.mark.asyncio
async def test_registry_dispatches_devtools(monkeypatch):
    hub_id, _ = _hub_with_laptop()
    monkeypatch.setattr(devtools, "_run_local", AsyncMock(return_value={"ok": True}))
    out = json.loads(await registry.async_dispatch("media_control", {"action": "next"}, None, hub_id))
    assert out["ok"]


@pytest.mark.asyncio
async def test_registry_gates_lock_and_close_without_approver():
    hub_id, _ = _hub_with_laptop()
    for tool, args in (("lock_screen", {}), ("window_action", {"title": "x", "action": "close"})):
        out = json.loads(await registry.async_dispatch(tool, args, None, hub_id))
        assert not out["ok"] and "nobody is connected to approve" in out["error"]


@pytest.mark.asyncio
async def test_registry_lock_runs_when_approved(monkeypatch):
    hub_id, _ = _hub_with_laptop()
    run_local = AsyncMock(return_value={"ok": True})
    monkeypatch.setattr(devtools, "_run_local", run_local)
    confirmer = AsyncMock(return_value=True)
    out = json.loads(await registry.async_dispatch("lock_screen", {}, None, hub_id, confirmer=confirmer))
    assert out["ok"] and confirmer.await_count == 1
    assert confirmer.await_args.args[0]["tool"] == "lock_screen"


# ----------------------------------------------------------------------------- agent side
@pytest.mark.asyncio
@pytest.mark.parametrize("argv", [None, [], "media next", ["a"] * 9, ["media", 1], ["x\x00"], ["x" * 3000]])
async def test_agent_rejects_bad_devtool_shape(argv):
    r = await agent.run_devtool(argv)
    assert not r["ok"] and r["error"]


@pytest.mark.asyncio
async def test_agent_runs_helper_via_exec_not_shell():
    # Real subprocess of the real helper, with a harmless invalid command: proves argv plumbing + JSON.
    r = await agent.run_devtool(["lock", "extra-arg-makes-it-invalid"])
    assert r["ok"] is False and "unrecognised" in r["error"]


@pytest.mark.asyncio
async def test_agent_handle_devtool_replies_with_exec_result():
    ws = MagicMock()
    ws.send = AsyncMock()
    with patch.object(agent, "run_devtool", AsyncMock(return_value={"ok": True, "action": "next"})):
        await agent.handle_message(ws, json.dumps({"type": "devtool", "request_id": "r1",
                                                    "argv": ["media", "next"]}))
    sent = json.loads(ws.send.await_args.args[0])
    assert sent["type"] == "exec_result" and sent["request_id"] == "r1" and sent["ok"] is True


@pytest.mark.asyncio
async def test_agent_ignores_devtool_without_request_id():
    ws = MagicMock()
    ws.send = AsyncMock()
    await agent.handle_message(ws, json.dumps({"type": "devtool", "argv": ["lock"]}))
    ws.send.assert_not_called()


# ------------------------------------------------------------------ ocr verb (W2-a): validated argv, fixed script, fake PowerShell
OCR_IMG = r"C:\Users\me\Pictures\a.png"


def test_ocr_build_argv_ok_and_roundtrip():
    assert H.build_argv("ocr_text", {"path": OCR_IMG}) == ["ocr", OCR_IMG, "auto"]
    argv = H.build_argv("ocr_text", {"path": OCR_IMG, "language": "en-US"})
    assert H.argv_to_call(argv) == ("ocr_text", {"path": OCR_IMG, "language": "en-US"})


def test_ocr_path_is_judged_as_a_windows_path_even_on_a_posix_hub(monkeypatch):
    monkeypatch.setattr(H, "os", SimpleNamespace(path=posixpath))   # the helper sees a Linux hub's os.path
    assert H.build_argv("ocr_text", {"path": OCR_IMG}) == ["ocr", OCR_IMG, "auto"]
    for bad in ("/home/me/a.png", "C:a.png", "rel/a.png"):
        with pytest.raises(H.HelperError):
            H.build_argv("ocr_text", {"path": bad})


@pytest.mark.parametrize("args", [
    {}, {"path": "rel/a.png"}, {"path": r"\\host\share\a.png"}, {"path": "//host/a.png"}, {"path": r"C:\a.png:ads"},
    {"path": r"C:\x\..\a.png"}, {"path": r"C:\a.txt"}, {"path": r"C:\a.svg"}, {"path": "C:\\a\x00.png"},
    {"path": r"C:\a*.png"}, {"path": OCR_IMG, "language": "xx"}, {"path": OCR_IMG, "language": "en-US; calc"},
])
def test_ocr_build_argv_rejects(args):
    with pytest.raises(H.HelperError):
        H.build_argv("ocr_text", args)


def test_ocr_run_rejects_a_forged_argv():
    for argv in (["ocr"], ["ocr", "rel.png", "auto"], ["ocr", OCR_IMG], ["ocr", OCR_IMG, "auto", "extra"]):
        assert H.run(argv)["ok"] is False


def _fake_ps(monkeypatch, tmp_path, *, stdout=b"", stderr=b"", code=0, timeout=False):
    img = tmp_path / "a.png"
    img.write_bytes(b"x" * 32)
    seen = {}

    def fake_run(cmd, **kw):
        import subprocess
        seen["cmd"], seen["env"], seen["kw"] = cmd, kw.get("env"), kw
        if timeout:
            raise subprocess.TimeoutExpired(cmd, 1)
        return subprocess.CompletedProcess(cmd, code, stdout, stderr)
    monkeypatch.setattr("sys.platform", "win32")
    monkeypatch.setattr("subprocess.run", fake_run)
    return str(img), seen


def test_ocr_runs_fixed_script_with_path_only_in_env(monkeypatch, tmp_path):
    path, seen = _fake_ps(monkeypatch, tmp_path, stdout=json.dumps({"text": "Hello", "lines": 1}).encode())
    r = H.do_ocr(path, "en-US")
    assert r == {"ok": True, "text": "Hello", "lines": 1, "language": "en-US", "truncated": False}
    assert seen["cmd"][-1] == H._OCR_PS and path not in " ".join(seen["cmd"])
    assert seen["env"]["IRIS_OCR_PATH"] == path and seen["env"]["IRIS_OCR_LANG"] == "en-US"
    assert "IRIS_TOKEN" not in seen["env"] and seen["kw"]["timeout"] == H.OCR_TIMEOUT_S
    assert "shell" not in seen["kw"] or not seen["kw"]["shell"]


def test_ocr_failures_are_reported(monkeypatch, tmp_path):
    path, _ = _fake_ps(monkeypatch, tmp_path, stderr=b"OCR language not installed\nstack", code=1)
    assert "language not installed" in H.do_ocr(path)["error"]
    path, _ = _fake_ps(monkeypatch, tmp_path, stdout=b"not json")
    assert "unreadable" in H.do_ocr(path)["error"]
    path, _ = _fake_ps(monkeypatch, tmp_path, timeout=True)
    assert "timed out" in H.do_ocr(path)["error"]
    path, _ = _fake_ps(monkeypatch, tmp_path, stdout=json.dumps({"text": "x" * (H.OCR_MAX_TEXT + 9), "lines": 1}).encode())
    assert H.do_ocr(path)["truncated"] is True


def test_ocr_refuses_missing_oversized_and_non_windows(monkeypatch, tmp_path):
    path, _ = _fake_ps(monkeypatch, tmp_path)
    assert H.do_ocr(str(tmp_path / "nope.png"))["ok"] is False
    monkeypatch.setattr(H, "OCR_MAX_BYTES", 8)
    assert "larger" in H.do_ocr(path)["error"]
    monkeypatch.setattr("sys.platform", "linux")
    assert "only available on Windows" in H.do_ocr(path)["error"]
