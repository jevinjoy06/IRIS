"""Fixed, vetted device-side helper for IRIS media/system control.

The hub (or the device agent) invokes this with a VALIDATED argv -- never a
shell string built from model text:

    python devtools_helper.py media  <play_pause|next|previous|stop>
    python devtools_helper.py volume <up|down> [steps]
    python devtools_helper.py volume mute
    python devtools_helper.py volume set <0-100>
    python devtools_helper.py open_url <http(s) url>
    python devtools_helper.py window <close|minimize|maximize|restore> <title...>
    python devtools_helper.py lock
    python devtools_helper.py process_list <cpu|memory> [top]      (system actions: see sys_actions.py)
    python devtools_helper.py process_stop <pid|name> <value>
    python devtools_helper.py network | battery
    python devtools_helper.py power <sleep|display_off>
    python devtools_helper.py setting <dark_mode|do_not_disturb> <on|off>
    python devtools_helper.py screenshot [path]
    python devtools_helper.py ocr <absolute image path> [language|auto]   (Windows.Media.Ocr, read-only)
    python devtools_helper.py media_session                          (Windows SMTC now-playing, read-only, no arguments)

It prints ONE JSON object on stdout ({"ok": bool, ...}) and exits 0 on success,
1 on failure. ``build_argv`` is the single validation point the hub imports, and
``run`` re-validates, so a malformed argv from any source is rejected here too.
All Win32 access goes through ``_user32()`` so tests can mock it.
"""
from __future__ import annotations

import json
import math
import ntpath
import os
import sys
from urllib.parse import urlsplit

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))   # sibling module when run by path
import sys_actions  # noqa: E402

MEDIA_ACTIONS = {"play_pause": 0xB3, "next": 0xB0, "previous": 0xB1, "stop": 0xB2}
VOLUME_KEYS = {"up": 0xAF, "down": 0xAE, "mute": 0xAD}
WINDOW_ACTIONS = ("close", "minimize", "maximize", "restore")
_SHOW = {"minimize": 6, "maximize": 3, "restore": 9}   # SW_MINIMIZE / SW_MAXIMIZE / SW_RESTORE
WM_CLOSE = 0x0010
KEYEVENTF_EXTENDEDKEY, KEYEVENTF_KEYUP = 0x1, 0x2
MAX_STEPS = 10            # each volume key press is ~2% on Windows
DEFAULT_STEPS = 5
MAX_URL_LEN = 2048
MAX_TITLE_LEN = 200
OCR_EXTS = (".png", ".jpg", ".jpeg", ".bmp", ".gif")     # what the Windows decoder handles without extra codecs
OCR_LANGS = ("auto", "en-US", "en-GB", "es-ES", "es-MX", "fr-FR", "de-DE", "it-IT", "pt-BR", "nl-NL", "ja", "ko",
             "zh-Hans-CN", "zh-Hant-TW", "ru-RU")
