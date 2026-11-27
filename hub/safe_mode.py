"""NF-21 safe mode: a crash-looping hub is restarted by ``iris-hub watch`` with ``IRIS_SAFE_MODE=1``.

In safe mode the optional, most failure-prone subsystems stay off so the owner can still talk to IRIS
and see why: the proactive engine and MCP servers. The supervisor writes ``runtime/safe_mode.json``
(reason + last log line); ``/status`` exposes it and the client shows a banner.

Standard library only (``__main__`` reads it before the app imports).
"""
from __future__ import annotations

import json
import os

from hub import paths

ENV = "IRIS_SAFE_MODE"
DISABLED: tuple[str, ...] = ("proactive", "mcp")
_FALSY = ("", "0", "false", "off", "no")


def is_active(env: dict[str, str] | None = None) -> bool:
    return (env if env is not None else os.environ).get(ENV, "").strip().lower() not in _FALSY


def skips(subsystem: str, env: dict[str, str] | None = None) -> bool:
    """True when ``subsystem`` must not start because safe mode is on."""
    return is_active(env) and subsystem in DISABLED


def _reason_file(env: dict[str, str] | None):
    return paths.data_dir(env) / "runtime" / "safe_mode.json"


def _scrub(text: str, limit: int) -> str:
    """Log text can hold paths, tokens or injected markup: redact secrets, then strip control chars/markup."""
    from hub import logs
    from hub.mcp import sanitize

    return sanitize.clean_text(logs.redact(text), limit)


def status(env: dict[str, str] | None = None, detail: bool = False) -> dict:
    """``{"active": False}`` or ``{"active", "disabled"}``. Only ``detail=True`` (authenticated callers)
    adds the sanitized reason and last error line; the public /status never carries them."""
    if not is_active(env):
        return {"active": False}
    if not detail:
        return {"active": True, "disabled": list(DISABLED)}
    reason, last_error = "safe mode was requested", ""
    try:
        data = json.loads(_reason_file(env).read_text(encoding="utf-8"))
        reason = _scrub(data.get("reason") or reason, 300)
        last_error = _scrub(data.get("last_error") or "", 300)
    except (OSError, ValueError, AttributeError):
        pass  # no/corrupt reason file: still safe mode, just without details
    return {"active": True, "disabled": list(DISABLED), "reason": reason, "last_error": last_error}
