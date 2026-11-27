"""City conditions connector: source guardrails, egress allowlist, parsers on recorded fixtures, PII scrubbing,
caching/staleness, GTFS schedule maths, proactive events, policy registration. NO live network (httpx.MockTransport),
no model, no real DB (audit goes to a collector)."""
import asyncio
import io
import json
import re
import zipfile
from datetime import date, datetime, timezone
from pathlib import Path

import httpx
import pytest

from hub.agent import risk
from hub.connectors import city, egress
from hub.connectors.base import Event
from hub.connectors.city import guard, net, parsers, service, sources
from hub.connectors.registry import Registry, registry as global_registry

FIX = Path(__file__).parent / "fixtures" / "city"
NOW = datetime(2026, 11, 20, 18, 0, tzinfo=timezone.utc)          # 12:00 in College Station
ALL_SOURCES = ["drivetexas", "nws", "codemaroon", "gtfs"]


def run(coro):
    return asyncio.run(coro)


def fx(name: str) -> str:
    return (FIX / name).read_text(encoding="utf-8")


class FakeCity:
    """Routes by host+path over a MockTransport; records every request; refuses everything unexpected."""

    def __init__(self):
        self.requests: list[httpx.Request] = []
        self.routes = {
            ("services.arcgis.com", "/KTcxiTD9dsQw4r7Z/ArcGIS/rest/services/DriveTexas_Lines/FeatureServer/0/query"):
                (200, fx("drivetexas_lines.json")),
            ("services.arcgis.com", "/KTcxiTD9dsQw4r7Z/ArcGIS/rest/services/DriveTexas_Points/FeatureServer/0/query"):
                (200, json.dumps({"features": []})),
            ("api.weather.gov", "/alerts/active"): (200, fx("nws_alerts.json")),
            ("api.weather.gov", "/points/30.63,-96.33"): (200, fx("nws_points.json")),
            ("api.weather.gov", "/gridpoints/HGX/30,60/forecast"): (200, fx("nws_forecast.json")),
            ("codemaroon.tamu.edu", "/feed.xml"): (200, fx("codemaroon.xml")),
        }

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        r = self.routes.get((request.url.host, request.url.path))
        if r is None:
            return httpx.Response(404, text="nope")
        if callable(r):
            return r(request)
        return httpx.Response(r[0], content=r[1].encode() if isinstance(r[1], str) else r[1])


@pytest.fixture
def audits():
    return []


@pytest.fixture
def cfg(monkeypatch):
    values = {"contact": "owner@example.com", "acknowledged_sources": list(ALL_SOURCES)}
    monkeypatch.setattr(service, "config", lambda name, default=None: values.get(name, default))
    return values


@pytest.fixture
def city_net(monkeypatch, cfg, audits):
    service.reset()
    fake = FakeCity()
    monkeypatch.setattr(net, "_transport", httpx.MockTransport(fake.handle))
    monkeypatch.setattr(net, "AUDIT", lambda *a, **k: audits.append(a))
    monkeypatch.setattr(service, "_now", lambda: NOW)
    yield fake
    service.reset()


# ------------------------------------------------------------------ sources / manifest guardrails (G1, G7)
@pytest.mark.parametrize("cat", ["alpr", "face", "person", "vehicle_trace", "address_history", "phone",
                                 "social_profile", "camera_snapshot", "camera_stream", "transit_rt", "unknown_thing"])
def test_forbidden_or_unknown_data_category_cannot_load(cat):
    with pytest.raises(sources.SourceError):
        sources.SourceSpec("x", "X", "api.weather.gov", "api", (cat,), "https://e.example/", "attr", 60)


def test_no_scraping_access_kind_and_host_must_be_allowlisted():
    with pytest.raises(sources.SourceError):
        sources.SourceSpec("x", "X", "api.weather.gov", "html_scrape", ("weather",), "https://e.example/", "a", 60)
    with pytest.raises(sources.SourceError):
        sources.SourceSpec("x", "X", "evil.example", "api", ("weather",), "https://e.example/", "a", 60)


def test_allowlist_is_exactly_the_four_public_hosts():
    assert sources.ALLOWED_HOSTS == {"services.arcgis.com", "api.weather.gov", "codemaroon.tamu.edu",
                                     "transportation.tamu.edu"}
    assert {s.host for s in sources.SOURCES.values()} <= sources.ALLOWED_HOSTS


def test_tos_review_age_and_default_unverified():
    s = sources.SOURCES["nws"]
    assert s.tos_status() == "unverified"
    import dataclasses
    assert dataclasses.replace(s, tos_reviewed=date(2026, 6, 1)).tos_status(date(2026, 11, 20)) == "ok"
    assert dataclasses.replace(s, tos_reviewed=date(2025, 1, 1)).tos_status(date(2026, 11, 20)) == "expired"


