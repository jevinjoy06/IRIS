"""Device context sensor: foreground window, process, idle time, clipboard.

Polled every few seconds; a `context` message is sent over the agent websocket
only when something changed, plus a heartbeat so the hub can tell "unchanged"
from "dead". Windows-only via ctypes; elsewhere it degrades to a no-op.

Privacy: the clipboard preview and window title are dropped when the foreground
app matches the denylist (config key `context_privacy_apps`), and the whole
sensor can be disabled with `"context_sensor": false`.
"""
from __future__ import annotations

import asyncio
from collections import OrderedDict
import hashlib
import json
import sys
import time
from typing import Any, Awaitable, Callable

POLL_INTERVAL_S = 3.0
HEARTBEAT_S = 60.0
PREVIEW_MAX = 80
WINDOW_MAX = 200
PROCESS_MAX = 80

DEFAULT_PRIVACY_APPS = [
    "1password", "bitwarden", "keepass", "lastpass", "dashlane", "enpass",
    "nordpass", "roboform", "keeper", "proton pass",
    "bank", "paypal", "venmo", "wallet", "chase", "wells fargo", "schwab",
    "fidelity", "vanguard", "coinbase", "binance",
]


# ---------------------------------------------------------------- Win32 reads

def _win_foreground() -> tuple[str, str]:
    """Return (window_title, process_name) of the foreground window."""
    import ctypes
    from ctypes import wintypes

    user32 = ctypes.windll.user32
    hwnd = user32.GetForegroundWindow()
    if not hwnd:
        return "", ""
    length = user32.GetWindowTextLengthW(hwnd)
    buf = ctypes.create_unicode_buffer(length + 1)
    user32.GetWindowTextW(hwnd, buf, length + 1)
    pid = wintypes.DWORD(0)
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    process = ""
    try:
        import psutil

        process = psutil.Process(pid.value).name()
    except Exception:  # process gone / access denied: the title alone is still useful
        process = ""
    return buf.value, process


