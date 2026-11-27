"""System info / control actions used by devtools_helper.py (process list/stop, network, battery,
power, settings, screenshot). Kept separate so the helper stays readable.

Everything here is invoked with an argv already validated by ``build_argv`` (and re-validated on the
device by ``argv_to_call`` -> ``build_argv``), never with a shell string. Windows-only pieces are
guarded so importing this module on any OS is safe.
"""
from __future__ import annotations

import json
import os
import re
import sys
import tempfile
import time
from pathlib import Path

SORT_KEYS = ("cpu", "memory")
SETTINGS = ("dark_mode", "do_not_disturb")
POWER_ACTIONS = ("sleep", "display_off")
MAX_TOP = 25
_PROC_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 ._()+-]{0,59}$")
# Never stopped, even when the user asks: stopping these hangs or blanks the machine (or cuts the link to
# the hub). The helper's own process and all of its ancestors (the hub / device agent) are protected too.
PROTECTED_PROCESSES = frozenset({
    "system", "system idle process", "registry", "memcompression", "memory compression", "secure system",
    "smss", "csrss", "wininit", "winlogon", "services", "lsass", "lsm", "svchost", "dwm", "fontdrvhost",
    "explorer", "sihost", "ctfmon", "audiodg", "spoolsv", "searchhost", "runtimebroker", "wudfhost",
    "msmpeng", "nissrv", "securityhealthservice", "taskhostw", "startmenuexperiencehost",
    "shellexperiencehost", "textinputhost", "lockapp", "logonui", "userinit", "dllhost", "conhost",
    "wlanext", "tailscaled", "tailscale-ipn", "tailscale",
})


class SysError(ValueError):
    """Bad input; the message is shown to the model as-is."""


def default_screens_dir() -> Path:
    """Where screenshot_save puts files when no path is given (also what `look` may open)."""
    return Path(tempfile.gettempdir()) / "iris-scratch" / "screens"


def _clean(text: object, what: str, limit: int) -> str:
    if not isinstance(text, str) or not text.strip():
        raise SysError(f"{what} is required")
    if len(text) > limit:
        raise SysError(f"{what} is too long (max {limit} characters)")
    if any(ord(c) < 32 or ord(c) == 127 for c in text):
        raise SysError(f"{what} contains control characters")
    return text.strip()


def _top(value: object) -> int:
    if value in (None, ""):
        return 8
    if isinstance(value, bool):
        raise SysError("limit must be a whole number")
    try:
        return max(1, min(MAX_TOP, int(float(value))))  # type: ignore[arg-type]
    except (TypeError, ValueError, OverflowError):
        raise SysError("limit must be a whole number") from None


def _on_off(value: object) -> str:
    if isinstance(value, bool):
        return "on" if value else "off"
    v = str(value).strip().lower()
    if v in ("on", "true", "yes", "1", "enable", "enabled", "dark"):
        return "on"
    if v in ("off", "false", "no", "0", "disable", "disabled", "light"):
        return "off"
    raise SysError("value must be 'on' or 'off' (dark_mode on = dark theme; do_not_disturb on = notifications muted)")


def is_protected(name: str) -> bool:
    low = name.strip().lower()
    low = low[:-4] if low.endswith(".exe") else low
    return low in PROTECTED_PROCESSES


def _process_stop_argv(a: dict) -> list[str]:
    pid, name = a.get("pid"), a.get("name")
    if pid not in (None, "") and name not in (None, ""):
        raise SysError("give either pid or name, not both")
    if pid not in (None, ""):
        if isinstance(pid, bool):
            raise SysError("pid must be a whole number")
        try:
            n = int(float(pid))  # type: ignore[arg-type]
        except (TypeError, ValueError, OverflowError):
            raise SysError("pid must be a whole number") from None
        if n <= 4 or n > 4_194_304:
            raise SysError("that pid is reserved by the system and cannot be stopped")
        return ["process_stop", "pid", str(n)]
    text = _clean(name, "name (or pid)", 60)
    if not _PROC_NAME.match(text):
        raise SysError("process name may only contain letters, digits, spaces and . _ - ( ) +")
    if is_protected(text):
        raise SysError(f"'{text}' is a protected system process and will not be stopped")
    return ["process_stop", "name", text]