def test_manifest_is_read_only_cloud_untrusted_and_policy_registered():
    m = city.MANIFEST
    assert m.is_cloud and m.taint == "private" and m.auth == "none"
    assert {t.name for t in m.tools} == set(city.TOOL_NAMES) <= set(egress.CONNECTOR_CLOUD_TOOLS)   # weather tools are listed there too (SA-W3 L4)
    assert all(t.cap == "read" and t.risk == "auto" for t in m.tools)
    assert not any("camera" in t.name or "track" in t.name for t in m.tools)
    for n in city.TOOL_NAMES:
        assert egress.egress_class(n) == "cloud"


def test_local_only_mode_blocks_city_tools(monkeypatch):
    monkeypatch.setenv("IRIS_LOCAL_ONLY", "1")
    for n in city.TOOL_NAMES:
        assert "local-only" in egress.blocked_tool_message(n)


def test_registry_policy_is_connector_auto():
    reg = global_registry
    reg.discover()
    assert "city" in [c.manifest.id for c in reg.all()]
    for n in city.TOOL_NAMES:
        assert reg.manifest_for_tool(n).id == "city"
        assert risk.policy_class(n) == "connector_auto"


def test_no_vision_or_camera_code_in_the_package():
    banned = re.compile(r"\b(cv2|face_recognition|dlib|insightface|easyocr|pytesseract|ultralytics|torch|PIL)\b")
    for f in Path(city.__file__).parent.glob("*.py"):
        assert not banned.search(f.read_text(encoding="utf-8")), f.name


# ------------------------------------------------------------------ guard
@pytest.mark.parametrize("text", [
    "Driver Maria Lopez was taken", "plate ABC-1234", "call 979-555-0100", "mail bob@example.com",
    "a 34-year-old woman", "victim John Smith", "DOB 1/1/1990", "license plate unknown"])
def test_pii_corpus_is_dropped_whole(text):
    assert guard.scrub_text(text) == ""


@pytest.mark.parametrize("text", ["Crash on FM 2818 at George Bush Dr", "US 290 closed near SH 6", "I 45 lane closure"])
def test_route_numbers_are_not_mistaken_for_plates(text):
    assert guard.scrub_text(text) == text


def test_clean_text_strips_control_bidi_and_markup_and_caps():
    s = guard.clean_text("<b>hi</b>‮​\x00there " + "x" * 500, 40)
    assert "<" not in s and "‮" not in s and "\x00" not in s and len(s) <= 40


@pytest.mark.parametrize("arg", ["ABC-1234", "979-555-0100", "bob@example.com", "1234567890", "x" * 80, "a;b", 7, ["SH 6"]])
def test_where_argument_refuses_plates_phones_emails_and_junk(arg):
    road, err = guard.check_road_arg(arg)
    assert road is None and err


def test_where_argument_accepts_road_names():
    assert guard.check_road_arg("FM 2818") == ("FM 2818", None)
    assert guard.check_road_arg("Texas Ave") == ("Texas Ave", None)


# ------------------------------------------------------------------ parsers on recorded fixtures
def test_drivetexas_parse_filters_scrubs_and_has_no_person_fields():
    items = parsers.parse_drivetexas(fx("drivetexas_lines.json"))
    by = {i["id"]: i for i in items}
    assert set(by) == {"drivetexas:101", "drivetexas:102", "drivetexas:103", "drivetexas:104"}   # out-of-state/bad type/no geometry dropped
    crash = by["drivetexas:101"]
    assert (crash["type"], crash["road"], crash["direction"], crash["severity"]) == ("crash", "SH 6", "SB", "moderate")
    assert by["drivetexas:102"]["type"] == "closure" and by["drivetexas:102"]["direction"] == "both"
    blob = json.dumps(items)
    for secret in ("Maria", "Lopez", "ABC-1234", "John Smith", "34-year-old"):
        assert secret not in blob
    assert by["drivetexas:103"]["headline"] == "Crash on Texas Ave"             # PII text dropped, structure kept
    assert "<" not in by["drivetexas:104"]["headline"] and "‮" not in by["drivetexas:104"]["headline"]
    allowed = {"id", "type", "severity", "road", "direction", "where_text", "headline", "since", "status", "source_id"}
    assert all(set(i) == allowed for i in items)


def test_drivetexas_garbage_never_raises():
    for bad in ("", "not json", "[]", '{"features":"x"}', '{"features":[1,null,{"properties":5}]}'):
        assert parsers.parse_drivetexas(bad) == []


