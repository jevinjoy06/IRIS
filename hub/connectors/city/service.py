"""City conditions service: cached, attributed, read-only answers from the allowlisted public sources.

Output contract of every tool: compact items plus ``as_of`` (the OLDEST fetch time among the sources used),
``stale`` (as_of older than 2x the source's freshness, or served from cache after a failed refresh), and the
attribution of every source used. Nothing here stores or returns data about a person or vehicle.
"""
from __future__ import annotations

import logging
import os
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from hub.connectors.city import guard, net, parsers
from hub.connectors.city.sources import SOURCES, SourceSpec

log = logging.getLogger("iris.connectors.city")

TZ = ZoneInfo("America/Chicago")
DEFAULT_LAT, DEFAULT_LON = 30.63, -96.33           # College Station, rounded (never more precise than 2 decimals)
_DT_BASE = "https://services.arcgis.com/KTcxiTD9dsQw4r7Z/ArcGIS/rest/services"
DT_LAYERS = (f"{_DT_BASE}/DriveTexas_Lines/FeatureServer/0/query", f"{_DT_BASE}/DriveTexas_Points/FeatureServer/0/query")
BRAZOS_ENVELOPE = "-96.75,30.40,-95.95,30.95"      # Brazos County, lon/lat
NWS_ALERTS = "https://api.weather.gov/alerts/active"
NWS_POINTS = "https://api.weather.gov/points/{lat},{lon}"
CODEMAROON_FEED = "https://codemaroon.tamu.edu/feed.xml"
TRAFFIC_TYPES = ("crash", "closure", "construction", "hazard", "flood")
MAX_GTFS_FILE = 40_000_000

_cache: dict[str, tuple[datetime, object]] = {}
_gtfs: dict[str, object] = {}


def _now() -> datetime:
    return datetime.now(timezone.utc)


def config(name: str, default=None):
    """One non-secret connector setting (hub.connectors.configstore); ``default`` if unreadable."""
    try:
        from hub.connectors import configstore
        from hub.connectors.city import MANIFEST
        v = configstore.get_value(MANIFEST, name, default)
        return default if v is None else v
    except Exception as e:  # noqa: BLE001 - settings unavailable: safe default
        log.debug("city config %s unreadable: %s", name, type(e).__name__)
        return default


def reset() -> None:
    _cache.clear()
    _gtfs.clear()
    net.reset()


def enabled(source_id: str) -> bool:
    """A source runs only when the owner acknowledged it AND its reviewed terms (if any) have not expired."""
    spec = SOURCES.get(source_id)
    ack = config("acknowledged_sources", []) or []
    return bool(spec and source_id in ack and spec.tos_status() != "expired")


def location() -> tuple[float, float]:
    try:
        lat, lon = round(float(config("lat", DEFAULT_LAT)), 2), round(float(config("lon", DEFAULT_LON)), 2)
    except (TypeError, ValueError):
        return DEFAULT_LAT, DEFAULT_LON
    return (lat, lon) if guard.in_texas(lat, lon) else (DEFAULT_LAT, DEFAULT_LON)


def _contact() -> str:
    return str(config("contact", "") or "")


async def _cached(spec: SourceSpec, key: str, loader):
    """(value, fetched_at, stale). Fresh cache wins; on a failed refresh the old value is served marked stale."""
    now = _now()
    hit = _cache.get(key)
    if hit and (now - hit[0]).total_seconds() < spec.ttl_s:
        return hit[1], hit[0], False
    try:
        value = await loader()
    except net.FetchError:
        if hit:
            return hit[1], hit[0], True
        raise
    _cache[key] = (now, value)
    return value, now, False


def _is_stale(spec: SourceSpec, fetched: datetime, flagged: bool) -> bool:
    return flagged or (_now() - fetched).total_seconds() > 2 * spec.ttl_s


# ------------------------------------------------------------------ source loaders
async def _traffic() -> list[dict]:
    out: list[dict] = []
    errs = 0
    for url in DT_LAYERS:
        params = {"where": "1=1", "geometry": BRAZOS_ENVELOPE, "geometryType": "esriGeometryEnvelope", "inSR": "4326",
                  "spatialRel": "esriSpatialRelIntersects", "outFields": "*", "outSR": "4326", "f": "geojson",
                  "resultRecordCount": "500"}
        try:
            out += parsers.parse_drivetexas(await net.get(url, source="drivetexas", contact=_contact(), params=params,
                                                          accept="application/geo+json, application/json"))
        except net.FetchError:
            errs += 1
    if errs == len(DT_LAYERS):
        raise net.FetchError("DriveTexas is unavailable")
    return out