def validate_screenshot_path(path: object) -> str:
    """A .png path inside the user's home or the temp folder."""
    text = _clean(path, "path", 400)
    if not text.lower().endswith(".png"):
        raise SysError("screenshot path must end in .png")
    if os.name != "nt" and re.match(r"[A-Za-z]:|\\\\", text):
        # a drive letter / UNC path would otherwise be read as an odd relative file name under home
        raise SysError("drive-letter and network paths only exist on Windows")
    try:
        p = Path(text).expanduser()
        p = p if p.is_absolute() else Path.home() / p
        p = p.resolve()
    except (OSError, ValueError) as e:
        raise SysError(f"invalid path: {e}") from None
    roots = [Path.home().resolve(), Path(tempfile.gettempdir()).resolve()]
    if not any(p == r or r in p.parents for r in roots):
        raise SysError("screenshots can only be saved inside the home or temp folder")
    return str(p)


TOOLS = ("process_list", "process_stop", "network_info", "battery_info", "power_action", "set_setting",
         "screenshot_save")


def build_argv(tool: str, a: dict) -> list[str]:
    if tool == "process_list":
        key = str(a.get("top_by") or "cpu").strip().lower()
        if key not in SORT_KEYS:
            raise SysError("top_by must be 'cpu' or 'memory'")
        return ["process_list", key, str(_top(a.get("limit")))]
    if tool == "process_stop":
        return _process_stop_argv(a)
    if tool == "network_info":
        return ["network"]
    if tool == "battery_info":
        return ["battery"]
    if tool == "power_action":
        action = str(a.get("action", "")).strip().lower()
        if action not in POWER_ACTIONS:
            raise SysError("action must be one of: " + ", ".join(POWER_ACTIONS))
        return ["power", action]
    if tool == "set_setting":
        setting = str(a.get("setting", "")).strip().lower()
        if setting not in SETTINGS:
            raise SysError("setting must be one of: " + ", ".join(SETTINGS))
        return ["setting", setting, _on_off(a.get("value"))]
    if tool == "screenshot_save":
        path = a.get("path")
        return ["screenshot"] if path in (None, "") else ["screenshot", validate_screenshot_path(path)]
    raise SysError(f"unknown system tool '{tool}'")


def argv_to_call(kind: str, rest: list[str]) -> tuple[str, dict] | None:
    """Inverse of build_argv for the system kinds; None when ``kind`` is not one of ours."""
    if kind == "process_list" and len(rest) == 2:
        return "process_list", {"top_by": rest[0], "limit": rest[1]}
    if kind == "process_stop" and len(rest) == 2 and rest[0] in ("pid", "name"):
        return "process_stop", {rest[0]: rest[1]}
    if kind == "network" and not rest:
        return "network_info", {}
    if kind == "battery" and not rest:
        return "battery_info", {}
    if kind == "power" and len(rest) == 1:
        return "power_action", {"action": rest[0]}
    if kind == "setting" and len(rest) == 2:
        return "set_setting", {"setting": rest[0], "value": rest[1]}
    if kind == "screenshot" and len(rest) <= 1:
        return "screenshot_save", ({"path": rest[0]} if rest else {})
    return None


KINDS = frozenset({"process_list", "process_stop", "network", "battery", "power", "setting", "screenshot"})


def run_kind(canon: list[str], user32=None) -> dict:
    kind = canon[0]
    if kind == "process_list":
        return do_process_list(canon[1], int(canon[2]))
    if kind == "process_stop":
        return do_process_stop(canon[1], canon[2])
    if kind == "network":
        return do_network()
    if kind == "battery":
        return do_battery()
    if kind == "power":
        return do_power(canon[1], user32)
    if kind == "setting":
        return do_setting(canon[1], canon[2])
    if kind == "screenshot":
        return do_screenshot(canon[1] if len(canon) > 1 else None)
    return {"ok": False, "error": "unrecognised helper command"}


# --------------------------------------------------------------------------- actions
def _psutil():
    try:
        import psutil
    except ImportError:
        raise OSError("psutil is not installed on this device (pip install psutil)") from None
    return psutil


