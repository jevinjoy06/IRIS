"""R2-18 T1: Today aggregator. Fake sources, temp DB, fixed clock; one source raising or hanging still returns the rest."""
import asyncio
import threading
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from hub import alarms, api_auth, today
from hub.api_today import router
from hub.capture import parse as P
from hub.capture import store
from hub.proactive.plays import state as ps

NY = ZoneInfo("America/New_York")
NOW = datetime(2026, 11, 23, 10, 0, tzinfo=NY)


@pytest.fixture(autouse=True)
def _env(temp_db):
    saved = dict(ps.calendar_sources())
    for n in saved:
        ps.unregister_calendar_source(n)
    saved_reg = dict(today._registered)
    today._registered.clear()
    yield
    for n in list(ps.calendar_sources()):
        ps.unregister_calendar_source(n)
    for n, f in saved.items():
        ps.register_calendar_source(n, f)
    today._registered.clear()
    today._registered.update(saved_reg)


def run(coro):
    return asyncio.run(coro)


async def ok_items(ctx):
    return [{"title": "x", "n": 1}]


async def boom(ctx):
    raise RuntimeError("secret token abc123 in message")


async def hang(ctx):
    await asyncio.sleep(30)


async def absent(ctx):
    raise today.Unavailable("nope")


def test_all_ok_envelope():
    r = run(today.build(NOW, sources={"a": ok_items, "b": ok_items}))
    assert r["date"] == "2026-11-23" and r["generated"].startswith("2026-11-23T10:00")
    assert r["sources"]["a"] == {"status": "ok", "items": [{"title": "x", "n": 1}]}


def test_raising_source_still_returns_the_rest_and_hides_the_message():
    r = run(today.build(NOW, sources={"good": ok_items, "bad": boom}))
    assert r["sources"]["good"]["status"] == "ok"
    assert r["sources"]["bad"] == {"status": "error", "items": []}
    assert "abc123" not in str(r)


def test_hanging_source_times_out_and_rest_returns_fast():
    r = run(today.build(NOW, sources={"good": ok_items, "slow": hang}, timeout=0.1))
    assert r["sources"]["slow"] == {"status": "timeout", "items": []}
    assert r["sources"]["good"]["status"] == "ok"


def test_default_timeout_is_one_and_a_half_seconds():
    assert today.SOURCE_TIMEOUT_S == 1.5


def test_sources_run_concurrently():
    async def nap(ctx):
        await asyncio.sleep(0.3)
        return []
    loop = asyncio.new_event_loop()
    t0 = loop.time()
    loop.run_until_complete(today.build(NOW, sources={f"s{i}": nap for i in range(5)}))
    assert loop.time() - t0 < 1.0
    loop.close()


def test_unavailable_is_not_an_error():
    r = run(today.build(NOW, sources={"a": absent}))
    assert r["sources"]["a"]["status"] == "unavailable"


def test_bad_return_types_are_errors_not_crashes():
    async def not_list(ctx):
        return "oops"
    r = run(today.build(NOW, sources={"a": not_list}))
    assert r["sources"]["a"]["status"] == "error"


def test_items_capped_and_text_sanitised():
    async def many(ctx):
        return [{"title": "<script>alert(1)</script>\nline" + "x" * 500} for _ in range(100)]
    r = run(today.build(NOW, sources={"a": many}))["sources"]["a"]["items"]
    assert len(r) == today.MAX_ITEMS
    assert "<" not in r[0]["title"] and "\n" not in r[0]["title"] and len(r[0]["title"]) <= today.MAX_TEXT


def test_missing_optional_sources_report_unavailable():
    r = run(today.build(NOW))["sources"]
    for name in today.OPTIONAL_SOURCES:
        assert r[name] == {"status": "unavailable", "items": []}


def test_registered_optional_source_is_used():
    today.register_source("assignments", ok_items)
    assert run(today.build(NOW))["sources"]["assignments"]["status"] == "ok"


def test_builtin_calendar_unavailable_without_sources():
    assert run(today.build(NOW))["sources"]["calendar"]["status"] == "unavailable"


def _ev(title, start, end=None, **kw):
    return {"title": title, "start": start.isoformat(), "end": end.isoformat() if end else None, **kw}


