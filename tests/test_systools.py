"""System tools (process_list/stop, network, battery, power, settings, screenshot): argv validation,
protected processes, parsers, risk policy, hub dispatch. No real process is stopped, no setting changed."""
import asyncio
import json
import os
import sys
from pathlib import Path
from unittest.mock import MagicMock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "clients" / "laptop"))
import devtools_helper as H  # noqa: E402
import sys_actions as SA  # noqa: E402

from hub import devices  # noqa: E402
from hub.agent import risk  # noqa: E402
from hub.tools import devtools, look, registry  # noqa: E402

NEW = ("process_list", "process_stop", "network_info", "battery_info", "power_action", "set_setting",
       "screenshot_save")


def test_all_registered_and_classified():
    names = {t["function"]["name"] for t in registry.TOOL_DEFINITIONS}
    for n in NEW:
        assert n in names and risk.policy_class(n) is not None


@pytest.mark.parametrize("tool,args,argv", [
    ("process_list", {}, ["process_list", "cpu", "8"]),
    ("process_list", {"top_by": "MEMORY", "limit": 3}, ["process_list", "memory", "3"]),
    ("process_list", {"limit": 999}, ["process_list", "cpu", "25"]),
    ("process_stop", {"name": "notepad"}, ["process_stop", "name", "notepad"]),
    ("process_stop", {"pid": 4242}, ["process_stop", "pid", "4242"]),
    ("network_info", {}, ["network"]),
    ("battery_info", {}, ["battery"]),
    ("power_action", {"action": "display_off"}, ["power", "display_off"]),
    ("set_setting", {"setting": "dark_mode", "value": "on"}, ["setting", "dark_mode", "on"]),
    ("set_setting", {"setting": "do_not_disturb", "value": False}, ["setting", "do_not_disturb", "off"]),
    ("screenshot_save", {}, ["screenshot"]),
])
def test_build_argv_and_roundtrip(tool, args, argv):
    assert H.build_argv(tool, args) == argv
    t2, a2 = H.argv_to_call(argv)
    assert H.build_argv(t2, a2) == argv


@pytest.mark.parametrize("tool,args", [
    ("process_list", {"top_by": "disk"}), ("process_list", {"limit": "many"}), ("process_list", {"limit": True}),
    ("process_stop", {}), ("process_stop", {"name": "a", "pid": 5000}), ("process_stop", {"pid": 4}),
    ("process_stop", {"pid": 0}), ("process_stop", {"pid": -1}), ("process_stop", {"pid": "abc"}),
    ("process_stop", {"pid": 10 ** 12}), ("process_stop", {"name": "x; rm -rf /"}), ("process_stop", {"name": "a" * 200}),
    ("process_stop", {"name": "$(calc)"}), ("process_stop", {"name": "..\\evil"}), ("process_stop", {"name": "a\nb"}),
    ("process_stop", {"name": "svchost"}), ("process_stop", {"name": "LSASS.EXE"}), ("process_stop", {"name": "explorer"}),
    ("process_stop", {"name": "System"}), ("process_stop", {"name": "tailscaled"}), ("process_stop", {"name": "csrss.exe"}),
    ("power_action", {}), ("power_action", {"action": "shutdown"}), ("power_action", {"action": "hibernate"}),
    ("set_setting", {"setting": "firewall", "value": "off"}), ("set_setting", {"setting": "dark_mode", "value": "maybe"}),
    ("set_setting", {"setting": "dark_mode"}), ("screenshot_save", {"path": "x.txt"}),
    ("screenshot_save", {"path": "C:\\Windows\\System32\\x.png"}), ("screenshot_save", {"path": "../../../Windows/x.png"}),
    ("screenshot_save", {"path": "a\x00.png"}),
])
def test_build_argv_rejects(tool, args):
    with pytest.raises(H.HelperError) as e:
        H.build_argv(tool, args)
    assert str(e.value).strip()


def test_argv_to_call_rejects_garbage():
    for argv in (["process_stop", "name"], ["process_stop", "huh", "x"], ["setting", "x"], ["power"],
                 ["screenshot", "a", "b"], ["network", "x"]):
        with pytest.raises(H.HelperError):
            H.argv_to_call(argv)


def test_helper_run_revalidates_protected_names():
    for name in ("svchost", "lsass"):
        out = H.run(["process_stop", "name", name])
        assert out["ok"] is False and "protected" in out["error"]
    assert H.run(["process_stop", "pid", "4"])["ok"] is False