OCR_MAX_BYTES = 10 * 1024 * 1024
OCR_MAX_TEXT = 20_000
OCR_TIMEOUT_S = 60
# Fixed script: the image path and language travel ONLY in environment variables, never in the script text.
_OCR_PS = (
    "$ErrorActionPreference='Stop';"
    "Add-Type -AssemblyName System.Runtime.WindowsRuntime;"
    "$asTask=([System.WindowsRuntimeSystemExtensions].GetMethods()|Where-Object{$_.Name -eq 'AsTask' -and "
    "$_.GetParameters().Count -eq 1 -and $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1'})[0];"
    "function Await($op,$type){$t=$asTask.MakeGenericMethod($type).Invoke($null,@($op));$t.Wait(-1)|Out-Null;$t.Result};"
    "[void][Windows.Storage.StorageFile,Windows.Storage,ContentType=WindowsRuntime];"
    "[void][Windows.Media.Ocr.OcrEngine,Windows.Foundation,ContentType=WindowsRuntime];"
    "[void][Windows.Graphics.Imaging.BitmapDecoder,Windows.Graphics,ContentType=WindowsRuntime];"
    "[void][Windows.Graphics.Imaging.SoftwareBitmap,Windows.Graphics,ContentType=WindowsRuntime];"
    "[void][Windows.Globalization.Language,Windows.Globalization,ContentType=WindowsRuntime];"
    "$f=Await([Windows.Storage.StorageFile]::GetFileFromPathAsync($env:IRIS_OCR_PATH))([Windows.Storage.StorageFile]);"
    "$s=Await($f.OpenAsync([Windows.Storage.FileAccessMode]::Read))([Windows.Storage.Streams.IRandomAccessStream]);"
    "$d=Await([Windows.Graphics.Imaging.BitmapDecoder]::CreateAsync($s))([Windows.Graphics.Imaging.BitmapDecoder]);"
    "$b=Await($d.GetSoftwareBitmapAsync())([Windows.Graphics.Imaging.SoftwareBitmap]);"
    "if($env:IRIS_OCR_LANG -eq 'auto'){$e=[Windows.Media.Ocr.OcrEngine]::TryCreateFromUserProfileLanguages()}"
    "else{$e=[Windows.Media.Ocr.OcrEngine]::TryCreateFromLanguage((New-Object Windows.Globalization.Language($env:IRIS_OCR_LANG)))};"
    "if($null -eq $e){throw 'OCR language not installed'};"
    "$r=Await($e.RecognizeAsync($b))([Windows.Media.Ocr.OcrResult]);"
    "[Console]::OutputEncoding=[System.Text.Encoding]::UTF8;"
    "ConvertTo-Json -Compress -InputObject @{text=[string]$r.Text;lines=@($r.Lines).Count}"
)

SESSION_TIMEOUT_S = 30
SESSION_MAX = 8
SESSION_FIELD_MAX = 200
# Fixed script, NO model text of any kind reaches it (the verb takes no arguments, no environment variables are
# passed). Read-only: it lists the media sessions Windows already tracks (title / artist / app / status); it never
# calls TryPlayAsync / TryPauseAsync / TrySkip* -- state changes stay in the separate ``media`` verb.
_SESSION_PS = (
    "$ErrorActionPreference='Stop';"
    "Add-Type -AssemblyName System.Runtime.WindowsRuntime;"
    "$asTask=([System.WindowsRuntimeSystemExtensions].GetMethods()|Where-Object{$_.Name -eq 'AsTask' -and "
    "$_.GetParameters().Count -eq 1 -and $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1'})[0];"
    "function Await($op,$type){$t=$asTask.MakeGenericMethod($type).Invoke($null,@($op));$t.Wait(-1)|Out-Null;$t.Result};"
    "[void][Windows.Media.Control.GlobalSystemMediaTransportControlsSessionManager,Windows.Media.Control,ContentType=WindowsRuntime];"
    "[void][Windows.Media.Control.GlobalSystemMediaTransportControlsSessionMediaProperties,Windows.Media.Control,ContentType=WindowsRuntime];"
    "$m=Await([Windows.Media.Control.GlobalSystemMediaTransportControlsSessionManager]::RequestAsync())"
    "([Windows.Media.Control.GlobalSystemMediaTransportControlsSessionManager]);"
    "$cur=$m.GetCurrentSession();$curApp=if($null -ne $cur){[string]$cur.SourceAppUserModelId}else{''};"
    "$out=New-Object System.Collections.ArrayList;"
    "foreach($s in $m.GetSessions()){"
    "$p=Await($s.TryGetMediaPropertiesAsync())([Windows.Media.Control.GlobalSystemMediaTransportControlsSessionMediaProperties]);"
    "$i=$s.GetPlaybackInfo();"
    "[void]$out.Add(@{app=[string]$s.SourceAppUserModelId;title=[string]$p.Title;artist=[string]$p.Artist;"
    "album=[string]$p.AlbumTitle;status=[string]$i.PlaybackStatus})};"
    "[Console]::OutputEncoding=[System.Text.Encoding]::UTF8;"
    "ConvertTo-Json -Compress -Depth 4 -InputObject @{current=$curApp;sessions=@($out)}"
)
_SESSION_STATUSES = ("Closed", "Opened", "Changing", "Stopped", "Playing", "Paused")


class HelperError(ValueError):
    """Bad input; the message is shown to the model as-is."""


