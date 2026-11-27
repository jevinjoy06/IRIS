"""Pure parsers for the city sources. Each copies ONLY allowlisted fields (G6) and never raises on hostile input.

Output items share one compact shape: ``{id, type, severity, road, direction, where_text, headline, since, status,
source_id}``. There is no field for a person, plate, vehicle or device (G2).
"""
from __future__ import annotations

import csv
import io
import json
import re
import zipfile
from datetime import date, datetime, timedelta, timezone
from email.utils import parsedate_to_datetime

from hub.connectors.city import guard
from hub.connectors.feeds import rss

MAX_ITEMS = 60
SEV_ORDER = {"info": 0, "minor": 1, "moderate": 2, "severe": 3, "extreme": 4}

# ------------------------------------------------------------------ DriveTexas (ArcGIS GeoJSON)
# CNSTRT_TYPE_CD per design 2.4: A accident, C construction, D damage, I snow/ice, F flood, X evacuation,
# Y contraflow, O other, Z closed.
_DT_TYPES = {"A": ("crash", "moderate"), "C": ("construction", "minor"), "D": ("hazard", "moderate"),
             "I": ("hazard", "moderate"), "F": ("flood", "severe"), "X": ("hazard", "severe"),
             "Y": ("hazard", "moderate"), "Z": ("closure", "severe"), "O": ("hazard", "minor")}
_DT_LABEL = {"A": "Crash", "C": "Construction", "D": "Road damage", "I": "Snow/ice", "F": "Flooding",
             "X": "Evacuation route", "Y": "Contraflow", "O": "Road condition", "Z": "Road closed"}
_ROAD_KEYS = ("HIGHWAY_NAME", "HIGHWAY", "ROAD_NAME", "RDWAY_NAME")
_DIR_KEYS = ("DIRECTION", "TRAVEL_DIRECTION")
_START_KEYS = ("START_TIME", "START_DATE", "INCIDENT_DATE")
_DIRS = {"N": "NB", "S": "SB", "E": "EB", "W": "WB", "NB": "NB", "SB": "SB", "EB": "EB", "WB": "WB",
         "NORTH": "NB", "SOUTH": "SB", "EAST": "EB", "WEST": "WB", "BOTH": "both"}


def _first(props: dict, keys) -> object:
    return next((props[k] for k in keys if props.get(k) not in (None, "")), None)


def _iso(v: object) -> str | None:
    """ArcGIS epoch-ms or ISO text -> UTC ISO string, else None."""
    try:
        if isinstance(v, (int, float)) and not isinstance(v, bool) and 0 < v < 4_102_444_800_000:
            return datetime.fromtimestamp(v / 1000, tz=timezone.utc).isoformat()
        if isinstance(v, str) and v.strip():
            d = datetime.fromisoformat(v.strip().replace("Z", "+00:00"))
            return (d if d.tzinfo else d.replace(tzinfo=timezone.utc)).astimezone(timezone.utc).isoformat()
    except (ValueError, OverflowError, OSError):
        return None
    return None


