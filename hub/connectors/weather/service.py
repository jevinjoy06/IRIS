"""Weather logic: validate input, geocode (Open-Meteo), fetch + schema-validate the forecast, cache, format.

Nothing from the provider is trusted: every number must be a finite, range-checked JSON number, dates must match
YYYY-MM-DD, weather codes map to OUR descriptions (provider text is never passed through except the place name, which
is stripped of control/bidi/angle characters and capped). The coordinates sent upstream are rounded to 2 decimals
(about 1 km) and never logged above DEBUG.
"""
from __future__ import annotations

import logging
import math
import re
import time
import unicodedata
from typing import Callable

from hub import text_safety
from hub.connectors.weather import net

log = logging.getLogger("iris.connectors.weather")

SOURCE = "Open-Meteo.com (CC BY 4.0)"
MAX_DAYS = 7
GEO_TTL_S = 24 * 3600
WX_TTL_S = 600
CACHE_MAX = 64
UNITS = ("metric", "imperial")

_now: Callable[[], float] = time.monotonic
_cache: dict[tuple, tuple[float, dict]] = {}

# letters (any script), digits, space and . , ' - ( ) only; no angle brackets, quotes, slashes, control chars
_PLACE_OK = re.compile(r"^[^\W_][\w .,'’()\-]{0,78}$", re.UNICODE)
_CTRL = re.compile("[\\x00-\\x1f\\x7f-\\x9f\\u200b-\\u200f\\u202a-\\u202e\\u2066-\\u2069\\ufeff<>]+")
_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_TIME = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}$")

# WMO weather interpretation codes (our wording, not the provider's)
WMO = {0: "clear sky", 1: "mainly clear", 2: "partly cloudy", 3: "overcast", 45: "fog", 48: "freezing fog",
       51: "light drizzle", 53: "drizzle", 55: "heavy drizzle", 56: "light freezing drizzle", 57: "freezing drizzle",
       61: "light rain", 63: "rain", 65: "heavy rain", 66: "light freezing rain", 67: "freezing rain",
       71: "light snow", 73: "snow", 75: "heavy snow", 77: "snow grains", 80: "light rain showers",
       81: "rain showers", 82: "violent rain showers", 85: "light snow showers", 86: "heavy snow showers",
       95: "thunderstorm", 96: "thunderstorm with hail", 99: "severe thunderstorm with hail"}


class WeatherError(Exception):
    """User-safe error message."""


def reset() -> None:
    _cache.clear()
    net.reset()


def config(name: str, default=None):
    try:
        from hub.connectors import configstore
        from hub.connectors.weather import MANIFEST
        v = configstore.get_value(MANIFEST, name, default)
        return default if v is None else v
    except Exception as e:  # noqa: BLE001 - settings unavailable: safe default
        log.debug("weather config %s unreadable: %s", name, type(e).__name__)
        return default


# ------------------------------------------------------------------ input validation
def clean_text(text: object, cap: int = 80) -> str:
    s = unicodedata.normalize("NFKC", str(text if text is not None else ""))
    s = text_safety.strip(s)          # SA-W6-D L7: the central invisible/smuggling list (tag block, WJ, ALM, ...), not our own
    s = " ".join(_CTRL.sub(" ", s).split())
    return s if len(s) <= cap else s[:cap - 1] + "…"


def _number(v: object) -> float | None:
    if isinstance(v, bool):
        return None
    if isinstance(v, str):
        try:
            v = float(v.strip())
        except ValueError:
            return None
    try:
        if isinstance(v, (int, float)) and math.isfinite(v):
            return float(v)
    except OverflowError:             # SA-W6-D L9: an integer beyond float range is just a bad number
        return None
    return None