def _clean(text: object, what: str, limit: int) -> str:
    if not isinstance(text, str) or not text.strip():
        raise HelperError(f"{what} is required")
    if len(text) > limit:
        raise HelperError(f"{what} is too long (max {limit} characters)")
    if any(ord(c) < 32 or ord(c) == 127 for c in text):
        raise HelperError(f"{what} contains control characters")
    return text.strip()


def validate_url(url: object) -> str:
    """Only plain http(s) URLs with a host; no file:/javascript:/data:, no spaces."""
    text = _clean(url, "url", MAX_URL_LEN)
    if "://" not in text and ":" not in text.split("/")[0]:
        text = "https://" + text          # bare 'github.com/x' -> https
    if any(c.isspace() for c in text):
        raise HelperError("url must not contain spaces")
    try:
        parts = urlsplit(text)
        host = parts.hostname
    except ValueError as e:
        raise HelperError(f"invalid url: {e}") from None
    if parts.scheme not in ("http", "https"):
        raise HelperError("only http:// and https:// URLs can be opened")
    if not host:
        raise HelperError("url has no host")
    if parts.username is not None or parts.password is not None:
        raise HelperError("urls with embedded credentials are not allowed")
    return text


def _level(value: object) -> int:
    if isinstance(value, bool):
        raise HelperError("level must be a number from 0 to 100")
    try:
        f = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        raise HelperError("level must be a number from 0 to 100") from None
    if math.isnan(f) or math.isinf(f):
        raise HelperError("level must be a number from 0 to 100")
    return max(0, min(100, int(round(f))))


def _steps(value: object) -> int:
    if value in (None, ""):
        return DEFAULT_STEPS
    if isinstance(value, bool):
        raise HelperError("steps must be a whole number")
    try:
        n = int(float(value))  # type: ignore[arg-type]
    except (TypeError, ValueError, OverflowError):
        raise HelperError("steps must be a whole number") from None
    return max(1, min(MAX_STEPS, n))


def _ocr_args(path: object, lang: object) -> tuple[str, str]:
    """Validate an OCR request: an absolute local image path (no UNC / device / ADS), allowed extension, language
    from the allow-list. The file itself is checked again by do_ocr right before use.
    Judged by Windows path rules whatever this process runs on: OCR only runs on Windows devices, and the hub that
    validates the request first may be Linux."""
    text = _clean(path, "path", 1024)
    if text.startswith(("\\", "//")):
        raise HelperError("UNC and device paths are not allowed")
    if not ntpath.isabs(text):
        raise HelperError("path must be absolute")
    if ":" in text[2:] or any(c in text for c in '<>"|?*'):
        raise HelperError("path contains characters that are not allowed")
    if ".." in text.replace("\\", "/").split("/"):
        raise HelperError("path must not contain '..'")
    if not text.lower().endswith(OCR_EXTS):
        raise HelperError("OCR supports only " + ", ".join(OCR_EXTS) + " images")
    language = "auto" if lang in (None, "") else str(lang).strip()
    if language not in OCR_LANGS:
        raise HelperError("language must be one of: " + ", ".join(OCR_LANGS))
    return text, language


def build_argv(tool: str, args: dict) -> list[str]:
    """Validate model-supplied ``args`` for ``tool`` and return the helper argv
    (without the interpreter/script). Raises HelperError with a clear message."""
    a = args if isinstance(args, dict) else {}
    if tool == "media_control":
        action = str(a.get("action", "")).strip().lower()
        if action not in MEDIA_ACTIONS:
            raise HelperError("action must be one of: " + ", ".join(MEDIA_ACTIONS))
        return ["media", action]
    if tool == "volume":
        action = str(a.get("action", "")).strip().lower()
        if action == "set":
            if a.get("level") in (None, ""):
                raise HelperError("volume set needs a level from 0 to 100")
            return ["volume", "set", str(_level(a.get("level")))]
        if action == "mute":
            return ["volume", "mute"]
        if action in ("up", "down"):
            return ["volume", action, str(_steps(a.get("steps")))]
        raise HelperError("action must be one of: up, down, mute, set")
    if tool == "open_url":
        return ["open_url", validate_url(a.get("url"))]
    if tool == "window_action":
        action = str(a.get("action", "")).strip().lower()
        if action not in WINDOW_ACTIONS:
            raise HelperError("action must be one of: " + ", ".join(WINDOW_ACTIONS))
        return ["window", action, _clean(a.get("title"), "title", MAX_TITLE_LEN)]
    if tool == "lock_screen":
        return ["lock"]
    if tool == "ocr_text":
        path, language = _ocr_args(a.get("path"), a.get("language"))
        return ["ocr", path, language]
    if tool == "media_session":
        return ["media_session"]
    if tool in sys_actions.TOOLS:
        try:
            return sys_actions.build_argv(tool, a)
        except sys_actions.SysError as e:
            raise HelperError(str(e)) from None
    raise HelperError(f"unknown devtools tool '{tool}'")


