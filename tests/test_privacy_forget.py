"""NF-26 P2: forget-last-N, export, wipe, and the API (owner only). Temp DB; backups go to a temp dir."""
import io
import json
import time
import zipfile
from datetime import datetime, timedelta, timezone

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from hub import memory
from hub.privacy import egress, export, forget, inventory

NOW = time.time()


def iso(minutes_ago: float) -> str:
    return (datetime.fromtimestamp(NOW, timezone.utc) - timedelta(minutes=minutes_ago)).isoformat()


@pytest.fixture(autouse=True)
def _db(temp_db):
    yield


def _turn(sid, text, minutes_ago):
    with memory._connect() as c:
        return c.execute("INSERT INTO turns (session_id, role, content, created_at) VALUES (?,?,?,?)",
                         (sid, "user", text, iso(minutes_ago))).lastrowid


def _session(sid, minutes_ago, summary=None):
    with memory._connect() as c:
        c.execute("INSERT INTO sessions (session_id, created_at, last_active_at, summary) VALUES (?,?,?,?)",
                  (sid, iso(minutes_ago), iso(minutes_ago), summary))


def _fact(text, minutes_ago, turn_id=None):
    with memory._connect() as c:
        c.execute("INSERT INTO facts (tier, content, created_at, source_turn_id) VALUES ('relevant',?,?,?)",
                  (text, iso(minutes_ago), turn_id))


def _count(table):
    with memory._connect() as c:
        return c.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]


def test_forget_removes_window_turns_and_facts_keeps_older():
    _session("old", 600)
    _turn("old", "yesterday", 600)
    _session("new", 5)
    t = _turn("new", "just now", 5)
    _fact("fresh fact", 4)
    _fact("old fact", 500)
    _fact("extracted from the window turn but stamped old", 500, turn_id=t)
    r = forget.forget_last(10, now=NOW)
    assert (r["turns"], r["facts"], r["conversations"]) == (1, 2, 1)
    with memory._connect() as c:
        assert [x[0] for x in c.execute("SELECT content FROM turns")] == ["yesterday"]
        assert [x[0] for x in c.execute("SELECT content FROM facts")] == ["old fact"]
        assert [x[0] for x in c.execute("SELECT session_id FROM sessions")] == ["old"]


def test_forget_blanks_summary_of_a_trimmed_conversation():
    _session("s", 600, summary="we discussed her surprise party")
    _turn("s", "old line", 600)
    _turn("s", "party details", 3)
    forget.forget_last(10, now=NOW)
    with memory._connect() as c:
        assert c.execute("SELECT summary FROM sessions WHERE session_id='s'").fetchone()[0] is None


def test_forget_leaves_ledger_and_mic_log_alone():
    egress.record("https://example.com", 1, "web_fetch")
    inventory.record_mic_event("laptop", 5)
    forget.forget_last(60)
    assert _count("egress_events") == 1 and _count("mic_events") == 1


@pytest.mark.parametrize("bad", [0, -1, 10 ** 9, "10", None, True, float("nan")])
def test_forget_rejects_bad_windows(bad):
    with pytest.raises(forget.PrivacyError):
        forget.forget_last(bad)


def test_export_has_owner_tables_and_no_credentials():
    memory.write_fact("likes tea")
    with memory._connect() as c:
        c.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('api_secret', 'TOPSECRET')")
        c.execute("CREATE TABLE IF NOT EXISTS oauth_grants (id TEXT, token TEXT)")
        c.execute("INSERT INTO oauth_grants VALUES ('g', 'TOKENVALUE')")
    z = zipfile.ZipFile(io.BytesIO(export.build_zip()))
    names = set(z.namelist())
    assert {"facts.json", "turns.json", "manifest.json"} <= names
    assert "settings.json" not in names and "oauth_grants.json" not in names
    blob = b"".join(z.read(n) for n in names)
    assert b"TOPSECRET" not in blob and b"TOKENVALUE" not in blob
    assert json.loads(z.read("facts.json"))[0]["content"] == "likes tea"


def test_export_to_file(tmp_path):
    memory.write_fact("a fact")
    dest = tmp_path / "out" / "x.zip"
    export.build_zip(dest)
    assert zipfile.is_zipfile(dest)