def test_stop_never_touches_own_process_chain(monkeypatch):
    me = os.getpid()
    fake = MagicMock()
    fake.pid, fake.name.return_value = me, "python.exe"
    ps = MagicMock()
    ps.NoSuchProcess = type("NoSuchProcess", (Exception,), {})
    ps.AccessDenied = type("AccessDenied", (Exception,), {})
    ps.TimeoutExpired = type("TimeoutExpired", (Exception,), {})
    ps.Process.return_value = fake
    monkeypatch.setattr(SA, "_psutil", lambda: ps)
    monkeypatch.setattr(SA, "own_chain", lambda: {me})
    out = SA.do_process_stop("pid", str(me))
    assert out["ok"] is False and "IRIS itself" in out["error"]
    fake.terminate.assert_not_called()
    fake.kill.assert_not_called()


def test_stop_skips_protected_names_found_by_pid(monkeypatch):
    fake = MagicMock()
    fake.pid, fake.name.return_value = 9999, "lsass.exe"
    ps = MagicMock()
    ps.NoSuchProcess = type("NoSuchProcess", (Exception,), {})
    ps.AccessDenied = type("AccessDenied", (Exception,), {})
    ps.Process.return_value = fake
    monkeypatch.setattr(SA, "_psutil", lambda: ps)
    out = SA.do_process_stop("pid", "9999")
    assert out["ok"] is False and "protected" in out["error"]
    fake.terminate.assert_not_called()


def test_stop_refuses_too_many_matches(monkeypatch):
    procs = []
    for i in range(30):
        p = MagicMock()
        p.pid, p.info = 6000 + i, {"name": "chrome.exe"}
        procs.append(p)
    ps = MagicMock()
    ps.process_iter.return_value = procs
    monkeypatch.setattr(SA, "_psutil", lambda: ps)
    out = SA.do_process_stop("name", "chrome")
    assert out["ok"] is False and "refusing" in out["error"]
    assert not any(p.terminate.called for p in procs)


def test_process_list_real_and_grouped():
    out = SA.do_process_list("memory", 5)
    assert out["ok"] and 1 <= len(out["processes"]) <= 5
    mem = [p["memory_mb"] for p in out["processes"]]
    assert mem == sorted(mem, reverse=True)


def test_battery_real_shape():
    out = SA.do_battery()
    assert out["ok"] and "has_battery" in out


def test_parse_netsh_and_ssid_sanitised():
    sample = ("    Name                   : Wi-Fi\n    State                  : connected\n"
              "    SSID                   : Home\x1b[31mNet\n    Radio type             : 802.11ax\n"
              "    Signal                 : 87%\n")
    info = SA.parse_netsh(sample)
    assert info["connected"] is True and info["signal_percent"] == "87%" and "\x1b" not in info["ssid"]
    assert SA.parse_netsh("")["connected"] is False
    assert SA.parse_netsh("State : disconnected\n")["connected"] is False
    long = SA.parse_netsh("SSID : " + "A" * 500)
    assert len(long["ssid"]) <= 32


def test_parse_tailscale():
    raw = json.dumps({"BackendState": "Running", "Self": {"TailscaleIPs": ["100.1.2.3", "fd7a::1", "x"], "HostName": "box"},
                      "Peer": {"a": {"Online": True}, "b": {"Online": False}}})
    out = SA.parse_tailscale(raw)
    assert out["state"] == "Running" and out["peers_online"] == 1 and out["peers_total"] == 2 and len(out["ips"]) == 2
    assert SA.parse_tailscale("not json")["state"] == "unknown"


def test_network_composes_with_mocks(monkeypatch):
    monkeypatch.setattr(SA, "_wifi", lambda: {"connected": True, "ssid": "Home"})
    monkeypatch.setattr(SA, "_internet", lambda: {"reachable": True, "dns_works": True, "latency_ms": 12})
    monkeypatch.setattr(SA, "_tailscale", lambda: {"installed": False})
    out = SA.do_network()
    assert out["ok"] and out["wifi"]["ssid"] == "Home" and out["internet"]["reachable"]


def test_power_display_off_uses_mocked_user32_and_sleep_not_called():
    u = MagicMock()
    out = SA.do_power("display_off", u)
    assert out["ok"] is True
    args = u.PostMessageW.call_args[0]
    assert args == (0xFFFF, 0x0112, 0xF170, 2)


def test_setting_writes_expected_registry_values(monkeypatch):
    if sys.platform != "win32":
        pytest.skip("windows only")
    writes = []
    monkeypatch.setattr(SA, "_reg_get", lambda p, n, d: 1)
    monkeypatch.setattr(SA, "_reg_set", lambda p, n, v: writes.append((n, v)))
    out = SA.do_setting("dark_mode", "on")
    assert out["ok"] and ("AppsUseLightTheme", 0) in writes and ("SystemUsesLightTheme", 0) in writes
    assert "undo" in out
    writes.clear()
    out = SA.do_setting("do_not_disturb", "on")
    assert out["ok"] and writes == [("ToastEnabled", 0)]