def _point(geom: object) -> tuple[float, float] | None:
    """A representative (lat, lon) from a GeoJSON geometry, validated to Texas. Used only for the area filter."""
    try:
        c = geom["coordinates"] if isinstance(geom, dict) else None
        while isinstance(c, list) and c and isinstance(c[0], list):
            c = c[len(c) // 2] if isinstance(c[0][0], list) else c[0]
        lon, lat = float(c[0]), float(c[1])
    except (KeyError, TypeError, ValueError, IndexError):
        return None
    return (lat, lon) if guard.in_texas(lat, lon) else None


def parse_drivetexas(body: bytes | str) -> list[dict]:
    try:
        data = json.loads(body)
        feats = data.get("features") if isinstance(data, dict) else None
    except (ValueError, TypeError):
        return []
    out: list[dict] = []
    for f in (feats if isinstance(feats, list) else [])[:500]:
        if not isinstance(f, dict) or not isinstance(f.get("properties"), dict):
            continue
        p = f["properties"]
        if _point(f.get("geometry")) is None:
            continue
        code = str(p.get("CNSTRT_TYPE_CD") or "").strip().upper()[:1]
        if code not in _DT_TYPES:
            continue
        etype, sev = _DT_TYPES[code]
        road = guard.clean_text(_first(p, _ROAD_KEYS) or "", 40) or None
        d = _DIRS.get(str(_first(p, _DIR_KEYS) or "").strip().upper())
        desc = guard.scrub_text(p.get("DESCRIPTION") or p.get("CNSTRT_DSCR") or "", 160)
        label = _DT_LABEL[code]
        where = " ".join(x for x in (road, d) if x) or "area"
        oid = guard.clean_text(p.get("OBJECTID") or p.get("ID") or f"{code}-{where}", 60)
        out.append({"id": f"drivetexas:{oid}", "type": etype, "severity": sev, "road": road, "direction": d,
                    "where_text": where, "headline": desc or f"{label} on {where}", "since": _iso(_first(p, _START_KEYS)),
                    "status": "active", "source_id": "drivetexas"})
    return out


# ------------------------------------------------------------------ NWS
_NWS_SEV = {"extreme": "extreme", "severe": "severe", "moderate": "moderate", "minor": "minor"}


def _nws_type(event: str) -> str:
    return "flood" if "flood" in event.lower() else "weather_alert"


def parse_nws_alerts(body: bytes | str) -> list[dict]:
    try:
        data = json.loads(body)
        feats = data.get("features") if isinstance(data, dict) else None
    except (ValueError, TypeError):
        return []
    out: list[dict] = []
    for f in (feats if isinstance(feats, list) else [])[:100]:
        p = f.get("properties") if isinstance(f, dict) else None
        if not isinstance(p, dict) or str(p.get("status", "Actual")).lower() != "actual":
            continue
        event = guard.clean_text(p.get("event"), 60)
        if not event:
            continue
        sev = _NWS_SEV.get(str(p.get("severity", "")).lower(), "info")
        # Warnings are the actionable products; Watch -> moderate, Advisory -> minor (design 2.4).
        if event.lower().endswith("warning") and SEV_ORDER[sev] < SEV_ORDER["severe"]:
            sev = "severe"
        elif event.lower().endswith("watch"):
            sev = "moderate"
        elif event.lower().endswith("advisory"):
            sev = "minor"
        out.append({"id": "nws:" + guard.clean_text(p.get("id") or f.get("id") or event, 120), "type": _nws_type(event),
                    "severity": sev, "road": None, "direction": None,
                    "where_text": guard.clean_text(p.get("areaDesc"), 100),
                    "headline": guard.clean_text(p.get("headline") or event, 160), "since": _iso(p.get("effective")),
                    "expires": _iso(p.get("expires")), "status": "active", "source_id": "nws", "event": event})
    return out


def parse_nws_points(body: bytes | str) -> str | None:
    """The forecast URL from a /points response (the caller re-checks its host against the allowlist)."""
    try:
        u = json.loads(body)["properties"]["forecast"]
    except (ValueError, TypeError, KeyError):
        return None
    return u if isinstance(u, str) else None


def parse_nws_forecast(body: bytes | str, limit: int = 6) -> list[dict]:
    try:
        periods = json.loads(body)["properties"]["periods"]
    except (ValueError, TypeError, KeyError):
        return []
    out = []
    for p in (periods if isinstance(periods, list) else [])[:limit]:
        if not isinstance(p, dict):
            continue
        t = p.get("temperature")
        out.append({"name": guard.clean_text(p.get("name"), 40),
                    "temp": t if isinstance(t, (int, float)) and not isinstance(t, bool) else None,
                    "unit": guard.clean_text(p.get("temperatureUnit"), 2),
                    "wind": guard.clean_text(p.get("windSpeed"), 20),
                    "summary": guard.clean_text(p.get("shortForecast"), 100),
                    "rain_chance": (p.get("probabilityOfPrecipitation") or {}).get("value")
                    if isinstance(p.get("probabilityOfPrecipitation"), dict) else None})
    return out


# ------------------------------------------------------------------ Code Maroon (RSS)
def parse_codemaroon(body: bytes | str, now: datetime, max_age: timedelta = timedelta(hours=24)) -> list[dict]:
    """Recent campus alerts. The feed archive is long, so only items from the last 24 h count as active."""
    try:
        _title, items = rss.parse_feed(body, 20)
    except rss.FeedError:
        return []
    out, seen = [], set()
    for it in items:
        try:
            when = parsedate_to_datetime(it.published)
            when = when if when.tzinfo else when.replace(tzinfo=timezone.utc)
        except (TypeError, ValueError):
            continue
        if now - when > max_age or when - now > timedelta(hours=1):
            continue
        title = guard.clean_text(it.title, 160)
        key = it.link or title + it.published
        if not title or key in seen:
            continue
        seen.add(key)
        out.append({"id": "codemaroon:" + guard.clean_text(key, 120), "type": "campus_alert", "severity": "extreme",
                    "road": None, "direction": None, "where_text": "Texas A&M campus", "headline": title,
                    "since": when.astimezone(timezone.utc).isoformat(), "status": "active",
                    "source_id": "codemaroon", "url": it.link if it.link.startswith("https://codemaroon.tamu.edu") else None})
    return out


# ------------------------------------------------------------------ GTFS static (schedule only)
MAX_MEMBER_BYTES = 40_000_000


class Gtfs:
    """Schedule tables loaded from a GTFS zip. No vehicle positions exist here (G2)."""

    def __init__(self) -> None:
        self.stops: dict[str, str] = {}
        self.routes: dict[str, str] = {}                    # route_id -> short name
        self.trips: dict[str, tuple[str, str]] = {}         # trip_id -> (route_id, service_id)
        self.times: list[tuple[str, int, str]] = []         # (stop_id, seconds, trip_id)
        self.calendar: dict[str, tuple[set[int], date, date]] = {}
        self.exceptions: dict[tuple[str, date], int] = {}


def _rows(zf: zipfile.ZipFile, name: str):
    try:
        info = zf.getinfo(name)
    except KeyError:
        return []
    if info.file_size > MAX_MEMBER_BYTES:                    # gzip-bomb guard
        raise ValueError(f"{name} is too large")
    with zf.open(name) as fh:
        return list(csv.DictReader(io.TextIOWrapper(fh, encoding="utf-8-sig", errors="replace")))


def _secs(t: str) -> int | None:
    m = re.fullmatch(r"\s*(\d{1,3}):(\d{2}):(\d{2})\s*", t or "")
    return int(m[1]) * 3600 + int(m[2]) * 60 + int(m[3]) if m else None


def _d(s: str) -> date | None:
    try:
        return datetime.strptime(s.strip(), "%Y%m%d").date()
    except (ValueError, AttributeError):
        return None


def parse_gtfs(data: bytes) -> Gtfs:
    """Load a GTFS zip. Raises ValueError on a malformed or oversized archive."""
    try:
        zf = zipfile.ZipFile(io.BytesIO(data))
        g = Gtfs()
        for r in _rows(zf, "stops.txt"):
            g.stops[r.get("stop_id", "")] = guard.clean_text(r.get("stop_name"), 80)
        for r in _rows(zf, "routes.txt"):
            g.routes[r.get("route_id", "")] = guard.clean_text(r.get("route_short_name") or r.get("route_long_name"), 30)
        for r in _rows(zf, "trips.txt"):
            g.trips[r.get("trip_id", "")] = (r.get("route_id", ""), r.get("service_id", ""))
        for r in _rows(zf, "stop_times.txt"):
            s = _secs(r.get("departure_time") or r.get("arrival_time") or "")
            if s is not None and r.get("trip_id") in g.trips:
                g.times.append((r.get("stop_id", ""), s, r["trip_id"]))
        days = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
        for r in _rows(zf, "calendar.txt"):
            a, b = _d(r.get("start_date", "")), _d(r.get("end_date", ""))
            if a and b:
                g.calendar[r.get("service_id", "")] = ({i for i, n in enumerate(days) if r.get(n) == "1"}, a, b)
        for r in _rows(zf, "calendar_dates.txt"):
            d = _d(r.get("date", ""))
            if d and r.get("exception_type") in ("1", "2"):
                g.exceptions[(r.get("service_id", ""), d)] = int(r["exception_type"])
    except (zipfile.BadZipFile, KeyError, ValueError, csv.Error, OSError) as e:
        raise ValueError("not a usable GTFS archive") from e
    if not g.stops or not g.times:
        raise ValueError("GTFS archive has no schedule")
    return g


def _active(g: Gtfs, service: str, day: date) -> bool:
    ex = g.exceptions.get((service, day))
    if ex is not None:
        return ex == 1
    cal = g.calendar.get(service)
    return bool(cal and day.weekday() in cal[0] and cal[1] <= day <= cal[2])


def next_departures(g: Gtfs, route: str | None, stop: str | None, now: datetime, n: int = 3) -> list[dict]:
    """Next scheduled departures at stops matching ``stop`` (name substring) for ``route`` (short name).
    Handles service after midnight (times >= 24:00 belong to the previous service day)."""
    stop_ids = {sid for sid, nm in g.stops.items() if not stop or stop.lower() in nm.lower()}
    route_ids = {rid for rid, nm in g.routes.items() if not route or route.lower() == nm.lower()}
    today = now.date()
    now_s = now.hour * 3600 + now.minute * 60 + now.second
    found: list[tuple[int, str, str, str]] = []
    for offset, day in ((0, today), (-86400, today - timedelta(days=1)), (86400, today + timedelta(days=1))):
        for sid, secs, tid in g.times:
            if sid not in stop_ids:
                continue
            rid, svc = g.trips[tid]
            if rid not in route_ids or not _active(g, svc, day):
                continue
            t = secs + offset                       # seconds relative to today's midnight
            if t >= now_s and t - now_s < 86400:
                found.append((t, g.routes.get(rid, rid), g.stops[sid], tid))
    found.sort()
    out, seen = [], set()
    for t, rname, sname, tid in found:
        if (t, rname, sname) in seen:
            continue
        seen.add((t, rname, sname))
        out.append({"route": rname, "stop": sname, "departs": f"{(t // 3600) % 24:02d}:{(t % 3600) // 60:02d}",
                    "in_minutes": (t - now_s) // 60, "schedule_only": True})
        if len(out) >= n:
            break
    return out
