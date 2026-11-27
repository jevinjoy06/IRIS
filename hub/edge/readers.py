"""Fenced read adapter over the edge store for tools (SA-W6-D M3 / L8).

The ONLY consumer of edge data outside the owner API. Contract:
* owner-bound: reads the local store as the owner; nothing is keyed by caller input except a device/home filter that is matched
  against registry rows, never interpolated;
* numeric summaries only (min/max/mean/first/last/change/ages); ``kind == "sensor"`` events only (no audio, presence, firmware, caps);
* every string (device name, home, sensor name, unit) is re-validated against the ingest allow-lists and the row is dropped on mismatch;
* revoked and quarantined devices are excluded;
* NO side effects: it does not call ``list_devices()``/``get_device()`` (which run ``sweep()``: purges, ``edge_offline`` signals).
Stored events from past consent windows remain readable (consent gates ingest, not owner reads).
"""
from __future__ import annotations

import math
import re

from hub import sensor_feed
from hub.edge import registry as _reg

MAX_DEVICES = 20
_UNIT_OK = re.compile(r"[A-Za-z0-9%/ .]{0,8}")


def _now() -> float:
    return _reg.now()


def _devices() -> list[dict]:
    """Active (not revoked, not quarantined) devices, read-only (no sweep)."""
    out = []
    with _reg.db() as conn:
        for r in conn.execute("SELECT grant_id, name, home_id, quarantined_at FROM edge_devices ORDER BY registered").fetchall():
            if r["quarantined_at"] or _reg._revoked(conn, r["grant_id"]):
                continue
            out.append({"device_id": r["grant_id"], "name": r["name"], "home_id": r["home_id"]})
    return out


def _events(grant_id: str, limit: int) -> list[dict]:
    return _reg.recent_events(grant_id, limit)


def _valid_device(d: dict) -> bool:
    try:
        _reg.clean_name(d.get("name"))
        _reg.clean_home(d.get("home_id"))
    except _reg.EdgeError:
        return False
    return True


def sensor_summary(minutes: float, sensor: str | None = None, device: str | None = None, home: str | None = None,
                   buckets: int = 0) -> dict:
    devices = [d for d in _devices() if _valid_device(d)]
    if device:
        q = device.strip().lower()
        devices = [d for d in devices if d["name"].lower() == q or d["device_id"] == device.strip()]
        if not devices:
            raise LookupError("no such active edge device")
    if home:
        devices = [d for d in devices if d.get("home_id") == home.strip().lower()]
    now = _now()
    since = now - minutes * 60
    rows: list[dict] = []
    for d in devices[:MAX_DEVICES]:
        series: dict[tuple[str, str], list[tuple[float, float]]] = {}
        for ev in _events(d["device_id"], 200):
            if ev.get("kind") != "sensor":
                continue
            ts, name, val, unit = ev.get("ts_hub"), ev.get("name"), ev.get("value"), ev.get("unit") or ""
            if isinstance(ts, bool) or not isinstance(ts, (int, float)) or ts < since:
                continue
            if not isinstance(name, str) or _reg._SAFE_KEY.fullmatch(name) is None:
                continue
            if not isinstance(unit, str) or _UNIT_OK.fullmatch(unit) is None:
                continue
            if isinstance(val, bool) or not isinstance(val, (int, float)) or not math.isfinite(val) or abs(val) > 1e9:
                continue
            if sensor and name != sensor:
                continue
            series.setdefault((name, unit), []).append((float(ts), float(val)))
        for (name, unit), pts in sorted(series.items()):
            pts.sort()
            vals = [v for _, v in pts]
            row = {"device": d["name"], "home": d.get("home_id"), "sensor": name, "unit": unit, "count": len(pts),
                   "min": min(vals), "max": max(vals), "mean": round(sum(vals) / len(vals), 4),
                   "first": vals[0], "last": vals[-1], "change": round(vals[-1] - vals[0], 4),
                   "first_age_s": round(now - pts[0][0], 1), "last_age_s": round(now - pts[-1][0], 1)}
            if buckets:
                span = max(pts[-1][0] - pts[0][0], 1e-9)
                grid: list[list[float]] = [[] for _ in range(buckets)]
                for t, v in pts:
                    grid[min(buckets - 1, int((t - pts[0][0]) / span * buckets))].append(v)
                row["series"] = [round(sum(g) / len(g), 4) for g in grid if g]
            rows.append(row)
    return {"devices_considered": len(devices), "rows": rows}


sensor_feed.register(sensor_summary)