async def _alerts() -> list[dict]:
    lat, lon = location()
    body = await net.get(NWS_ALERTS, source="nws", contact=_contact(), params={"point": f"{lat},{lon}"},
                         accept="application/geo+json")
    return parsers.parse_nws_alerts(body)


async def _forecast() -> list[dict]:
    lat, lon = location()
    url = parsers.parse_nws_points(await net.get(NWS_POINTS.format(lat=lat, lon=lon), source="nws",
                                                 contact=_contact(), accept="application/geo+json"))
    if not url:
        raise net.FetchError("the forecast location was not recognised")
    return parsers.parse_nws_forecast(await net.get(url, source="nws", contact=_contact(),
                                                    accept="application/geo+json"))


async def _campus() -> list[dict]:
    body = await net.get(CODEMAROON_FEED, source="codemaroon", contact=_contact(), accept="application/rss+xml, */*")
    return parsers.parse_codemaroon(body, _now())


async def _load_gtfs() -> parsers.Gtfs:
    path, url = config("gtfs_path", ""), config("gtfs_url", "")
    if path:
        try:
            if os.path.getsize(path) > MAX_GTFS_FILE:
                raise net.FetchError("the GTFS file is too large")
            with open(path, "rb") as fh:
                data = fh.read()
        except OSError:
            raise net.FetchError("the GTFS file could not be read") from None
    elif url:
        data = await net.get(url, source="gtfs", contact=_contact(), accept="application/zip, */*")
    else:
        raise net.FetchError("no transit schedule is configured (set gtfs_url or gtfs_path)")
    try:
        return parsers.parse_gtfs(data)
    except ValueError as e:
        raise net.FetchError(str(e)) from None


# ------------------------------------------------------------------ result envelope
def _envelope(used: list[tuple[SourceSpec, datetime, bool]], items: list, notes: list[str], **extra) -> dict:
    if not used:
        return {"ok": False, "error": " ".join(notes) or "No city-data source is enabled.", "items": []}
    oldest = min(f for _s, f, _x in used)
    stale = any(_is_stale(s, f, x) for s, f, x in used)
    return {"ok": True, "as_of": oldest.astimezone(TZ).strftime("%Y-%m-%d %I:%M %p %Z"), "stale": stale,
            "items": items, "sources": sorted({s.attribution for s, _f, _x in used}), "notes": notes,
            "reminder": "State the time (as_of) and the source name when you answer. Report conditions only.", **extra}


_DISABLED = ("{name} is not enabled. The owner must verify its terms (docs/city-data/TERMS.md) and list '{sid}' under "
             "acknowledged_sources in the City conditions connector settings.")


async def _source(sid: str, key: str, loader, used: list, notes: list[str]):
    spec = SOURCES[sid]
    if not enabled(sid):
        notes.append(_DISABLED.format(name=spec.name, sid=sid))
        return None
    try:
        value, fetched, stale = await _cached(spec, key, loader)
    except net.FetchError as e:
        notes.append(f"{spec.name}: {e}")
        return None
    used.append((spec, fetched, stale))
    return value


def _sorted(items: list[dict]) -> list[dict]:
    return sorted(items, key=lambda i: -parsers.SEV_ORDER.get(i.get("severity", "info"), 0))


# ------------------------------------------------------------------ tools
async def city_conditions(args: dict) -> dict:
    """Road incidents, weather alerts and campus alerts for the home area (read-only)."""
    args = args if isinstance(args, dict) else {}
    road, err = guard.check_road_arg(args.get("where"))
    if err:
        return {"ok": False, "error": err}
    types = args.get("types")
    if types is not None and (not isinstance(types, list) or not all(t in ("traffic", "weather", "campus") for t in types)):
        return {"ok": False, "error": "types must be a list of: traffic, weather, campus"}
    want = set(types or ("traffic", "weather", "campus"))
    used: list = []
    notes: list[str] = []
    items: list[dict] = []
    if "traffic" in want:
        traffic = await _source("drivetexas", "dt:traffic", _traffic, used, notes) or []
        if road:
            traffic = [i for i in traffic if road.lower() in f"{i['where_text']} {i['headline']}".lower()]
        items += traffic
    if "weather" in want:
        items += await _source("nws", "nws:alerts", _alerts, used, notes) or []
    if "campus" in want:
        items += await _source("codemaroon", "cm:feed", _campus, used, notes) or []
    shown = [{k: v for k, v in i.items() if k not in ("expires", "event", "source_id")} | {"source": SOURCES[i["source_id"]].name}
             for i in _sorted(items)[:parsers.MAX_ITEMS]]
    env = _envelope(used, shown, notes)
    if env["ok"] and not shown:
        env["summary"] = "Nothing reported."
    return env


