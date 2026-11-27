"""In-memory store of the latest screen context reported by each device agent.

Everything here originates from a client, and the summary is injected into LLM
prompts, so fields are type-checked, stripped of control characters and
length-capped on the way in. Invalid payloads are rejected (update returns
None) rather than partially trusted.
"""
from __future__ import annotations

import re
import time
from typing import Any, Callable

STALE_AFTER_S = 180.0
MAX_WINDOW = 200
MAX_PROCESS = 80
MAX_PREVIEW = 80
MAX_HASH = 64
MAX_IDLE_S = 10 * 365 * 86400
MAX_DEVICES = 64
PRESENCE_FIELDS = ("fullscreen", "mic_in_use", "locked")

_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f  ]+")
_HASH_OK = re.compile(r"[A-Za-z0-9]{1,64}")

_FRIENDLY = {
    "code": "VS Code",
    "chrome": "Chrome",
    "msedge": "Edge",
    "firefox": "Firefox",
    "windowsterminal": "Terminal",
    "explorer": "File Explorer",
    "slack": "Slack",
    "discord": "Discord",
    "spotify": "Spotify",
    "notepad": "Notepad",
    "winword": "Word",
    "excel": "Excel",
    "outlook": "Outlook",
}


def _clean(value: Any, limit: int) -> str | None:
    if not isinstance(value, str):
        return None
    text = _CONTROL.sub(" ", value).strip()
    return text[:limit]


def sanitize(ctx: Any) -> dict[str, Any] | None:
    """Validate an incoming context payload. Returns a clean dict or None."""
    if not isinstance(ctx, dict):
        return None
    window = _clean(ctx.get("window", ""), MAX_WINDOW)
    process = _clean(ctx.get("process", ""), MAX_PROCESS)
    if window is None or process is None:
        return None
    idle = ctx.get("idle_s", 0)
    if isinstance(idle, bool) or not isinstance(idle, (int, float)) or idle != idle:
        return None
    idle_s = int(min(max(idle, 0), MAX_IDLE_S))

    chash = ctx.get("clipboard_hash")
    if chash is not None and not (isinstance(chash, str) and _HASH_OK.fullmatch(chash)):
        chash = None
    preview = ctx.get("clipboard_preview")
    preview = _clean(preview, MAX_PREVIEW) if preview is not None else None
    if chash is None:
        preview = None  # a preview without a hash is not something we reported
    out = {
        "window": window,
        "process": process,
        "idle_s": idle_s,
        "clipboard_hash": chash,
        "clipboard_preview": preview or None,
    }
    # Optional device health (Q7). Bad values are dropped, the rest of the frame is still trusted:
    # old clients without these fields keep working.
    for field in ("battery_percent", "disk_free_pct"):
        val = _percent(ctx.get(field))
        if val is not None:
            out[field] = val
    if isinstance(ctx.get("plugged"), bool):
        out["plugged"] = ctx["plugged"]
    # Presence facts (autonomy v2): strictly boolean; anything else is dropped and the frame is still trusted.
    for field in PRESENCE_FIELDS:
        if isinstance(ctx.get(field), bool):
            out[field] = ctx[field]
    return out


def _percent(value: Any) -> float | None:
    """0-100 number or None (bool, NaN, inf, out of range and non-numbers are all rejected)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if value != value or value in (float("inf"), float("-inf")) or not 0 <= value <= 100:
        return None
    return round(float(value), 1)


def _app_name(process: str) -> str:
    base = process.rsplit(".", 1)[0] if process.lower().endswith(".exe") else process
    return _FRIENDLY.get(base.lower(), base)


class ContextStore:
    def __init__(self, clock: Callable[[], float] = time.time, stale_after: float = STALE_AFTER_S):
        self._clock = clock
        self.stale_after = stale_after
        self._data: dict[str, dict[str, Any]] = {}

    def update(self, device_id: str, ctx: Any) -> dict[str, Any] | None:
        """Store a sanitized context. Returns the stored entry or None if rejected."""
        if not isinstance(device_id, str) or not device_id:
            return None
        clean = sanitize(ctx)
        if clean is None:
            return None
        if device_id not in self._data and len(self._data) >= MAX_DEVICES:
            return None
        clean["updated_at"] = self._clock()
        self._data[device_id] = clean
        return dict(clean)

    def _entry(self, device_id: str) -> dict[str, Any] | None:
        entry = self._data.get(device_id)
        if entry is None:
            return None
        out = dict(entry)
        out["stale"] = self._clock() - entry["updated_at"] > self.stale_after
        return out

    def get(self, device_id: str) -> dict[str, Any] | None:
        """Latest context plus a `stale` flag, or None if never seen."""
        return self._entry(device_id)

    def remove(self, device_id: str) -> None:
        self._data.pop(device_id, None)

    def snapshot(self) -> dict[str, dict[str, Any]]:
        return {d: self._entry(d) for d in self._data}  # type: ignore[misc]

    def describe(self, device_id: str, label: str | None = None) -> str | None:
        """One-line summary for prompt injection, e.g.
        'on desktop: VS Code — iris/hub/brain.py, idle 12s'. None if unknown."""
        entry = self._entry(device_id)
        if entry is None:
            return None
        name = _clean(label, 64) if label else device_id
        head = f"on {name or device_id}"
        if entry["stale"]:
            mins = int((self._clock() - entry["updated_at"]) // 60)
            return f"{head}: (context stale, last seen {mins}m ago)"
        app = _app_name(entry["process"]) if entry["process"] else ""
        window = entry["window"]
        if app and window:
            what = f"{app} — {window}"
        else:
            what = app or window or "unknown window"
        return f"{head}: {what}, idle {entry['idle_s']}s"