def test_calendar_merges_google_and_microsoft_sorted_and_scoped_to_today():
    d = NOW.replace(hour=0)
    ps.register_calendar_source("google", lambda s, e: [_ev("Lab", d.replace(hour=15), d.replace(hour=16)),
                                                        _ev("Tomorrow", d + timedelta(days=1, hours=9)),
                                                        _ev("Skipped", d.replace(hour=12), declined=True)])
    ps.register_calendar_source("microsoft", lambda s, e: [_ev("Standup", d.replace(hour=9), d.replace(hour=9, minute=15)),
                                                           _ev("Holiday", d, all_day=True)])
    r = run(today.build(NOW))["sources"]["calendar"]
    assert r["status"] == "ok"
    assert [i["title"] for i in r["items"]] == ["Holiday", "Standup", "Lab"]
    assert {i["source"] for i in r["items"]} == {"google", "microsoft"}


def test_one_failing_calendar_keeps_the_other():
    d = NOW.replace(hour=0)

    def bad(s, e):
        raise RuntimeError("token expired")
    ps.register_calendar_source("google", bad)
    ps.register_calendar_source("microsoft", lambda s, e: [_ev("Standup", d.replace(hour=9))])
    r = run(today.build(NOW))["sources"]["calendar"]
    assert r["status"] == "ok" and [i["title"] for i in r["items"]] == ["Standup"]


def test_all_calendars_failing_is_an_error():
    def bad(s, e):
        raise RuntimeError("x")
    ps.register_calendar_source("google", bad)
    assert run(today.build(NOW))["sources"]["calendar"]["status"] == "error"


def test_hung_calendar_thread_times_out_without_blocking_the_rest():
    release = threading.Event()
    ps.register_calendar_source("google", lambda s, e: (release.wait(5), [])[1])
    try:
        r = run(today.build(NOW, timeout=0.2, sources={"calendar": today._calendar, "ok": ok_items}))
        assert r["sources"]["calendar"]["status"] == "timeout" and r["sources"]["ok"]["status"] == "ok"
    finally:
        release.set()


def test_captures_today_only_and_not_undone():
    a = store.add("buy milk tomorrow", P.parse("buy milk tomorrow", now=NOW, tz=NY), now=NOW.timestamp())
    b = store.add("old", P.parse("old"), now=(NOW - timedelta(days=2)).timestamp())
    c = store.add("gone", P.parse("gone"), now=NOW.timestamp())
    store.set_status(c["id"], "undone")
    items = run(today.build(NOW))["sources"]["captures"]["items"]
    assert [i["id"] for i in items] == [a["id"]] and b["id"] not in [i["id"] for i in items]


def test_alarms_today_only():
    # a naive time string would be read in the HOST's zone (UTC on CI): give the alarms explicit offsets
    fire = NOW + timedelta(hours=2)
    alarms.add("Lab", fire.isoformat())
    alarms.add("Next week", (NOW + timedelta(days=7)).isoformat())
    items = run(today.build(NOW))["sources"]["alarms"]["items"]
    assert [i["label"] for i in items] == ["Lab"]


def test_naive_now_gets_a_zone():
    r = run(today.build(datetime(2026, 11, 23, 10, 0), sources={"a": ok_items}))
    assert r["date"] == "2026-11-23"


def _client(admin=True):
    app = FastAPI()
    app.include_router(router)
    scopes = frozenset({"client", "admin"} if admin else {"client"})

    @app.middleware("http")
    async def _principal(request, call_next):
        request.state.principal = api_auth.Principal("u", "owner", scopes, "legacy")
        return await call_next(request)
    return TestClient(app)


def test_api_is_admin_only_and_returns_the_envelope():
    assert _client(admin=False).get("/api/today").status_code == 403
    r = _client().get("/api/today")
    assert r.status_code == 200
    body = r.json()
    assert set(body["sources"]) >= {"calendar", "alarms", "captures", "assignments", "mail", "city", "machine"}
    assert all(set(v) == {"status", "items"} for v in body["sources"].values())


def test_api_survives_a_broken_registered_source():
    today.register_source("mail", boom)
    r = _client().get("/api/today")
    assert r.status_code == 200 and r.json()["sources"]["mail"]["status"] == "error"


def test_server_includes_the_router():
    from hub import server
    assert any(getattr(r, "path", "") == "/api/today" for r in __import__("tests._routes", fromlist=["x"]).iter_routes(server.app))
