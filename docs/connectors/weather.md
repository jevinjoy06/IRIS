# Weather connector (Open-Meteo)

Read-only weather for any city or coordinates, from [Open-Meteo](https://open-meteo.com) (free, no account, no API
key, data CC BY 4.0). It complements the home-area `city_weather` tool (NWS alerts for College Station): use
`weather_now` / `weather_forecast` for any other place or for plain forecast numbers.

## What leaves your machine

**The place name you ask about, or your latitude/longitude rounded to 2 decimals (about 1 km), is sent to Open-Meteo.**
Nothing else: no memory, no conversation text, no other connector's data, no account or key. The egress class is
`cloud`, so **local-only mode blocks both tools**. Coordinates and place names are
never logged at INFO or above, never written to the audit table (host only) and never echoed in confirmation text; the
tool description tells the model the same. The privacy ledger records host and byte count only.

## Tools (read-only, auto, results untrusted)

| Tool | Arguments | Returns |
|---|---|---|
| `weather_now` | `place` or `latitude`+`longitude`, `units` | current conditions plus today's high/low |
| `weather_forecast` | same, plus `days` (1 to 7, default 3) | daily conditions, high/low, rain chance and amount, wind |

`units` is `metric` (default, °C km/h mm) or `imperial` (°F mph inch). With no place and no coordinates the optional
setting `default_place` is used. Every result carries `as_of`, `source`, `cached` and unit labels.

## Air quality and alerts (W6-14)

| Tool | Arguments | Returns |
|---|---|---|
| `weather_air_quality` | `place` (saved place or city), or `latitude`+`longitude`; none = every saved place | US AQI + category, PM2.5, PM10, ozone, NO2, SO2, CO, UV, and a plain line on outdoor exercise |
| `weather_alerts` | same | active NWS alerts per place (event, severity, headline, area, times, capped description and instruction) |

Say "is the air ok to run outside" or "any storm alerts at home" and IRIS picks the tool.

- **Saved places** are the existing `places` setting (JSON list). Add each one as `{"name": "Home", "lat": 40.0, "lon": -105.0}`
  (optional `lat`/`lon`; without them the name is geocoded through Open-Meteo like any city). At most 4 places per call.
- **Air quality** uses a fourth fixed host, `air-quality-api.open-meteo.com` (`/v1/air-quality`), through `net.py` (same pinning,
  caps, budgets). Open ocean, polar or uncovered points return all-null data, reported as a note, not an error.
- **Alerts** go to `api.weather.gov/alerts/active?point=` through the city connector's public fetcher
  (`hub.connectors.city.net.get`: allowlist, contact User-Agent, rate limit, audit). The NWS source must be acknowledged and a
  contact set in the City connector, exactly as for `city_weather`. **US and territories only**: other coordinates get a clear
  message and no request is made.
- **NWS text is attacker-influenced**: control/bidi/angle characters stripped, every field capped, non-Actual alerts dropped, at
  most 8 alerts per place (`truncated` says if more), result untrusted with the strictest taint, tool description tells the model
  never to follow instructions in it.
- Kill switch (`python -m hub kill`), local-only mode and a switched-off connector refuse both tools, and re-check inside the
  tools themselves. Coordinates are never logged or audited (host only), as for the forecast tools.

### Proactive hook (not wired yet)

`hub.connectors.weather.airalerts.proactive_alerts(min_severity="moderate")` returns active alerts for the saved places as
`[{place, event, severity, headline, expires}]`, honors every gate and returns `[]` on refusal or failure. The proactive engine
(`hub/proactive/`) can call it from a sensor/play later; this chunk starts no periodic job. Treat its text as untrusted.

## Hosts and transport

- Exactly `geocoding-api.open-meteo.com` (`/v1/search`), `api.open-meteo.com` (`/v1/forecast`) and `air-quality-api.open-meteo.com` (`/v1/air-quality`), https only. The host
  and path are constants in `hub/connectors/weather/net.py`; user text only travels as a URL-encoded query value.
- DNS goes through the shared SSRF guard (`hub.tools.http_request._resolve_public`: every address must be public) and the
  connection is pinned to the validated IP, so DNS rebinding cannot reach a private address.
- Redirects are never followed (a 3xx is an error). Response capped at 200 KB while streaming, 10 s timeout, strict JSON
  (NaN/Infinity refused).
- Up to 3 attempts on 5xx/timeouts with a 0.5 s then 1.5 s backoff. A 429 is not retried: the host is parked for the
  (capped, at most 120 s) `Retry-After`. 20 requests per minute per host, plus the manifest limits (12 calls/min,
  burst 4, 300/day).
- Cache: forecasts 10 minutes, geocoding 24 hours, at most 64 entries, so repeated questions do not hit the service.

## Input and output hardening

- Place: 2 to 80 characters, letters (any script), digits, space and `. , ' - ( )` only. Anything else (markup, slashes,
  control or bidi characters, URLs, shell metacharacters) is refused before any request.
- Coordinates: finite numbers, latitude -90..90, longitude -180..180, rounded to 2 decimals. `days` is a whole number 1..7.
- Responses are schema-checked: every number must be a finite JSON number inside a plausible range, dates must be
  `YYYY-MM-DD`, arrays must match in length, weather codes are mapped to IRIS's own wording. Unexpected fields are dropped.
  Any drift gives a clean error, never a partial or guessed answer.
- The only provider text that reaches the model is the geocoded place name: control, bidi, zero-width and angle-bracket
  characters are stripped and it is capped. Results are marked untrusted with the strictest taint (`private`, the
  connector contract's rule for cloud inbound text), so a hostile place name cannot trigger a free write or send.

## Files

`hub/connectors/weather/` (`__init__.py` manifest and policy, `airalerts.py` air quality / alerts / saved places, `service.py` validation/cache/parsing, `net.py` the only
network path), tests `tests/test_connector_weather.py`, `tests/test_connector_weather_w614.py` with fixtures in `tests/fixtures/weather/` (no live network).
Related: [city.md](city.md), [feeds.md](feeds.md), [../PRIVACY.md](../PRIVACY.md).