def test_nws_alerts_map_severity_and_skip_test_products():
    items = parsers.parse_nws_alerts(fx("nws_alerts.json"))
    assert [i["event"] for i in items] == ["Tornado Warning", "Flood Advisory"]
    assert items[0]["severity"] == "extreme" and items[1]["severity"] == "minor" and items[1]["type"] == "flood"


def test_nws_forecast_and_points():
    assert parsers.parse_nws_points(fx("nws_points.json")).startswith("https://api.weather.gov/")
    f = parsers.parse_nws_forecast(fx("nws_forecast.json"))
    assert f[0]["temp"] == 58 and f[0]["rain_chance"] == 40 and f[1]["rain_chance"] is None


def test_codemaroon_recent_deduped_and_old_dropped_and_entities_refused():
    items = parsers.parse_codemaroon(fx("codemaroon.xml"), NOW)
    assert len(items) == 1 and items[0]["type"] == "campus_alert" and items[0]["severity"] == "extreme"
    assert items[0]["url"] == "https://codemaroon.tamu.edu/a1"
    evil = '<?xml version="1.0"?><!DOCTYPE rss [<!ENTITY x "boom">]><rss version="2.0"><channel><item><title>&x;</title></item></channel></rss>'
    assert parsers.parse_codemaroon(evil, NOW) == []


# ------------------------------------------------------------------ network guard (G7, G8, G9)
@pytest.mark.parametrize("url", ["http://api.weather.gov/x", "https://evil.example/x", "https://api.weather.gov.evil.example/",
                                 "https://user:pw@api.weather.gov/", "https://api.weather.gov:8443/x", "ftp://api.weather.gov/",
                                 "https://169.254.169.254/", "https://localhost/", None, 5])
def test_fetch_refuses_anything_off_the_allowlist_before_sending(url, city_net):
    with pytest.raises(net.FetchError):
        run(net.get(url, source="nws", contact="a@b.c"))
    assert city_net.requests == []


def test_fetch_requires_contact_and_sends_identifying_user_agent(city_net):
    with pytest.raises(net.FetchError, match="contact"):
        run(net.get("https://api.weather.gov/alerts/active", source="nws", contact=""))
    assert city_net.requests == []
    run(net.get("https://api.weather.gov/alerts/active", source="nws", contact="owner@example.com"))
    ua = city_net.requests[0].headers["user-agent"]
    assert ua.startswith("IRIS-citydata/") and "owner@example.com" in ua


def test_redirect_is_refused_not_followed(city_net):
    city_net.routes[("api.weather.gov", "/r")] = lambda req: httpx.Response(302, headers={"location": "https://evil.example/"})
    with pytest.raises(net.FetchError, match="redirect"):
        run(net.get("https://api.weather.gov/r", source="nws", contact="a@b.c"))
    assert len(city_net.requests) == 1


def test_oversize_response_is_aborted(city_net, monkeypatch):
    monkeypatch.setattr(net, "MAX_BYTES", 100)
    city_net.routes[("api.weather.gov", "/big")] = (200, "x" * 1000)
    with pytest.raises(net.FetchError, match="too large"):
        run(net.get("https://api.weather.gov/big", source="nws", contact="a@b.c"))


def test_429_backs_off_and_blocks_further_requests_to_that_host(city_net):
    city_net.routes[("api.weather.gov", "/busy")] = lambda req: httpx.Response(429, headers={"retry-after": "120"})
    with pytest.raises(net.FetchError, match="busy"):
        run(net.get("https://api.weather.gov/busy", source="nws", contact="a@b.c"))
    n = len(city_net.requests)
    with pytest.raises(net.FetchError, match="slow down"):
        run(net.get("https://api.weather.gov/alerts/active", source="nws", contact="a@b.c"))
    assert len(city_net.requests) == n


def test_per_host_rate_limit_and_audit_row_per_fetch(city_net, audits, monkeypatch):
    monkeypatch.setattr(net, "PER_HOST_PER_MIN", 2)
    for _ in range(2):
        run(net.get("https://api.weather.gov/alerts/active", source="nws", contact="a@b.c"))
    with pytest.raises(net.FetchError, match="budget"):
        run(net.get("https://api.weather.gov/alerts/active", source="nws", contact="a@b.c"))
    assert len(city_net.requests) == 2
    assert [a[2] for a in audits] == [True, True, False]                  # (source, host, ok, ...)
    assert all(a[1] == "api.weather.gov" for a in audits)