async def city_weather(args: dict) -> dict:
    """NWS alerts and the short-range forecast for the home area (read-only)."""
    used: list = []
    notes: list[str] = []
    alerts = await _source("nws", "nws:alerts", _alerts, used, notes) or []
    forecast = await _source("nws", "nws:forecast", _forecast, used, notes) or []
    env = _envelope(used, [{k: v for k, v in a.items() if k not in ("source_id",)} for a in alerts], notes,
                    forecast=forecast)
    return env


async def city_next_bus(args: dict) -> dict:
    """Next SCHEDULED departures (no live vehicle tracking exists or is used)."""
    args = args if isinstance(args, dict) else {}
    route, stop = args.get("route"), args.get("stop")
    for v in (route, stop):
        if v is not None and (not isinstance(v, str) or not guard._ROAD_OK.match(v.strip()) or guard.has_pii(v)):
            return {"ok": False, "error": "route and stop must be a short route name and stop name"}
    if not route and not stop:
        return {"ok": False, "error": "give a route and/or a stop name"}
    used: list = []
    notes: list[str] = []
    g = await _source("gtfs", "gtfs:static", _load_gtfs, used, notes)
    if g is None:
        return _envelope(used, [], notes)
    deps = parsers.next_departures(g, (route or "").strip() or None, (stop or "").strip() or None,
                                   _now().astimezone(TZ))
    env = _envelope(used, deps, notes, schedule_only=True)
    if env["ok"]:
        env["reminder"] = "Say these are scheduled times only (no live tracking), with the time and source."
        if not deps:
            env["summary"] = "No scheduled departures found."
    return env


# ------------------------------------------------------------------ proactive events (via Connector.poll)
async def poll(state: dict) -> tuple[list[dict], dict]:
    """New high-signal conditions since the last poll: campus alerts, NWS warnings, closures/floods.
    Returns (events, new_state). Each event carries the fields of hub.connectors.base.Event."""
    seen = set((state or {}).get("seen", []))
    used: list = []
    notes: list[str] = []
    found: list[dict] = []
    found += await _source("codemaroon", "cm:feed", _campus, used, notes) or []
    found += await _source("nws", "nws:alerts", _alerts, used, notes) or []
    found += [i for i in await _source("drivetexas", "dt:traffic", _traffic, used, notes) or []
              if i["type"] in ("closure", "flood")]
    events, now_seen = [], set()
    for i in found:
        sev = i["severity"]
        if parsers.SEV_ORDER.get(sev, 0) < parsers.SEV_ORDER["severe"]:
            continue
        now_seen.add(i["id"])
        if i["id"] in seen:
            continue
        spec = SOURCES[i["source_id"]]
        events.append({"kind": "city", "key": i["id"], "title": i["headline"], "detail": i["where_text"],
                       "severity": "high" if sev == "extreme" or i["type"] == "campus_alert" else "medium",
                       "data": {"untrusted": True, "source": spec.name, "city_type": i["type"], "why":
                                f"{spec.attribution} reported a {sev} condition."}, "taint": "private"})
    return events, {"seen": sorted(now_seen | (seen if not used else set()))[:500]}


def summarize(tool: str, args: dict) -> str:
    return f"{tool} (read-only public conditions lookup)"


def log_summary(tool: str, args: dict) -> str:
    return f"{tool}({','.join(sorted(args or {}))})"


def loggable_args(args: dict) -> dict:
    """Only argument names and sizes: a `where` value could be a place name the user cares about."""
    return {k: f"<{len(str(v))} chars>" for k, v in (args or {}).items()}