def parse_args(args: dict, *, default_days: int) -> dict:
    """Validated {place|None, lat, lon, units, days}. Raises WeatherError."""
    a = args if isinstance(args, dict) else {}
    place, lat_raw, lon_raw = a.get("place"), a.get("latitude"), a.get("longitude")
    has_coords = lat_raw not in (None, "") or lon_raw not in (None, "")
    out: dict = {"place": None, "lat": None, "lon": None}
    if has_coords:
        if place not in (None, ""):
            raise WeatherError("give either a place name or latitude/longitude, not both")
        lat, lon = _number(lat_raw), _number(lon_raw)
        if lat is None or lon is None:
            raise WeatherError("latitude and longitude must both be finite numbers")
        if not (-90 <= lat <= 90 and -180 <= lon <= 180):
            raise WeatherError("latitude must be -90..90 and longitude -180..180")
        out.update(lat=round(lat, 2), lon=round(lon, 2))
    else:
        if place in (None, ""):
            place = config("default_place", "")
        if not isinstance(place, str) or not place.strip():
            raise WeatherError("say which place (city name) or give latitude and longitude")
        p = unicodedata.normalize("NFKC", place).strip()
        if len(p) < 2 or len(p) > 80 or not _PLACE_OK.match(p):
            raise WeatherError("the place must be a plain city name (letters, digits, spaces, commas, up to 80 chars)")
        out["place"] = p
    units = a.get("units")
    if units in (None, ""):
        units = config("units", "metric")
    if not isinstance(units, str) or units.strip().lower() not in UNITS:
        raise WeatherError("units must be 'metric' or 'imperial'")
    out["units"] = units.strip().lower()
    days = a.get("days")
    if days in (None, ""):
        days = default_days
    d = _number(days)
    if d is None or d != int(d) or not 1 <= d <= MAX_DAYS:
        raise WeatherError(f"days must be a whole number from 1 to {MAX_DAYS}")
    out["days"] = int(d)
    return out


# ------------------------------------------------------------------ cache
def _cached(key: tuple, ttl: float) -> dict | None:
    hit = _cache.get(key)
    if hit and _now() - hit[0] < ttl:
        return hit[1]
    _cache.pop(key, None)
    return None


def _store(key: tuple, value: dict) -> None:
    if len(_cache) >= CACHE_MAX:
        _cache.pop(min(_cache, key=lambda k: _cache[k][0]), None)
    _cache[key] = (_now(), value)


# ------------------------------------------------------------------ geocoding
async def geocode(place: str) -> dict:
    key = ("geo", place.casefold())
    hit = _cached(key, GEO_TTL_S)
    if hit is not None:
        return hit
    try:
        data = await net.get_json(net.GEOCODE_HOST, "/v1/search",
                                  {"name": place, "count": 1, "language": "en", "format": "json"})
    except net.FetchError as e:
        raise WeatherError(str(e)) from None
    res = data.get("results")
    if res is None or (isinstance(res, list) and not res):
        raise WeatherError("no place with that name was found")
    if not isinstance(res, list) or not isinstance(res[0], dict):
        raise WeatherError("the weather service sent an unexpected answer")
    r = res[0]
    raw_lat, raw_lon = r.get("latitude"), r.get("longitude")
    if isinstance(raw_lat, str) or isinstance(raw_lon, str):      # provider numbers must be JSON numbers
        raise WeatherError("the weather service sent an unexpected answer")
    lat, lon = _number(raw_lat), _number(raw_lon)
    if lat is None or lon is None or not (-90 <= lat <= 90 and -180 <= lon <= 180):
        raise WeatherError("the weather service sent an unexpected answer")
    parts = [clean_text(r.get(k), 60) for k in ("name", "admin1", "country") if isinstance(r.get(k), str)]
    label = ", ".join(p for p in parts if p) or "that place"
    out = {"label": label, "lat": round(lat, 2), "lon": round(lon, 2)}
    _store(key, out)
    return out


# ------------------------------------------------------------------ forecast
_CURRENT = {"temperature_2m": (-120, 70), "apparent_temperature": (-150, 90), "relative_humidity_2m": (0, 100),
            "precipitation": (0, 2000), "wind_speed_10m": (0, 500), "wind_direction_10m": (0, 360)}
_DAILY = {"temperature_2m_max": (-120, 70), "temperature_2m_min": (-120, 70), "precipitation_sum": (0, 2000),
          "precipitation_probability_max": (0, 100), "wind_speed_10m_max": (0, 500)}
# bounds are metric; imperial values get generously widened bounds (they only catch absurd values)
_IMP = 2.6


def _val(v: object, bounds: tuple[float, float], imperial: bool) -> float | None:
    if v is None:
        return None
    try:
        bad = isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v)
    except OverflowError:
        bad = True
    if bad:
        raise WeatherError("the weather service sent an unexpected answer")
    lo, hi = bounds
    if imperial:
        lo, hi = (lo * _IMP if lo < 0 else lo), hi * _IMP + 40
    if not lo <= v <= hi:
        raise WeatherError("the weather service sent an out-of-range value")
    return round(float(v), 1)


def _code(v: object) -> tuple[int | None, str]:
    if v is None:
        return None, "unknown"
    if isinstance(v, bool) or not isinstance(v, int) or v not in WMO:
        raise WeatherError("the weather service sent an unexpected answer")
    return v, WMO[v]