def argv_to_call(argv: list[str]) -> tuple[str, dict]:
    """Inverse of ``build_argv``: re-derive (tool, args) from a received argv so the
    device validates independently of whoever sent it."""
    if not isinstance(argv, list) or not argv or not all(isinstance(x, str) for x in argv):
        raise HelperError("argv must be a non-empty list of strings")
    if any("\x00" in x for x in argv):
        raise HelperError("argv contains a NUL byte")
    kind, rest = argv[0], argv[1:]
    if kind == "media" and len(rest) == 1:
        return "media_control", {"action": rest[0]}
    if kind == "volume" and len(rest) == 2 and rest[0] == "set":
        return "volume", {"action": "set", "level": rest[1]}
    if kind == "volume" and rest and rest[0] in ("up", "down") and len(rest) <= 2:
        return "volume", {"action": rest[0], "steps": rest[1] if len(rest) == 2 else None}
    if kind == "volume" and rest == ["mute"]:
        return "volume", {"action": "mute"}
    if kind == "open_url" and len(rest) == 1:
        return "open_url", {"url": rest[0]}
    if kind == "window" and len(rest) == 2:
        return "window_action", {"action": rest[0], "title": rest[1]}
    if kind == "lock" and not rest:
        return "lock_screen", {}
    if kind == "ocr" and len(rest) == 2:
        return "ocr_text", {"path": rest[0], "language": rest[1]}
    if kind == "media_session" and not rest:
        return "media_session", {}
    found = sys_actions.argv_to_call(kind, rest)
    if found is not None:
        return found
    raise HelperError("unrecognised helper command")


# --------------------------------------------------------------------------- Win32
def _user32():
    import ctypes
    if sys.platform != "win32":
        raise OSError("media/system control is only implemented for Windows devices")
    return ctypes.windll.user32  # type: ignore[attr-defined]


def _press(vk: int, times: int = 1) -> None:
    u = _user32()
    for _ in range(times):
        u.keybd_event(vk, 0, KEYEVENTF_EXTENDEDKEY, 0)
        u.keybd_event(vk, 0, KEYEVENTF_EXTENDEDKEY | KEYEVENTF_KEYUP, 0)


def _pycaw_set(level: int) -> bool:
    """Set the master volume exactly via pycaw; False when pycaw is unavailable."""
    try:
        from ctypes import POINTER, cast
        from comtypes import CLSCTX_ALL
        from pycaw.pycaw import AudioUtilities, IAudioEndpointVolume
    except Exception:  # noqa: BLE001 - optional dependency, any import failure means "use keys"
        return False
    speakers = AudioUtilities.GetSpeakers()
    iface = speakers.Activate(IAudioEndpointVolume._iid_, CLSCTX_ALL, None)
    cast(iface, POINTER(IAudioEndpointVolume)).SetMasterVolumeLevelScalar(level / 100.0, None)
    return True


def do_media(action: str) -> dict:
    _press(MEDIA_ACTIONS[action])
    return {"ok": True, "action": action}