def do_process_list(top_by: str, limit: int) -> dict:
    ps = _psutil()
    ncpu = ps.cpu_count() or 1
    procs = []
    for p in ps.process_iter(["pid", "name"]):
        try:
            p.cpu_percent(None)             # prime the counter
            procs.append(p)
        except (ps.NoSuchProcess, ps.AccessDenied):
            continue
    time.sleep(0.6)
    groups: dict[str, dict] = {}
    for p in procs:
        try:
            name = p.info.get("name") or "?"
            if name.lower() == "system idle process":
                continue
            cpu = p.cpu_percent(None) / ncpu
            mem = p.memory_info().rss
        except (ps.NoSuchProcess, ps.AccessDenied, OSError):
            continue
        g = groups.setdefault(name, {"name": name, "cpu_percent": 0.0, "memory_mb": 0.0, "count": 0, "pids": []})
        g["cpu_percent"] += cpu
        g["memory_mb"] += mem / (1024 * 1024)
        g["count"] += 1
        if len(g["pids"]) < 5:
            g["pids"].append(p.pid)
    key = "cpu_percent" if top_by == "cpu" else "memory_mb"
    ranked = sorted(groups.values(), key=lambda g: g[key], reverse=True)[:limit]
    for g in ranked:
        g["cpu_percent"] = round(g["cpu_percent"], 1)
        g["memory_mb"] = round(g["memory_mb"])
    vm = ps.virtual_memory()
    return {"ok": True, "sorted_by": top_by, "processes": ranked, "cpu_cores": ncpu,
            "memory_used_percent": vm.percent,
            "note": "processes with the same name are grouped; cpu_percent is of the whole machine"}


def own_chain() -> set[int]:
    chain = {os.getpid()}
    try:
        ps = _psutil()
        chain |= {p.pid for p in ps.Process(os.getpid()).parents()}
    except Exception:  # noqa: BLE001 - best effort; the own-pid check still protects this process
        pass
    return chain


def do_process_stop(kind: str, value: str) -> dict:
    ps = _psutil()
    protected_pids = own_chain()
    if kind == "pid":
        try:
            targets = [ps.Process(int(value))]
        except ps.NoSuchProcess:
            return {"ok": False, "error": f"no process with pid {value}"}
    else:
        want = value.strip().lower()
        want_exe = want if want.endswith(".exe") else want + ".exe"
        targets = [p for p in ps.process_iter(["pid", "name"]) if (p.info.get("name") or "").lower() in (want, want_exe)]
        if not targets:
            return {"ok": False, "error": f"no running process named '{value}'"}
    if len(targets) > 25:
        return {"ok": False, "error": f"{len(targets)} processes match '{value}'; refusing to stop that many "
                                      "(give a pid instead)"}
    stopped, skipped, failed = [], [], []
    for p in targets:
        try:
            name = p.name()
        except (ps.NoSuchProcess, ps.AccessDenied):
            name = "?"
        if p.pid in protected_pids:
            skipped.append(f"{name} ({p.pid}): that is IRIS itself or the program running it")
            continue
        if is_protected(name) or p.pid <= 4:
            skipped.append(f"{name} ({p.pid}): protected system process")
            continue
        try:
            p.terminate()
            try:
                p.wait(3)
            except ps.TimeoutExpired:
                p.kill()
                p.wait(2)
            stopped.append(f"{name} ({p.pid})")
        except ps.NoSuchProcess:
            stopped.append(f"{name} ({p.pid})")
        except ps.AccessDenied:
            failed.append(f"{name} ({p.pid}): access denied (needs administrator rights)")
        except Exception as e:  # noqa: BLE001 - report per process
            failed.append(f"{name} ({p.pid}): {type(e).__name__}")
    ok = bool(stopped) and not failed
    out = {"ok": ok, "stopped": stopped, "skipped": skipped, "failed": failed}
    if not ok:
        out["error"] = "; ".join(failed + skipped) or "nothing was stopped"
    return out


def _clean_text(text: str, limit: int = 32) -> str:
    return "".join(c for c in text if c.isprintable())[:limit].strip()


def _run_quiet(argv: list[str], timeout: float = 5.0) -> str:
    import subprocess
    try:
        r = subprocess.run(argv, capture_output=True, text=True, timeout=timeout, stdin=subprocess.DEVNULL,
                           encoding="utf-8", errors="replace")
    except (OSError, subprocess.SubprocessError):
        return ""
    return r.stdout or ""


def parse_netsh(out: str) -> dict:
    info: dict = {}
    for line in out.splitlines():
        if ":" not in line:
            continue
        k, _, v = line.partition(":")
        k, v = k.strip().lower(), v.strip()
        if k == "ssid":
            info["ssid"] = _clean_text(v)
        elif k == "state":
            info["state"] = v.lower()
        elif k == "signal":
            info["signal_percent"] = v
        elif k == "radio type":
            info["radio"] = v
        elif k == "name" and "interface" not in info:
            info["interface"] = v
    if not info:
        return {"connected": False, "note": "no Wi-Fi adapter reported (wired connection or no adapter)"}
    info["connected"] = info.get("state") == "connected"
    return info