# ------------------------------------------------------------------ tools
def test_nothing_runs_until_sources_are_acknowledged(city_net, cfg):
    cfg["acknowledged_sources"] = []
    r = run(city.run("city_conditions", {}))
    assert r["ok"] is False and "acknowledged_sources" in r["error"]
    assert city_net.requests == []


def test_conditions_combines_sources_with_attribution_as_of_and_no_stale(city_net):
    r = run(city.run("city_conditions", {}))
    assert r["ok"] and r["stale"] is False and r["as_of"].startswith("2026-11-20 12:00 PM")
    kinds = [i["type"] for i in r["items"]]
    assert kinds[0] in ("weather_alert", "campus_alert") and "crash" in kinds and "closure" in kinds
    assert r["items"][0]["severity"] == "extreme"
    assert {"TxDOT / DriveTexas", "National Weather Service (weather.gov)", "Texas A&M University Code Maroon"} <= set(r["sources"])
    assert all(i["source"] for i in r["items"])
    assert "as_of" in r["reminder"]


def test_conditions_road_filter_and_type_filter(city_net):
    r = run(city.run("city_conditions", {"where": "SH 6", "types": ["traffic"]}))
    assert [i["road"] for i in r["items"]] == ["SH 6"]
    assert run(city.run("city_conditions", {"where": "Nowhere Rd", "types": ["traffic"]}))["summary"] == "Nothing reported."


@pytest.mark.parametrize("args", [{"where": "ABC-1234"}, {"where": "979-555-0100"}, {"where": "jane@x.com"},
                                  {"types": ["cameras"]}, {"types": "traffic"}, {"where": {"a": 1}}, "junk", None, 5])
def test_tool_arg_fuzz_gives_clean_refusals(city_net, args):
    r = run(city.run("city_conditions", args))
    if isinstance(args, dict) and args:
        assert r["ok"] is False and r["error"]
    assert isinstance(r, dict)
    assert not any("camera" in str(rq.url) for rq in city_net.requests)


def test_unknown_tool_is_a_clean_error():
    assert run(city.run("city_camera_snapshot", {}))["ok"] is False


def test_weather_returns_alerts_and_forecast(city_net):
    r = run(city.run("city_weather", {}))
    assert r["ok"] and r["forecast"][0]["summary"] == "Chance Showers" and r["items"][0]["event"] == "Tornado Warning"
    assert r["items"][0]["severity"] == "extreme"


def test_cache_prevents_refetch_then_failure_serves_stale_marked_stale(city_net, monkeypatch):
    run(city.run("city_conditions", {"types": ["campus"]}))
    run(city.run("city_conditions", {"types": ["campus"]}))
    assert len([r for r in city_net.requests if r.url.host == "codemaroon.tamu.edu"]) == 1
    later = datetime(2026, 11, 20, 18, 30, tzinfo=timezone.utc)
    monkeypatch.setattr(service, "_now", lambda: later)
    city_net.routes[("codemaroon.tamu.edu", "/feed.xml")] = (500, "down")
    r = run(city.run("city_conditions", {"types": ["campus"]}))
    assert r["ok"] and r["stale"] is True and r["as_of"].startswith("2026-11-20 12:00 PM")


def test_one_source_failing_still_answers_with_the_rest_and_a_note(city_net):
    city_net.routes[("codemaroon.tamu.edu", "/feed.xml")] = (500, "down")
    r = run(city.run("city_conditions", {}))
    assert r["ok"] and any("Code Maroon" in n for n in r["notes"])
    assert "campus_alert" not in [i["type"] for i in r["items"]]


def test_missing_contact_means_no_request_at_all(city_net, cfg):
    cfg["contact"] = ""
    r = run(city.run("city_conditions", {}))
    assert r["ok"] is False and city_net.requests == []


def test_expired_tos_review_disables_a_source(city_net, monkeypatch):
    import dataclasses
    monkeypatch.setitem(sources.SOURCES, "nws", dataclasses.replace(sources.SOURCES["nws"], tos_reviewed=date(2020, 1, 1)))
    assert service.enabled("nws") is False and service.enabled("codemaroon") is True