def do_volume(action: str, level: int | None = None, steps: int = DEFAULT_STEPS) -> dict:
    if action == "mute":
        _press(VOLUME_KEYS["mute"])
        return {"ok": True, "action": "mute (toggled)"}
    if action == "set":
        if level is None:
            return {"ok": False, "error": "volume set needs a level from 0 to 100"}
        if _pycaw_set(level):
            return {"ok": True, "action": "set", "level": level, "method": "pycaw"}
        # No pycaw: go to silence first (never louder than the target on the way),
        # then up. 50 presses cover 0-100%; each press is ~2%.
        _press(VOLUME_KEYS["down"], 50)
        _press(VOLUME_KEYS["up"], level // 2)
        return {"ok": True, "action": "set", "level": level, "method": "keys", "approximate": True}
    _press(VOLUME_KEYS[action], steps)
    return {"ok": True, "action": action, "steps": steps, "approx_percent": steps * 2}


def do_open_url(url: str) -> dict:
    import webbrowser
    if not webbrowser.open(url, new=2):
        return {"ok": False, "error": "no default browser accepted the URL"}
    return {"ok": True, "opened": url}


def _find_windows(title: str) -> list[tuple[int, str]]:
    import ctypes
    from ctypes import wintypes
    u = _user32()
    found: list[tuple[int, str]] = []
    needle = title.casefold()
    proc_t = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    def cb(hwnd, _lparam):
        if u.IsWindowVisible(hwnd):
            n = u.GetWindowTextLengthW(hwnd)
            if n:
                buf = ctypes.create_unicode_buffer(n + 1)
                u.GetWindowTextW(hwnd, buf, n + 1)
                if needle in buf.value.casefold():
                    found.append((int(hwnd), buf.value))
        return True

    u.EnumWindows(proc_t(cb), 0)
    return found


def do_window(action: str, title: str) -> dict:
    matches = _find_windows(title)
    if not matches:
        return {"ok": False, "error": f"no visible window title contains '{title}'"}
    if len(matches) > 1:
        names = [t for _h, t in matches][:8]
        return {"ok": False, "error": f"{len(matches)} windows match '{title}'; be more specific",
                "matches": names}
    hwnd, name = matches[0]
    u = _user32()
    if action == "close":
        u.PostMessageW(hwnd, WM_CLOSE, 0, 0)   # polite close; the app may still prompt to save
    else:
        u.ShowWindow(hwnd, _SHOW[action])
    return {"ok": True, "action": action, "window": name}


def do_lock() -> dict:
    if not _user32().LockWorkStation():
        return {"ok": False, "error": "LockWorkStation failed"}
    return {"ok": True, "action": "lock"}


def _powershell_exe() -> str:
    root = os.environ.get("SystemRoot") or r"C:\Windows"
    return os.path.join(root, "System32", "WindowsPowerShell", "v1.0", "powershell.exe")


def do_ocr(path: str, language: str = "auto") -> dict:
    """Windows built-in OCR (Windows.Media.Ocr) over one image file. Read-only; no network, no model download."""
    import subprocess
    if sys.platform != "win32":
        return {"ok": False, "error": "Windows OCR is only available on Windows devices"}
    try:
        st = os.stat(path)
    except OSError as e:
        return {"ok": False, "error": f"cannot read the image: {e.strerror or e}"}
    if not os.path.isfile(path) or os.path.islink(path):
        return {"ok": False, "error": "path is not a regular image file"}
    if st.st_size > OCR_MAX_BYTES:
        return {"ok": False, "error": f"image is larger than {OCR_MAX_BYTES // (1024 * 1024)} MB"}
    env = {k: v for k, v in os.environ.items() if k.upper() in ("SYSTEMROOT", "WINDIR", "TEMP", "TMP", "PATH")}
    env["IRIS_OCR_PATH"] = path
    env["IRIS_OCR_LANG"] = language
    try:
        proc = subprocess.run(
            [_powershell_exe(), "-NoProfile", "-NonInteractive", "-Command", _OCR_PS],
            stdin=subprocess.DEVNULL, capture_output=True, timeout=OCR_TIMEOUT_S, env=env, check=False)
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": f"OCR timed out after {OCR_TIMEOUT_S} s"}
    except OSError as e:
        return {"ok": False, "error": f"could not start Windows OCR: {e}"}
    out = proc.stdout.decode("utf-8", errors="replace").strip()
    if proc.returncode != 0:
        why = proc.stderr.decode("utf-8", errors="replace").strip().splitlines()
        return {"ok": False, "error": "Windows OCR failed: " + (why[0][:200] if why else f"exit {proc.returncode}")}
    try:
        data = json.loads(out)
        text = str(data.get("text", ""))
        lines = int(data.get("lines", 0))
    except (ValueError, TypeError, AttributeError):
        return {"ok": False, "error": "Windows OCR returned unreadable output"}
    truncated = len(text) > OCR_MAX_TEXT
    return {"ok": True, "text": text[:OCR_MAX_TEXT], "lines": lines, "language": language, "truncated": truncated}


def _session_text(value: object) -> str:
    """Third-party text (a track title is whatever the player says): control and bidi/invisible characters removed, capped."""
    import re
    text = re.sub(r"[\x00-\x1f\x7f-\x9f\u200b-\u200f\u202a-\u202e\u2060-\u206f\ufeff]", "", str(value or ""))
    return text.strip()[:SESSION_FIELD_MAX]


def parse_media_session(raw: str) -> dict:
    """Validate the script's JSON into a bounded, text-cleaned result (separate from the subprocess so tests feed it)."""
    try:
        data = json.loads(raw)
        rows = data.get("sessions") or []
        if isinstance(rows, dict):
            rows = [rows]
        sessions = []
        for r in rows[:SESSION_MAX]:
            status = str(r.get("status") or "")
            sessions.append({"app": _session_text(r.get("app")), "title": _session_text(r.get("title")),
                             "artist": _session_text(r.get("artist")), "album": _session_text(r.get("album")),
                             "status": status if status in _SESSION_STATUSES else "Unknown"})
        current = _session_text(data.get("current"))
    except (ValueError, TypeError, AttributeError):
        return {"ok": False, "error": "Windows media session returned unreadable output"}
    return {"ok": True, "current": current, "sessions": sessions,
            "playing": any(x["status"] == "Playing" for x in sessions)}


def do_media_session() -> dict:
    """Read-only: which media sessions Windows (SMTC) tracks right now. No arguments, no environment, no controls."""
    import subprocess
    if sys.platform != "win32":
        return {"ok": False, "error": "the media session is only available on Windows devices"}
    env = {k: v for k, v in os.environ.items() if k.upper() in ("SYSTEMROOT", "WINDIR", "TEMP", "TMP", "PATH")}
    try:
        proc = subprocess.run(
            [_powershell_exe(), "-NoProfile", "-NonInteractive", "-Command", _SESSION_PS],
            stdin=subprocess.DEVNULL, capture_output=True, timeout=SESSION_TIMEOUT_S, env=env, check=False)
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": f"media session query timed out after {SESSION_TIMEOUT_S} s"}
    except OSError as e:
        return {"ok": False, "error": f"could not start the media session query: {e}"}
    if proc.returncode != 0:
        why = proc.stderr.decode("utf-8", errors="replace").strip().splitlines()
        return {"ok": False, "error": "media session query failed: " + (_session_text(why[0]) if why else f"exit {proc.returncode}")}
    return parse_media_session(proc.stdout.decode("utf-8", errors="replace").strip())


def run(argv: list[str]) -> dict:
    try:
        tool, args = argv_to_call(argv)
        canon = build_argv(tool, args)          # re-validate through the one choke point
        kind = canon[0]
        if kind == "media":
            return do_media(canon[1])
        if kind == "volume":
            if canon[1] == "set":
                return do_volume("set", level=int(canon[2]))
            if canon[1] == "mute":
                return do_volume("mute")
            return do_volume(canon[1], steps=int(canon[2]))
        if kind == "open_url":
            return do_open_url(canon[1])
        if kind == "window":
            return do_window(canon[1], canon[2])
        if kind == "lock":
            return do_lock()
        if kind == "ocr":
            return do_ocr(canon[1], canon[2])
        if kind == "media_session":
            return do_media_session()
        if kind in sys_actions.KINDS:
            return sys_actions.run_kind(canon)
        return {"ok": False, "error": "unrecognised helper command"}
    except (HelperError, sys_actions.SysError) as e:
        return {"ok": False, "error": str(e)}
    except OSError as e:
        return {"ok": False, "error": f"system call failed: {e}"}
    except Exception as e:  # noqa: BLE001 - the helper must always emit JSON
        return {"ok": False, "error": f"helper crashed: {type(e).__name__}: {e}"}


def main(argv: list[str] | None = None) -> int:
    result = run(list(sys.argv[1:] if argv is None else argv))
    print(json.dumps(result))
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
