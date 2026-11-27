# City conditions connector

Public, read-only **conditions** near home: road crashes/closures (TxDOT DriveTexas), NWS weather alerts and
forecast, Texas A&M Code Maroon campus alerts, and the next scheduled bus from a static GTFS schedule.

## Boundaries (enforced in code)

- Conditions only. No cameras or video, no tracking of people or vehicles, no plates or faces, nothing that
  identifies individuals. A source spec that declares such a data category cannot load; there is no scraping access kind.
- Egress is default-deny: exactly `services.arcgis.com`, `api.weather.gov`, `codemaroon.tamu.edu`,
  `transportation.tamu.edu` (GTFS placeholder), https only, no redirects, 5 MB cap, 15 s timeout, 20 requests/min
  and 2000/day per host, one request in flight per host, identifying User-Agent with the owner's contact.
- Every fetch writes a connector audit row (host and source only). Results are cached per source (60 s to 24 h),
  carry `as_of`, `stale` and the attribution, and are untrusted web text.
- Free text with names, plates, phones, emails or ages is dropped whole; parsers copy allowlisted fields only.
- Off until the owner sets `contact` and lists sources in `acknowledged_sources`. Local-only mode blocks it.

## Tools (read-only, auto, results untrusted)

`city_conditions` (optional `where` road name, `types`), `city_weather`, `city_next_bus` (`route`, `stop`;
scheduled times only).

## Proactive hook

`CityConnector.poll()` returns `Event(kind="city", ...)` for new Code Maroon alerts, NWS warnings (severe or
extreme) and DriveTexas closures/floods, once each. The registry turns them into signals (taint `private`, strictest;
`data.untrusted`) for the existing signal pipeline; `hub/proactive/*` is unchanged. Annoyance budgets and
per-kind rules from design 2.9 need the proactivity seam (plan chunk P1) and are not built here.

## Not built (yet)

Places/routes matching, routing, USGS/NWPS gauges, AirNow, FAA, history, cameras (stay off), GTFS-RT.