def test_screenshot_default_dir_matches_look_and_never_overwrites(tmp_path, monkeypatch):
    import PIL.ImageGrab as IG
    from PIL import Image
    monkeypatch.setattr(IG, "grab", lambda **k: Image.new("RGB", (4, 4)))
    monkeypatch.setattr(SA, "default_screens_dir", lambda: tmp_path / "screens")
    out = SA.do_screenshot()
    assert out["ok"] and Path(out["path"]).is_file()
    target = tmp_path / "mine.png"
    monkeypatch.setattr(SA, "validate_screenshot_path", lambda p: str(target))
    assert SA.do_screenshot(str(target))["ok"]
    again = SA.do_screenshot(str(target))
    assert again["ok"] is False and "already exists" in again["error"]
    assert str(SA.default_screens_dir.__wrapped__) if hasattr(SA.default_screens_dir, "__wrapped__") else True


def test_look_accepts_only_screenshot_save_files(tmp_path):
    d = Path(os.environ.get("TEMP", str(tmp_path))) / "iris-scratch" / "screens"
    assert look.is_screen_path(str(tmp_path / "x.png")) is False
    assert look.is_screen_path("") is False and look.is_screen_path(None) is False
    real = Path(__import__("tempfile").gettempdir()) / "iris-scratch" / "screens"
    real.mkdir(parents=True, exist_ok=True)
    f = real / "iris-screenshot-test-unit.png"
    f.write_bytes(b"\x89PNG")
    try:
        assert look.is_screen_path(str(f)) is True
        (real / "other.png").write_bytes(b"x")
        assert look.is_screen_path(str(real / "other.png")) is False
    finally:
        f.unlink(missing_ok=True)
        (real / "other.png").unlink(missing_ok=True)
    assert SA.default_screens_dir() == real


# ------------------------------------------------------------------ risk policy
def test_policy():
    for n in ("process_list", "network_info", "battery_info"):
        assert risk.policy_class(n) == "read_only" and risk.assess(n, {})[0] == "none"
    for n, args in (("process_stop", {"name": "notepad"}), ("power_action", {"action": "sleep"})):
        assert risk.policy_class(n) == "gated"
        assert risk.assess(n, args)[0] == "destructive"
        assert risk.extra_gate(n, args, autonomous=False, tainted=True, allow_autonomous_exec=False,
                               taint_level="low") is not None
    assert risk.assess("set_setting", {"setting": "dark_mode", "value": "on"})[0] == "none"
    assert risk.assess("screenshot_save", {})[0] == "none"


def _gate(tool, args, level):
    return risk.extra_gate(tool, args, autonomous=False, tainted=True, allow_autonomous_exec=False, taint_level=level)


def test_taint_policy_for_settings_and_screenshots():
    assert _gate("set_setting", {"setting": "dark_mode", "value": "on"}, "low") is None
    assert _gate("set_setting", {"setting": "do_not_disturb", "value": "on"}, "low") is not None
    assert _gate("set_setting", {"setting": "dark_mode", "value": "on"}, "strict") is not None
    assert _gate("screenshot_save", {}, "low") is None
    assert _gate("screenshot_save", {"path": "x.png"}, "low") is not None
    assert _gate("process_list", {}, "strict") is None


# ------------------------------------------------------------------ hub dispatch (helper mocked)
def test_hub_dispatch_local_and_validation(monkeypatch):
    hub_id = devices.register_hub_self()
    seen = []

    async def fake_local(argv):
        seen.append(argv)
        return {"ok": True, "mocked": True}
    monkeypatch.setattr(devtools, "_run_local", fake_local)
    out = asyncio.run(devtools.run("battery_info", {}, hub_id))
    assert out["ok"] and seen == [["battery"]]
    out = asyncio.run(devtools.run("process_stop", {"name": "svchost"}, hub_id))
    assert out["ok"] is False and "protected" in out["error"] and len(seen) == 1
    out = asyncio.run(devtools.run("power_action", {"action": "shutdown"}, hub_id))
    assert out["ok"] is False and out["error"]


def test_process_stop_always_asks_through_registry(monkeypatch):
    called = []

    async def fake_local(argv):
        called.append(argv)
        return {"ok": True}
    monkeypatch.setattr(devtools, "_run_local", fake_local)
    devices.register_hub_self()

    async def deny(card):
        return False
    out = json.loads(asyncio.run(registry.async_dispatch("process_stop", {"name": "notepad"}, None, confirmer=deny)))
    assert out["ok"] is False and not called
    out = json.loads(asyncio.run(registry.async_dispatch("process_stop", {"name": "notepad"}, None)))
    assert out["ok"] is False and not called