def _win_idle_seconds() -> int:
    import ctypes

    class LASTINPUTINFO(ctypes.Structure):
        _fields_ = [("cbSize", ctypes.c_uint), ("dwTime", ctypes.c_uint)]

    info = LASTINPUTINFO()
    info.cbSize = ctypes.sizeof(LASTINPUTINFO)
    if not ctypes.windll.user32.GetLastInputInfo(ctypes.byref(info)):
        return 0
    tick = ctypes.windll.kernel32.GetTickCount() & 0xFFFFFFFF
    millis = (tick - info.dwTime) & 0xFFFFFFFF
    return int(millis // 1000)


def _win_fullscreen() -> bool | None:
    """True when the foreground window covers its whole monitor (game, video, presentation). None = unknown."""
    try:
        import ctypes
        from ctypes import wintypes

        user32 = ctypes.windll.user32
        hwnd = user32.GetForegroundWindow()
        if not hwnd:
            return False
        cls = ctypes.create_unicode_buffer(64)
        user32.GetClassNameW(hwnd, cls, 64)
        if cls.value in ("Progman", "WorkerW", "Shell_TrayWnd"):  # the desktop itself is not "fullscreen"
            return False
        rect = wintypes.RECT()
        if not user32.GetWindowRect(hwnd, ctypes.byref(rect)):
            return None

        class MONITORINFO(ctypes.Structure):
            _fields_ = [("cbSize", wintypes.DWORD), ("rcMonitor", wintypes.RECT), ("rcWork", wintypes.RECT),
                        ("dwFlags", wintypes.DWORD)]

        mon = user32.MonitorFromWindow(hwnd, 2)  # MONITOR_DEFAULTTONEAREST
        info = MONITORINFO()
        info.cbSize = ctypes.sizeof(MONITORINFO)
        if not mon or not user32.GetMonitorInfoW(mon, ctypes.byref(info)):
            return None
        m = info.rcMonitor
        return (rect.left <= m.left and rect.top <= m.top and rect.right >= m.right and rect.bottom >= m.bottom)
    except Exception:  # noqa: BLE001 - best effort: unknown is not "false"
        return None


def _win_locked() -> bool | None:
    """True when the input desktop is not ours (lock screen / secure desktop). None = unknown."""
    try:
        import ctypes

        user32 = ctypes.windll.user32
        desk = user32.OpenInputDesktop(0, False, 0x0100)  # DESKTOP_SWITCHDESKTOP
        if not desk:
            return True
        user32.CloseDesktop(desk)
        return False
    except Exception:  # noqa: BLE001
        return None


def _win_mic_in_use() -> bool | None:
    """True when some app currently has the microphone open (Windows capability-access consent store)."""
    try:
        import winreg

        base = r"Software\Microsoft\Windows\CurrentVersion\CapabilityAccessManager\ConsentStore\microphone"
        found_any = False
        for root in (base, base + r"\NonPackaged"):
            try:
                key = winreg.OpenKey(winreg.HKEY_CURRENT_USER, root)
            except OSError:
                continue
            with key:
                i = 0
                while True:
                    try:
                        name = winreg.EnumKey(key, i)
                    except OSError:
                        break
                    i += 1
                    if name == "NonPackaged":
                        continue
                    try:
                        with winreg.OpenKey(key, name) as sub:
                            found_any = True
                            if winreg.QueryValueEx(sub, "LastUsedTimeStop")[0] == 0:
                                return True
                    except OSError:
                        continue
        return False if found_any else None
    except Exception:  # noqa: BLE001
        return None


def read_presence() -> dict[str, Any]:
    """fullscreen / mic_in_use / locked as booleans; a fact that cannot be read is simply absent."""
    out: dict[str, Any] = {}
    for key, fn in (("fullscreen", _win_fullscreen), ("mic_in_use", _win_mic_in_use), ("locked", _win_locked)):
        val = fn()
        if isinstance(val, bool):
            out[key] = val
    return out


def _win_clipboard_sensitive() -> bool:
    """True if the clipboard carries password-manager exclusion markers.

    Fails closed: any error while checking counts as sensitive.
    """
    try:
        import ctypes
        from ctypes import wintypes

        user32, kernel32 = ctypes.windll.user32, ctypes.windll.kernel32
        user32.RegisterClipboardFormatW.argtypes = [wintypes.LPCWSTR]
        user32.RegisterClipboardFormatW.restype = wintypes.UINT
        user32.IsClipboardFormatAvailable.argtypes = [wintypes.UINT]
        exclude = user32.RegisterClipboardFormatW("ExcludeClipboardContentFromMonitorProcessing")
        history = user32.RegisterClipboardFormatW("CanIncludeInClipboardHistory")
        if user32.IsClipboardFormatAvailable(exclude):
            return True
        if not user32.IsClipboardFormatAvailable(history):
            return False
        # Format present: a DWORD value of 0 means "do not include" (sensitive).
        user32.GetClipboardData.argtypes = [wintypes.UINT]
        user32.GetClipboardData.restype = wintypes.HANDLE
        kernel32.GlobalLock.argtypes = [wintypes.HANDLE]
        kernel32.GlobalLock.restype = ctypes.c_void_p
        kernel32.GlobalUnlock.argtypes = [wintypes.HANDLE]
        if not user32.OpenClipboard(None):
            return True
        try:
            handle = user32.GetClipboardData(history)
            if not handle:
                return True
            ptr = kernel32.GlobalLock(handle)
            if not ptr:
                return True
            try:
                return ctypes.c_uint32.from_address(ptr).value == 0
            finally:
                kernel32.GlobalUnlock(handle)
        finally:
            user32.CloseClipboard()
    except Exception:
        return True


def _read_clipboard_text() -> str | None:
    try:
        import pyperclip

        text = pyperclip.paste()
    except Exception:  # pyperclip missing or clipboard locked
        return None
    return text if isinstance(text, str) and text else None


# ------------------------------------------------------------------- logic

def is_private_app(window: str, process: str, denylist: list[str]) -> bool:
    hay = f"{window} {process}".lower()
    return any(isinstance(p, str) and p.strip() and p.strip().lower() in hay for p in denylist)


PRIVATE_COOLDOWN_S = 60.0
MAX_REDACTED_HASHES = 256


class PrivacyState:
    """Remembers clipboard contents seen while a private app was foreground."""

    def __init__(self) -> None:
        self.redacted: "OrderedDict[str, None]" = OrderedDict()  # LRU
        self.last_private: float | None = None

    def note_private(self, digest: str | None, now: float) -> None:
        self.last_private = now
        if digest:
            self.add(digest)

    def add(self, digest: str) -> None:
        self.redacted[digest] = None
        self.redacted.move_to_end(digest)
        while len(self.redacted) > MAX_REDACTED_HASHES:
            self.redacted.popitem(last=False)  # evict only the least recently used

    def is_redacted(self, digest: str) -> bool:
        """Membership check that refreshes recency (an in-use secret stays)."""
        if digest in self.redacted:
            self.redacted.move_to_end(digest)
            return True
        return False

    def in_cooldown(self, now: float) -> bool:
        return self.last_private is not None and now - self.last_private < PRIVATE_COOLDOWN_S


def build_context(
    window: str,
    process: str,
    idle_s: int,
    clipboard: str | None,
    privacy_apps: list[str],
    *,
    preview_enabled: bool = False,
    sensitive_clipboard: bool = False,
    state: PrivacyState | None = None,
    now: float = 0.0,
    health: dict[str, Any] | None = None,
    presence: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Assemble the context message.

    Clipboard handling is hash-only unless `preview_enabled`. Hash and preview
    are both withheld when the clipboard is, or was recently, private: copied
    while a private app was foreground (remembered by hash so it stays redacted
    after switching apps), flagged by the OS sensitive-content markers, or
    within PRIVATE_COOLDOWN_S of any private app being active (preview only).
    """
    state = state if state is not None else PrivacyState()
    private = is_private_app(window, process, privacy_apps)
    digest = None
    if clipboard:
        digest = hashlib.sha256(clipboard.encode("utf-8", "replace")).hexdigest()[:16]
    if private:
        state.note_private(digest, now)
    elif sensitive_clipboard and digest:
        state.add(digest)
    redact = bool(digest) and (private or sensitive_clipboard or state.is_redacted(digest))
    clip_hash = None if redact else digest
    clip_preview = None
    if clipboard and preview_enabled and not redact and not state.in_cooldown(now):
        clip_preview = " ".join(clipboard.split())[:PREVIEW_MAX]
    out = {
        "type": "context",
        "window": "" if private else window[:WINDOW_MAX],
        "process": process[:PROCESS_MAX],
        "idle_s": max(0, int(idle_s)),
        "clipboard_hash": clip_hash,
        "clipboard_preview": clip_preview,
    }
    for k in ("battery_percent", "plugged", "disk_free_pct"):  # optional device health (old hubs ignore it)
        if health and health.get(k) is not None:
            out[k] = health[k]
    for k in ("fullscreen", "mic_in_use", "locked"):  # presence facts: booleans only (old hubs ignore them)
        if presence and isinstance(presence.get(k), bool):
            out[k] = presence[k]
    return out


HEALTH_EVERY_S = 60.0


def read_health(psutil_mod: Any = None) -> dict[str, Any]:
    """Battery and system-disk headroom via psutil. Best effort: any missing piece is just absent
    (a desktop has no battery; psutil may not be installed)."""
    out: dict[str, Any] = {}
    try:
        ps = psutil_mod
        if ps is None:
            import psutil as ps  # noqa: PLC0415 - optional dependency
        batt = ps.sensors_battery()
        if batt is not None and batt.percent is not None:
            out["battery_percent"] = round(float(batt.percent), 1)
            out["plugged"] = bool(batt.power_plugged)
        root = "C:\\" if sys.platform == "win32" else "/"
        usage = ps.disk_usage(root)
        out["disk_free_pct"] = round(100.0 - float(usage.percent), 1)
    except Exception:  # noqa: BLE001 - health is optional garnish on the context frame
        pass
    return out


def _signature(ctx: dict[str, Any]) -> tuple:
    # idle_s changes every poll; only the coarse bucket counts as a change so
    # it does not force a send every 3 s (0 = active, then 30 s buckets).
    idle = ctx["idle_s"]
    return (ctx["window"], ctx["process"], idle // 30 if idle >= 30 else 0, ctx["clipboard_hash"],
            ctx.get("fullscreen"), ctx.get("mic_in_use"), ctx.get("locked"))


class ContextSensor:
    """Polls a reader and sends on change / heartbeat. Dependencies injectable."""

    def __init__(
        self,
        send: Callable[[str], Awaitable[None]],
        read: Callable[[], dict[str, Any]],
        interval: float = POLL_INTERVAL_S,
        heartbeat: float = HEARTBEAT_S,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._send = send
        self._read = read
        self.interval = interval
        self.heartbeat = heartbeat
        self._clock = clock
        self._last_sig: tuple | None = None
        self._last_sent: float | None = None

    async def tick(self) -> bool:
        """One poll. Returns True if a message was sent."""
        try:
            ctx = self._read()
        except Exception as e:  # a flaky Win32 call must not kill the agent
            print(f"Context read failed: {e}")
            return False
        now = self._clock()
        sig = _signature(ctx)
        due = self._last_sent is None or now - self._last_sent >= self.heartbeat
        if sig == self._last_sig and not due:
            return False
        await self._send(json.dumps(ctx))
        self._last_sig = sig
        self._last_sent = now
        return True

    async def run(self) -> None:
        """Poll forever. A closed connection ends the loop (caller reconnects)."""
        while True:
            try:
                await self.tick()
            except asyncio.CancelledError:
                raise
            except Exception as e:  # send failed: connection is gone
                print(f"Context sensor stopping: {e}")
                return
            await asyncio.sleep(self.interval)


def make_reader(config: dict) -> Callable[[], dict[str, Any]] | None:
    """Return a reader for this platform, or None when disabled/unsupported."""
    if config.get("context_sensor") is False:
        return None
    if sys.platform != "win32":
        return None
    denylist = config.get("context_privacy_apps")
    if not isinstance(denylist, list):
        denylist = DEFAULT_PRIVACY_APPS

    preview_enabled = config.get("context_clipboard_preview") is True  # opt-in
    state = PrivacyState()
    health_cache: dict[str, Any] = {"at": None, "value": {}}

    def health() -> dict[str, Any]:
        now = time.monotonic()
        if health_cache["at"] is None or now - health_cache["at"] >= HEALTH_EVERY_S:
            health_cache["value"] = read_health()
            health_cache["at"] = now
        return health_cache["value"]

    def read() -> dict[str, Any]:
        window, process = _win_foreground()
        clip = _read_clipboard_text()
        sensitive = _win_clipboard_sensitive() if clip else False
        return build_context(window, process, _win_idle_seconds(), clip, denylist,
                             preview_enabled=preview_enabled, sensitive_clipboard=sensitive,
                             state=state, now=time.monotonic(), health=health(), presence=read_presence())

    return read


def start_sensor(config: dict, send: Callable[[str], Awaitable[None]]) -> asyncio.Task | None:
    """Start the polling task, or return None (disabled / unsupported OS)."""
    read = make_reader(config)
    if read is None:
        return None
    return asyncio.create_task(ContextSensor(send, read).run())


# ---- process start/exit events (R12): allowlisted names only, opt-in via config "process_watch": ["Zoom.exe", ...]

PROCESS_WATCH_MAX_PER_MIN = 20


def _psutil_names() -> set[str]:
    import psutil  # optional dependency; failure disables the watcher
    return {str(p.info.get("name") or "").lower() for p in psutil.process_iter(["name"])}


class ProcessWatcher:
    """Diffs the running-process NAME set against an allowlist and reports start/exit. Names only: no command
    lines, paths, or arguments are ever read. The first poll is a silent baseline."""

    def __init__(
        self,
        allowlist: list[str],
        send: Callable[[str], Awaitable[None]],
        *,
        list_names: Callable[[], set[str]] = _psutil_names,
        clock: Callable[[], float] = time.monotonic,
        interval: float = 10.0,
        max_per_min: int = PROCESS_WATCH_MAX_PER_MIN,
    ) -> None:
        self.allow = {a.strip().lower() for a in allowlist if isinstance(a, str) and a.strip()}
        self._send, self._list, self._clock = send, list_names, clock
        self.interval, self.max_per_min = interval, max_per_min
        self._running: set[str] | None = None
        self._sent: list[float] = []
        self.dropped = 0

    async def tick(self) -> int:
        try:
            now_set = {n for n in self._list() if n in self.allow}
        except Exception as e:  # psutil missing / denied: never crash the agent
            print(f"Process watch read failed: {e}")
            return 0
        prev, self._running = self._running, now_set
        if prev is None:
            return 0
        sent = 0
        now = self._clock()
        for op, names in (("start", now_set - prev), ("exit", prev - now_set)):
            for name in sorted(names):
                self._sent = [t for t in self._sent if now - t < 60.0]
                if len(self._sent) >= self.max_per_min:
                    self.dropped += 1
                    continue
                self._sent.append(now)
                await self._send(json.dumps({"type": "process_event", "op": op, "process": name[:PROCESS_MAX]}))
                sent += 1
        return sent

    async def run(self) -> None:
        while True:
            try:
                await self.tick()
            except asyncio.CancelledError:
                raise
            except Exception as e:
                print(f"Process watch stopping: {e}")
                return
            await asyncio.sleep(self.interval)


def start_process_watch(config: dict, send: Callable[[str], Awaitable[None]]) -> asyncio.Task | None:
    allow = config.get("process_watch")
    if not isinstance(allow, list) or not allow:
        return None
    w = ProcessWatcher(allow, send)
    return asyncio.create_task(w.run()) if w.allow else None