def parse_forecast(data: dict, days: int, imperial: bool) -> dict:
    cur, daily = data.get("current"), data.get("daily")
    if not isinstance(cur, dict) or not isinstance(daily, dict):
        raise WeatherError("the weather service sent an unexpected answer")
    t = cur.get("time")
    if not isinstance(t, str) or not _TIME.match(t):
        raise WeatherError("the weather service sent an unexpected answer")
    code, desc = _code(cur.get("weather_code"))
    now = {"time": t, "conditions": desc, "weather_code": code}
    for k, b in _CURRENT.items():
        now[k] = _val(cur.get(k), b, imperial)
    dates = daily.get("time")
    if (not isinstance(dates, list) or not 1 <= len(dates) <= 16
            or not all(isinstance(d, str) and _DATE.match(d) for d in dates)):
        raise WeatherError("the weather service sent an unexpected answer")
    cols: dict[str, list] = {}
    for k in (*_DAILY, "weather_code"):
        col = daily.get(k)
        if not isinstance(col, list) or len(col) != len(dates):
            raise WeatherError("the weather service sent an unexpected answer")
        cols[k] = col
    rows = []
    for i, d in enumerate(dates[:days]):
        c, cdesc = _code(cols["weather_code"][i])
        row = {"date": d, "conditions": cdesc, "weather_code": c}
        for k, b in _DAILY.items():
            row[k] = _val(cols[k][i], b, imperial)
        rows.append(row)
    return {"current": now, "daily": rows}


def _unit_labels(units: str) -> dict:
    if units == "imperial":
        return {"temperature": "°F", "wind_speed": "mph", "precipitation": "inch", "humidity": "%"}
    return {"temperature": "°C", "wind_speed": "km/h", "precipitation": "mm", "humidity": "%"}


async def _lookup(a: dict, days: int) -> dict:
    if a["place"]:
        g = await geocode(a["place"])
        label, lat, lon = g["label"], g["lat"], g["lon"]
    else:
        label, lat, lon = None, a["lat"], a["lon"]
    key = ("wx", lat, lon, a["units"], days)
    hit = _cached(key, WX_TTL_S)
    cached = hit is not None
    if hit is None:
        imperial = a["units"] == "imperial"
        params = {"latitude": f"{lat:.2f}", "longitude": f"{lon:.2f}", "timezone": "auto", "forecast_days": days,
                  "current": ",".join(_CURRENT) + ",weather_code",
                  "daily": ",".join(_DAILY) + ",weather_code"}
        if imperial:
            params.update(temperature_unit="fahrenheit", wind_speed_unit="mph", precipitation_unit="inch")
        try:
            data = await net.get_json(net.FORECAST_HOST, "/v1/forecast", params)
        except net.FetchError as e:
            raise WeatherError(str(e)) from None
        hit = parse_forecast(data, days, imperial)
        hit["as_of"] = hit["current"]["time"]
        _store(key, hit)
    return {"ok": True, "place": label or f"{lat:.2f}, {lon:.2f}", "latitude": lat, "longitude": lon,
            "units": a["units"], "unit_labels": _unit_labels(a["units"]), "source": SOURCE, "cached": cached,
            "as_of": hit["as_of"], "current": hit["current"], "daily": hit["daily"]}


async def _run(args: dict, default_days: int, now_only: bool) -> dict:
    try:
        a = parse_args(args, default_days=default_days)
        res = await _lookup(a, 1 if now_only else a["days"])
    except WeatherError as e:
        return {"ok": False, "error": str(e)}
    if now_only:
        res = {**res, "today": res["daily"][0] if res["daily"] else None}
        del res["daily"]
    log.debug("weather lookup ok (units=%s days=%s cached=%s)", a["units"], a["days"], res["cached"])
    return res


async def weather_now(args: dict) -> dict:
    return await _run(args, 1, True)


async def weather_forecast(args: dict) -> dict:
    return await _run(args, 3, False)


# ------------------------------------------------------------------ presentation (never echo the place/coordinates)
def summarize(tool: str, args: dict) -> str:
    return f"{tool} (read-only; sends the place or rounded coordinates to Open-Meteo)"


def log_summary(tool: str, args: dict) -> str:
    return f"{tool}({','.join(sorted(args or {}))})"


def loggable_args(args: dict) -> dict:
    return {k: f"<{len(str(v))} chars>" for k, v in (args or {}).items()}
