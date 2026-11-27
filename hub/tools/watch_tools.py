"""watch_process: "tell me when the build finishes".

The tool only REGISTERS a watch (a few rows in SQLite); it changes nothing and runs nothing. The
``taskdone`` play polls the target device's read-only ``process_list`` every 15 s and raises a
toast when the program is gone. At most 3 watches are active, each expires after 12 h.

Table ``process_watches(id, device, name, say, created, expires, missing, gone_since, state)``;
state is ``active`` | ``done`` | ``lost`` | ``expired`` | ``cancelled``.
Classified like ``timer_set`` in ``hub/agent/risk.py`` (low-risk, free attended, still gated tainted).
"""
from __future__ import annotations

import logging
import re
import sqlite3
import time
from typing import Any

from hub import memory

log = logging.getLogger("iris.watch_tools")

MAX_ACTIVE = 3
TTL_S = 12 * 3600
_NAME_OK = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 ._+-]{0,59}$")

TOOL_DEFINITIONS = [
    {"type": "function", "function": {
        "name": "watch_process",
        "description": "Watch a running program and tell the user when it exits ('tell me when the build / vivado / "
                       "the test run finishes'). Only registers the watch; IRIS notifies later. At most 3 at a time, "
                       "12 hours each. Use process_list first if unsure of the exact name.",
        "parameters": {"type": "object", "properties": {
            "name": {"type": "string", "description": "Process name, with or without .exe (e.g. 'vivado')"},
            "target_device": {"type": "string", "description": "device_id to watch on; omit for the device the request came from"},
            "say": {"type": "string", "description": "Optional short label for the notification"},
        }, "required": ["name"]}}},
]

_SCHEMA = """CREATE TABLE IF NOT EXISTS process_watches (
    id INTEGER PRIMARY KEY AUTOINCREMENT, device TEXT NOT NULL, name TEXT NOT NULL, say TEXT,
    created REAL NOT NULL, expires REAL NOT NULL, missing INTEGER NOT NULL DEFAULT 0,
    gone_since REAL, state TEXT NOT NULL DEFAULT 'active')"""


def _conn() -> sqlite3.Connection:
    c = memory._connect()
    c.execute(_SCHEMA)
    return c


def _norm(name: str) -> str:
    n = name.strip()
    return n[:-4] if n.lower().endswith(".exe") else n


def add(device: str, name: str, say: str | None = None, *, now: float | None = None) -> dict:
    now = time.time() if now is None else now
    if not isinstance(name, str) or not _NAME_OK.match(name.strip()):
        return {"ok": False, "error": "name must be a plain program name like 'vivado' (letters, digits, . _ + - and spaces)"}
    if not isinstance(device, str) or not device:
        return {"ok": False, "error": "no device to watch on"}
    label = " ".join(str(say or "").split())[:80] or None
    expire(now)
    with _conn() as c:
        n = c.execute("SELECT COUNT(*) AS n FROM process_watches WHERE state='active'").fetchone()["n"]
        if n >= MAX_ACTIVE:
            return {"ok": False, "error": f"already watching {MAX_ACTIVE} things; wait for one to finish or cancel one"}
        cur = c.execute("INSERT INTO process_watches (device, name, say, created, expires) VALUES (?,?,?,?,?)",
                        (device, _norm(name), label, now, now + TTL_S))
    return {"ok": True, "watch_id": cur.lastrowid, "name": _norm(name), "device": device,
            "note": "IRIS will notify when it exits (checked every 15 s, for up to 12 hours)."}


def expire(now: float) -> int:
    with _conn() as c:
        cur = c.execute("UPDATE process_watches SET state='expired' WHERE state='active' AND expires<=?", (now,))
        return cur.rowcount


def active(now: float | None = None) -> list[dict]:
    now = time.time() if now is None else now
    expire(now)
    with _conn() as c:
        rows = c.execute("SELECT * FROM process_watches WHERE state='active' ORDER BY id").fetchall()
    return [dict(r) for r in rows]


def update(watch_id: int, **fields: Any) -> None:
    allowed = {"missing", "gone_since", "state"}
    if set(fields) - allowed:
        raise ValueError("bad watch field")
    with _conn() as c:
        for k, v in fields.items():
            c.execute(f"UPDATE process_watches SET {k}=? WHERE id=?", (v, watch_id))  # noqa: S608 - allow-listed


def cancel_all() -> int:
    with _conn() as c:
        return c.execute("UPDATE process_watches SET state='cancelled' WHERE state='active'").rowcount


async def run(name: str, args: dict, origin_device_id: str | None = None) -> dict:
    if name != "watch_process":
        return {"ok": False, "error": f"unknown tool {name}"}
    args = args if isinstance(args, dict) else {}
    from hub import devices

    ref = args.get("target_device") or origin_device_id or devices.get_hub_device_id()
    resolved, err = devices.resolve_device(ref) if ref else (None, "no device to watch on")
    if resolved is None:
        return {"ok": False, "error": err or "that device is not connected"}
    return add(resolved, str(args.get("name") or ""), args.get("say"))