# ------------------------------------------------------------------ GTFS (schedule only)
def make_gtfs() -> bytes:
    files = {
        "stops.txt": "stop_id,stop_name\nS1,MSC\nS2,Library\n",
        "routes.txt": "route_id,route_short_name\nR1,01\nR2,26\n",
        "trips.txt": "route_id,service_id,trip_id\nR1,WK,T1\nR1,WK,T2\nR2,WK,T3\nR1,NIGHT,T4\n",
        "stop_times.txt": ("trip_id,arrival_time,departure_time,stop_id\nT1,08:12:00,08:12:00,S1\nT2,13:00:00,13:00:00,S1\n"
                           "T3,12:10:00,12:10:00,S1\nT4,24:30:00,24:30:00,S1\nT1,08:20:00,08:20:00,S2\n"),
        "calendar.txt": ("service_id,monday,tuesday,wednesday,thursday,friday,saturday,sunday,start_date,end_date\n"
                         "WK,1,1,1,1,1,0,0,20260801,20261231\nNIGHT,0,0,0,1,0,0,0,20260801,20261231\n"),
        "calendar_dates.txt": "service_id,date,exception_type\nWK,20261126,2\n",
    }
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for k, v in files.items():
            z.writestr(k, v)
    return buf.getvalue()


def test_gtfs_next_departures_filter_route_and_stop():
    g = parsers.parse_gtfs(make_gtfs())
    now = datetime(2026, 11, 20, 12, 0)                    # Friday noon
    d = parsers.next_departures(g, "01", "MSC", now, 3)
    assert [x["departs"] for x in d] == ["13:00"] and d[0]["in_minutes"] == 60 and d[0]["schedule_only"]
    assert parsers.next_departures(g, "26", None, now, 3)[0]["departs"] == "12:10"


def test_gtfs_service_after_midnight_belongs_to_previous_day_and_exceptions_apply():
    g = parsers.parse_gtfs(make_gtfs())
    # T4 departs 24:30 on Thursday's service day, i.e. 00:30 Friday.
    assert parsers.next_departures(g, "01", "MSC", datetime(2026, 11, 20, 0, 10), 1)[0]["departs"] == "00:30"
    # Thanksgiving (2026-11-26) has the weekday service removed; the Thursday night trip still runs.
    d = parsers.next_departures(g, "01", "MSC", datetime(2026, 11, 26, 7, 0), 3)
    assert all(x["departs"] != "08:12" for x in d)


@pytest.mark.parametrize("data", [b"", b"not a zip", b"PK\x03\x04junk"])
def test_gtfs_garbage_is_rejected(data):
    with pytest.raises(ValueError):
        parsers.parse_gtfs(data)


def test_next_bus_tool_from_local_file_with_schedule_only_wording(city_net, cfg, tmp_path):
    p = tmp_path / "g.zip"
    p.write_bytes(make_gtfs())
    cfg["gtfs_path"] = str(p)
    r = run(city.run("city_next_bus", {"route": "01", "stop": "MSC"}))
    assert r["ok"] and r["schedule_only"] and "scheduled times only" in r["reminder"]
    assert run(city.run("city_next_bus", {}))["ok"] is False
    assert run(city.run("city_next_bus", {"route": "ABC-1234"}))["ok"] is False


def test_next_bus_without_configured_schedule_is_a_clear_error(city_net):
    r = run(city.run("city_next_bus", {"route": "01"}))
    assert r["ok"] is False and city_net.requests == []


# ------------------------------------------------------------------ proactive hook (Connector.poll -> registry signal)
def test_poll_emits_only_new_severe_events_once(city_net):
    c = city.CITY_CONNECTOR if hasattr(city, "CITY_CONNECTOR") else city.CONNECTORS[0]
    evs = run(c.poll())
    assert all(isinstance(e, Event) and e.kind == "city" and e.taint == "private" and e.data["untrusted"] for e in evs)
    titles = " ".join(e.title for e in evs)
    assert "Tornado Warning" in titles and "Code Maroon" in titles and "Road closed" in titles
    assert "Flood Advisory" not in titles                       # advisories never push
    assert {e.severity for e in evs} <= {"high", "medium"}
    assert next(e for e in evs if "Code Maroon" in e.title).severity == "high"
    assert run(c.poll()) == []                                  # deduped on the next poll


def test_poll_event_becomes_a_clean_signal_via_the_registry(city_net):
    c = city.CONNECTORS[0]
    c._state = {}
    ev = run(c.poll())[0]
    sig = Registry.to_signal("city", ev, c.manifest)
    assert sig["kind"] == "city" and sig["taint"] == "private" and sig["key"].startswith("city:")
    assert sig["severity"] in ("info", "low", "medium", "high")


def test_poll_with_nothing_enabled_is_silent_and_makes_no_requests(city_net, cfg):
    cfg["acknowledged_sources"] = []
    assert run(city.CONNECTORS[0].poll()) == []
    assert city_net.requests == []


def test_loggable_args_never_contain_values():
    assert city.CONNECTORS[0].loggable_args("city_conditions", {"where": "Texas Ave"}) == {"where": "<9 chars>"}
