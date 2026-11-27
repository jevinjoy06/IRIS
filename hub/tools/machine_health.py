"""R2-09 D2: ``machine_health(device?)`` - battery wear, disk health and space, pending reboot, Tailscale.

The numbers come from the device agent's read-only ``health_report`` (clients/laptop/sys_health.py: a fixed argv
table, no model-supplied arguments). The hub adds a 7-day disk-space trend kept in its own table (``disk_trend``: one
row per device per day: device, day, free and total GB; nothing else) and turns everything into plain-sentence
findings. Read-only and owner data only: nothing leaves the owner's devices/hub. Egress class: local.
"""
from __future__ import annotations

import asyncio
import importlib.util
import logging
import sqlite3
import sys
import time
import uuid
from datetime import datetime
from pathlib import Path

from hub import devices, memory
from hub.tools import remote_exec

log = logging.getLogger("iris.health")

SYS_HEALTH_PATH = Path(__file__).resolve().parent.parent.parent / "clients" / "laptop" / "sys_health.py"
REPORT_TIMEOUT_S = 45
KEEP_DAYS = 30
TREND_DAYS = 7

TOOL_DEFINITIONS = [
    {"type": "function", "function": {
        "name": "machine_health",
        "description": "How healthy is this computer: battery wear, disk health and free space (with a 7-day trend and when "
                       "it will fill up), pending reboot, Tailscale. Read-only. Use for 'is my laptop OK', 'how is my "
                       "battery', 'am I running out of disk space'.",
        "parameters": {"type": "object", "properties": {
            "device": {"type": "string", "description": "Device id or name; omit for the device the request came from"}},
            "required": []}}},
]
HEALTH_TOOL_NAMES = frozenset({"machine_health"})

_SCHEMA = """CREATE TABLE IF NOT EXISTS disk_trend (
    device TEXT NOT NULL, day TEXT NOT NULL, free_gb REAL NOT NULL, total_gb REAL NOT NULL,
    PRIMARY KEY (device, day))"""


def _conn() -> sqlite3.Connection:
    c = memory._connect()
    c.execute(_SCHEMA)
    return c


# --------------------------------------------------------------------------- disk trend
def record_disk(device: str, free_gb: float, total_gb: float, now: float | None = None) -> None:
    """One row per device per local day (the latest reading wins); older than ``KEEP_DAYS`` is dropped."""
    now = time.time() if now is None else now
    day = datetime.fromtimestamp(now).date().isoformat()
    cutoff = datetime.fromtimestamp(now - KEEP_DAYS * 86400).date().isoformat()
    with _conn() as c:
        c.execute("INSERT OR REPLACE INTO disk_trend (device, day, free_gb, total_gb) VALUES (?,?,?,?)",
                  (str(device)[:80], day, float(free_gb), float(total_gb)))
        c.execute("DELETE FROM disk_trend WHERE day < ?", (cutoff,))


def points(device: str, now: float | None = None, days: int = TREND_DAYS) -> list[tuple[str, float]]:
    now = time.time() if now is None else now
    since = datetime.fromtimestamp(now - (days - 1) * 86400).date().isoformat()
    with _conn() as c:
        rows = c.execute("SELECT day, free_gb FROM disk_trend WHERE device=? AND day>=? ORDER BY day",
                         (str(device)[:80], since)).fetchall()
    return [(r["day"], r["free_gb"]) for r in rows]


def forecast(pts: list[tuple[str, float]]) -> dict:
    """Least-squares slope of free space per day over ``pts`` (day string, free GB). ``days_to_full`` only when
    the disk is shrinking and there are at least three days of data."""
    out: dict = {"points": [{"day": d, "free_gb": round(v, 1)} for d, v in pts], "gb_per_day": None, "days_to_full": None}
    if len(pts) < 2:
        return out
    xs = [datetime.fromisoformat(d).toordinal() for d, _ in pts]
    ys = [v for _, v in pts]
    n = len(pts)
    mx, my = sum(xs) / n, sum(ys) / n
    den = sum((x - mx) ** 2 for x in xs)
    if den == 0:
        return out
    slope = sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / den
    out["gb_per_day"] = round(slope, 2)
    if slope < -0.05 and n >= 3 and ys[-1] > 0:
        out["days_to_full"] = round(ys[-1] / -slope, 1)
    return out


