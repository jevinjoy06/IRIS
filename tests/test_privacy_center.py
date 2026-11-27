"""NF-26 P1: inventory, egress ledger, mic log. Temp DB only; no network."""
import asyncio
import time

import pytest

from hub import memory
from hub.privacy import egress, inventory


@pytest.fixture(autouse=True)
def _db(temp_db):
    yield


def test_domain_of_keeps_host_only():
    assert egress.domain_of("https://User:pw@Example.COM:8443/a/b?token=SECRET#x") == "example.com"
    assert egress.domain_of("api.tavily.com") == "api.tavily.com"
    assert egress.domain_of("") == "" and egress.domain_of(None) == "" and egress.domain_of(5) == ""


def test_record_stores_no_path_or_query():
    egress.record("https://example.com/private/path?token=SECRET", 123, "web_fetch")
    rows = egress.ledger()
    assert rows[0]["domain"] == "example.com" and rows[0]["bytes"] == 123 and rows[0]["tool"] == "web_fetch"
    assert "SECRET" not in repr(rows) and "private" not in repr(rows)


def test_record_never_raises_on_junk_or_broken_db(monkeypatch):
    egress.record(None, "x", "t")
    egress.record("https://", object(), "t")
    monkeypatch.setattr(memory, "_connect", lambda: (_ for _ in ()).throw(RuntimeError("db down")))
    egress.record("https://example.com", 1, "t")       # must not raise
    assert egress.ledger() == []                        # reads degrade to empty too


def test_summary_groups_by_domain_and_tool():
    for n in (10, 20):
        egress.record("https://a.example/x", n, "web_fetch")
    egress.record("https://b.example/", 5, "http_request", ok=False)
    s = egress.summary()
    top = s[0]
    assert (top["domain"], top["tool"], top["calls"], top["bytes"]) == ("a.example", "web_fetch", 2, 30)
    assert any(r["domain"] == "b.example" and r["calls"] == 1 for r in s)


def test_ledger_includes_allowed_connector_calls_only():
    from hub.connectors import audit
    audit.record("google", "gcal_list", cap="read", ok=True, result_size=42)
    audit.record("google", "gmail_send", cap="write", decision="DENY", ok=False)
    rows = egress.ledger()
    assert [r for r in rows if r["source"] == "connector"] == [
        {"ts": rows[0]["ts"], "domain": "connector:google", "tool": "gcal_list", "bytes": 42, "ok": True,
         "source": "connector"}]


def test_web_tools_write_ledger_lines(monkeypatch):
    from hub.tools import web_fetch

    async def fake_fetch(url, max_chars=0, **_kw):
        return {"ok": True, "text": "x" * 50, "url": url}
    monkeypatch.setattr(web_fetch, "_fetch", fake_fetch)
    asyncio.run(web_fetch.fetch("https://news.example/story?id=9"))
    r = egress.ledger()[0]
    assert (r["domain"], r["tool"], r["bytes"]) == ("news.example", "web_fetch", 50)


def test_http_request_writes_ledger_line(monkeypatch):
    from hub.tools import http_request

    async def fake_do(*a, **k):
        return {"ok": True, "body": "hello"}
    monkeypatch.setattr(http_request, "_do", fake_do)
    monkeypatch.setattr(http_request, "validate_request",
                        lambda m, u, h, b: ("GET", "https://api.example/v1?k=SECRET", {}, None, None))
    asyncio.run(http_request.request("GET", "https://api.example/v1?k=SECRET"))
    r = egress.ledger()[0]
    assert (r["domain"], r["tool"], r["bytes"]) == ("api.example", "http_request", 5)
    assert "SECRET" not in repr(egress.ledger())


def test_inventory_counts_and_oldest():
    memory.write_fact("likes tea", "relevant")
    sid = memory.start_session()
    memory.save_turn(sid, "user", "hello")
    by = {s["store"]: s for s in inventory.stores()}
    assert by["facts"]["rows"] == 1 and by["facts"]["oldest_ts"] <= time.time()
    assert by["turns"]["rows"] == 1 and "content" not in by["turns"]
    assert by["settings"]["config_only"] is True and by["facts"]["config_only"] is False


def test_mic_log_is_metadata_only_and_off_record_keeps_no_length():
    assert inventory.record_mic_event("laptop", 42, turn_ran=True)
    assert inventory.record_mic_event("laptop", 99, turn_ran=True, off_record=True)
    off, on = inventory.mic_log()
    assert on == {"ts": on["ts"], "device": "laptop", "transcript_len": 42, "turn_ran": True, "off_record": False}
    assert off["transcript_len"] == 0 and off["turn_ran"] is False and off["off_record"] is True


def test_mic_event_never_raises(monkeypatch):
    monkeypatch.setattr(memory, "_connect", lambda: (_ for _ in ()).throw(RuntimeError("down")))
    assert inventory.record_mic_event("x", 1) is False


def test_snapshot_shape_and_local_only_flag(monkeypatch):
    monkeypatch.setenv("IRIS_LOCAL_ONLY", "1")
    snap = inventory.snapshot()
    assert set(snap) == {"stores", "connectors", "egress", "local_only", "mic"} and snap["local_only"] is True