def _wifi() -> dict:
    out = _run_quiet(["netsh", "wlan", "show", "interfaces"]) if sys.platform == "win32" else ""
    return parse_netsh(out)


def _internet() -> dict:
    import socket
    import threading
    res: dict = {}

    def tcp():
        t0 = time.monotonic()
        try:
            socket.create_connection(("1.1.1.1", 443), timeout=3).close()
            res["tcp"] = {"ok": True, "ms": round((time.monotonic() - t0) * 1000)}
        except OSError as e:
            res["tcp"] = {"ok": False, "error": type(e).__name__}

    def dns():
        try:
            socket.getaddrinfo("example.com", 443)
            res["dns"] = True
        except OSError:
            res["dns"] = False
    threads = [threading.Thread(target=tcp, daemon=True), threading.Thread(target=dns, daemon=True)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(4)
    return {"reachable": bool(res.get("tcp", {}).get("ok")), "dns_works": res.get("dns", False),
            "latency_ms": res.get("tcp", {}).get("ms")}


def parse_tailscale(raw: str) -> dict:
    try:
        data = json.loads(raw)
    except ValueError:
        return {"installed": True, "state": "unknown", "note": "tailscale did not answer (is it running?)"}
    me = data.get("Self") or {}
    peers = data.get("Peer") or {}
    return {"installed": True, "state": data.get("BackendState"), "ips": (me.get("TailscaleIPs") or [])[:2],
            "hostname": _clean_text(str(me.get("HostName") or ""), 40),
            "peers_online": sum(1 for p in peers.values() if isinstance(p, dict) and p.get("Online")),
            "peers_total": len(peers)}


def _tailscale() -> dict:
    import shutil
    exe = shutil.which("tailscale")
    if not exe and sys.platform == "win32":
        cand = Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Tailscale" / "tailscale.exe"
        exe = str(cand) if cand.is_file() else None
    if not exe:
        return {"installed": False}
    return parse_tailscale(_run_quiet([exe, "status", "--json"], timeout=6))


def do_network() -> dict:
    import socket
    ips = []
    try:
        ps = _psutil()
        stats = ps.net_if_stats()
        for name, addrs in ps.net_if_addrs().items():
            if name in stats and not stats[name].isup:
                continue
            for a in addrs:
                if a.family == socket.AF_INET and not a.address.startswith(("127.", "169.254.")):
                    ips.append({"interface": name, "ip": a.address})
    except OSError:
        pass
    return {"ok": True, "wifi": _wifi(), "ip_addresses": ips[:8], "internet": _internet(), "tailscale": _tailscale()}


def do_battery() -> dict:
    b = _psutil().sensors_battery()
    if b is None:
        return {"ok": True, "has_battery": False, "note": "no battery found (desktop or battery not reported)"}
    left = b.secsleft if isinstance(b.secsleft, (int, float)) and b.secsleft >= 0 else None
    return {"ok": True, "has_battery": True, "percent": round(b.percent), "plugged_in": bool(b.power_plugged),
            "minutes_left": round(left / 60) if left is not None else None}


def do_power(action: str, user32=None) -> dict:
    if sys.platform != "win32" and user32 is None:
        return {"ok": False, "error": "power actions are only implemented for Windows devices"}
    import ctypes
    if action == "display_off":
        # WM_SYSCOMMAND / SC_MONITORPOWER=2, posted (never blocks); any key or mouse move wakes it
        (user32 or ctypes.windll.user32).PostMessageW(0xFFFF, 0x0112, 0xF170, 2)  # type: ignore[attr-defined]
        return {"ok": True, "action": "display_off", "note": "the display is off; moving the mouse wakes it"}
    if not ctypes.windll.powrprof.SetSuspendState(0, 0, 0):  # type: ignore[attr-defined]
        return {"ok": False, "error": "the system refused to sleep"}
    return {"ok": True, "action": "sleep", "note": "the device is going to sleep"}


_PERSONALIZE = r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize"
_PUSH = r"Software\Microsoft\Windows\CurrentVersion\PushNotifications"


def _reg_get(path: str, name: str, default: int) -> int:
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, path) as k:
            return int(winreg.QueryValueEx(k, name)[0])
    except OSError:
        return default