# --------------------------------------------------------------------------- findings
def findings(rep: dict, trend: dict) -> list[str]:
    """Plain sentences about anything worth the owner's attention, most important first."""
    out: list[str] = []
    for d in rep.get("disks") or []:
        if d.get("health") and d["health"].lower() != "healthy":
            out.append(f"Drive {d.get('name') or '?'} reports {d['health']}: back it up and check it.")
    free = rep.get("disk_free") or {}
    pct = free.get("free_pct")
    if pct is not None and pct < 10:
        out.append(f"Only {pct}% of the disk is free ({free.get('free_gb')} GB).")
    if trend.get("days_to_full") is not None and trend["days_to_full"] <= 30:
        out.append(f"The disk is losing about {abs(trend['gb_per_day'])} GB a day and would fill in about "
                   f"{round(trend['days_to_full'])} days.")
    bat = rep.get("battery") or {}
    if bat.get("health_pct") is not None and bat["health_pct"] < 60:
        out.append(f"The battery holds {bat['health_pct']}% of its original capacity; it is worn.")
    if rep.get("reboot_pending") is True:
        out.append("A restart is waiting to finish updates.")
    ts = rep.get("tailscale")
    if ts is not None and (ts.get("state") != "Running" or not ts.get("self_online")):
        out.append("Tailscale is not connected on this device.")
    return out


# --------------------------------------------------------------------------- collection
def _sys_health():
    mod = sys.modules.get("iris_sys_health")
    if mod is None:
        spec = importlib.util.spec_from_file_location("iris_sys_health", SYS_HEALTH_PATH)
        if spec is None or spec.loader is None:
            raise ImportError(f"cannot load {SYS_HEALTH_PATH}")
        mod = importlib.util.module_from_spec(spec)
        sys.modules["iris_sys_health"] = mod
        spec.loader.exec_module(mod)
    return mod


async def _collect_local() -> dict:
    return await asyncio.to_thread(_sys_health().collect)


async def _collect_remote(device_id: str) -> dict:
    agent_ws = devices.get_agent_ws(device_id)
    if agent_ws is None:
        return {"ok": False, "error": f"device '{device_id}' has no active agent connection"}
    request_id = str(uuid.uuid4())
    future = asyncio.get_running_loop().create_future()
    remote_exec._pending_exec[request_id] = (future, agent_ws)
    try:
        await agent_ws.send_json({"type": "health_report", "request_id": request_id})
        return await asyncio.wait_for(future, timeout=REPORT_TIMEOUT_S)
    except asyncio.TimeoutError:
        return {"ok": False, "error": "the device did not answer in time (its agent may need updating)"}
    except Exception as e:  # noqa: BLE001 - any transport failure is a tool error
        return {"ok": False, "error": f"could not reach the device agent ({type(e).__name__})"}
    finally:
        remote_exec._pending_exec.pop(request_id, None)


async def _fetch_default(device_id: str, is_local: bool) -> dict:
    return await (_collect_local() if is_local else _collect_remote(device_id))


FETCH = _fetch_default            # tests swap this for recorded reports
NOW = time.time


async def machine_health(device: str | None, origin_device_id: str | None) -> dict:
    target = device or origin_device_id or devices.get_hub_device_id()
    if not target or not isinstance(target, str):
        return {"ok": False, "error": "no device to check; say which one"}
    resolved, err = devices.resolve_device(target)
    if resolved is None:
        return {"ok": False, "error": err or f"device '{target}' is not connected"}
    is_local = devices.is_hub_device(resolved) or devices.refers_to_hub(resolved)
    try:
        rep = await FETCH(resolved, is_local)
    except Exception as e:  # noqa: BLE001 - a collector bug must not crash the turn
        log.warning("health collect failed: %s", type(e).__name__)
        return {"ok": False, "error": "the health check failed"}
    if not isinstance(rep, dict) or not rep.get("ok"):
        why = rep.get("error") if isinstance(rep, dict) else None
        return {"ok": False, "error": str(why or "the device returned no health report")[:200]}
    rep = {k: v for k, v in rep.items() if k not in ("type", "request_id")}
    free = rep.get("disk_free") or {}
    now = NOW()
    if isinstance(free.get("free_gb"), (int, float)) and isinstance(free.get("total_gb"), (int, float)):
        try:
            record_disk(resolved, free["free_gb"], free["total_gb"], now)
        except sqlite3.Error as e:
            log.warning("disk trend write failed: %s", type(e).__name__)
    trend = forecast(points(resolved, now))
    return {"ok": True, "device": resolved, "report": rep, "disk_trend": trend, "findings": findings(rep, trend)}


async def run(name: str, args: dict, origin_device_id: str | None = None) -> dict:
    a = args if isinstance(args, dict) else {}
    if name != "machine_health":
        return {"ok": False, "error": f"unknown tool: {name}"}
    return await machine_health(a.get("device") if isinstance(a.get("device"), str) else None, origin_device_id)