def test_wipe_needs_exact_phrase_and_deletes_nothing_otherwise(tmp_path):
    memory.write_fact("keep me")
    for bad in (None, "", "wipe iris", "WIPE", "WIPE IRIS "):
        with pytest.raises(forget.PrivacyError):
            forget.wipe(bad, backup_dir=tmp_path)
    assert _count("facts") == 1


def test_wipe_backs_up_first_then_clears_owner_data_keeps_settings(tmp_path):
    memory.write_fact("secret thought")
    egress.record("https://example.com", 1, "web_fetch")
    with memory._connect() as c:
        c.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('dark_mode', 'on')")
    r = forget.wipe("WIPE IRIS", backup_dir=tmp_path)
    assert r["ok"] and r["backup"] and (tmp_path / r["backup"].split("\\")[-1].split("/")[-1]).is_file()
    assert _count("facts") == 0 and _count("egress_events") == 0 and _count("settings") == 1
    # the backup still holds what was wiped
    import sqlite3
    b = sqlite3.connect(r["backup"])
    try:
        assert b.execute("SELECT content FROM facts").fetchone()[0] == "secret thought"
    finally:
        b.close()


def test_wipe_aborts_when_backup_fails(monkeypatch, tmp_path):
    from hub import backup
    memory.write_fact("keep me")
    monkeypatch.setattr(backup, "make_backup", lambda **k: (_ for _ in ()).throw(OSError("disk full")))
    with pytest.raises(forget.PrivacyError, match="nothing was deleted"):
        forget.wipe("WIPE IRIS", backup_dir=tmp_path)
    assert _count("facts") == 1


def test_wipe_without_backup_when_declined():
    memory.write_fact("x")
    r = forget.wipe("WIPE IRIS", backup=False)
    assert r["backup"] is None and _count("facts") == 0


# ----------------------------------------------------------------------------- API
def _app(admin_ok=True):
    from hub import api_auth
    from hub.api_privacy import router
    app = FastAPI()
    app.include_router(router)
    scopes = frozenset({"client", "admin"} if admin_ok else {"client"})

    @app.middleware("http")
    async def _principal(request, call_next):       # stands in for hub.auth.require_api_auth
        request.state.principal = api_auth.Principal("u", "owner", scopes, "legacy")
        return await call_next(request)
    return app


def test_api_routes_need_admin_except_mic_event():
    c = TestClient(_app(admin_ok=False))
    for method, path in (("get", "/api/privacy/inventory"), ("get", "/api/privacy/egress"),
                         ("get", "/api/privacy/mic"), ("post", "/api/privacy/forget"),
                         ("post", "/api/privacy/export"), ("post", "/api/privacy/wipe")):
        r = getattr(c, method)(path)
        assert r.status_code == 403, (path, r.status_code)


def test_api_forget_wipe_export_flow(monkeypatch, tmp_path):
    from hub import paths
    monkeypatch.setattr(paths, "backup_dir", lambda env=None: tmp_path)
    c = TestClient(_app())
    memory.write_fact("a fact")
    assert c.get("/api/privacy/inventory").json()["stores"]
    assert c.post("/api/privacy/forget", json={"minutes": 0}).status_code == 422
    assert c.post("/api/privacy/forget", json={"minutes": 30}).json()["facts"] == 1
    memory.write_fact("another")
    z = c.post("/api/privacy/export")
    assert z.headers["content-type"] == "application/zip" and zipfile.ZipFile(io.BytesIO(z.content)).namelist()
    assert c.post("/api/privacy/wipe", json={"confirm": "nope"}).status_code == 400
    assert _count("facts") == 1
    assert c.post("/api/privacy/wipe", json={"confirm": "WIPE IRIS"}).json()["ok"] is True
    assert _count("facts") == 0 and list(tmp_path.glob("iris-*.db"))


def test_api_mic_event_validates_and_stores_metadata_only():
    c = TestClient(_app())
    assert c.post("/api/privacy/mic_event", json={"device": "laptop", "transcript_len": 12, "turn_ran": True}).json()["ok"]
    assert c.post("/api/privacy/mic_event", json={"device": "x", "transcript": "secret words"}).status_code == 422
    ev = c.get("/api/privacy/mic").json()["events"]
    assert len(ev) == 1 and ev[0]["transcript_len"] == 12 and "secret" not in json.dumps(ev)