def _reg_set(path: str, name: str, value: int) -> None:
    import winreg
    with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, path, 0, winreg.KEY_SET_VALUE) as k:
        winreg.SetValueEx(k, name, 0, winreg.REG_DWORD, value)


def do_setting(setting: str, value: str) -> dict:
    if sys.platform != "win32":
        return {"ok": False, "error": "settings can only be changed on Windows devices"}
    on = value == "on"
    if setting == "dark_mode":
        before = _reg_get(_PERSONALIZE, "AppsUseLightTheme", 1) == 0
        for name in ("AppsUseLightTheme", "SystemUsesLightTheme"):
            _reg_set(_PERSONALIZE, name, 0 if on else 1)
        try:   # tell running apps the theme changed
            import ctypes
            ctypes.windll.user32.SendMessageTimeoutW(0xFFFF, 0x001A, 0, "ImmersiveColorSet", 2, 1000, None)  # type: ignore[attr-defined]
        except Exception:  # noqa: BLE001 - cosmetic broadcast only
            pass
        return {"ok": True, "setting": "dark_mode", "now": "on" if on else "off", "was": "on" if before else "off",
                "undo": f"set dark_mode {'off' if on else 'on'}"}
    before = _reg_get(_PUSH, "ToastEnabled", 1) == 0
    _reg_set(_PUSH, "ToastEnabled", 0 if on else 1)
    return {"ok": True, "setting": "do_not_disturb", "now": "on" if on else "off", "was": "on" if before else "off",
            "note": "banner notifications are " + ("muted" if on else "enabled"),
            "undo": f"set do_not_disturb {'off' if on else 'on'}"}


def live_flag_path() -> Path:
    """The file the IRIS desktop app keeps while a live tile is on screen (its userData dir, written by main.js)."""
    if os.name == "nt":
        base = Path(os.environ.get("APPDATA") or Path.home() / "AppData" / "Roaming")
    elif sys.platform == "darwin":
        base = Path.home() / "Library" / "Application Support"
    else:
        base = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    return base / "IRIS" / "live_active.json"


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":  # os.kill(pid, 0) would TERMINATE the process on Windows: ask the OS politely instead
        import ctypes
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return False
        try:
            code = ctypes.c_ulong()
            return bool(kernel32.GetExitCodeProcess(handle, ctypes.byref(code))) and code.value == 259  # STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except PermissionError:
        return True
    except (OSError, ValueError, OverflowError):
        return False
    return True


def live_view_refusal() -> dict | None:
    """Refusal dict while the desktop app reports a live tile (flag file naming a still-running app); a stale flag
    from a crashed app (dead pid) or an unreadable one does not block."""
    try:
        pid = int(json.loads(live_flag_path().read_text(encoding="utf-8")).get("pid"))
    except (OSError, ValueError, TypeError, AttributeError):
        return None
    if not _pid_alive(pid):
        return None
    return {"ok": False, "live_view_active": True,
            "error": "A live view is on screen, so IRIS will not take a screenshot. Close the live view first."}


def do_screenshot(path: str | None = None) -> dict:
    refusal = live_view_refusal()
    if refusal:
        return refusal
    try:
        from PIL import ImageGrab
    except ImportError:
        return {"ok": False, "error": "screenshots need Pillow on this device (pip install pillow)"}
    if path:
        target = Path(validate_screenshot_path(path))
    else:
        d = default_screens_dir()
        d.mkdir(parents=True, exist_ok=True)
        if os.name != "nt":
            try:
                os.chmod(d, 0o700)   # screen contents: never world-readable in a shared /tmp
            except OSError:
                pass
        old = sorted(d.glob("iris-screenshot-*.png"), key=lambda x: x.stat().st_mtime, reverse=True)
        for stale in old[20:]:
            try:
                stale.unlink()
            except OSError:
                pass
        target = d / f"iris-screenshot-{int(time.time())}-{os.getpid()}.png"
    if target.exists():
        return {"ok": False, "error": f"{target} already exists; choose another name (nothing was overwritten)"}
    if not target.parent.is_dir():
        return {"ok": False, "error": f"folder does not exist: {target.parent}"}
    img = ImageGrab.grab(all_screens=True)
    img.convert("RGB").save(target, format="PNG")
    return {"ok": True, "path": str(target), "width": img.width, "height": img.height,
            "note": "saved on that device; pass this path as image_path to `look` to have it described"}
