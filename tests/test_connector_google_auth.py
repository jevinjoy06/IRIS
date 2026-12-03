"""Google OAuth: PKCE, loopback, paste-back, incremental scopes, expiry, revocation, token storage."""
import json
import threading
import urllib.request
from urllib.parse import parse_qs, urlparse

import pytest

from hub.connectors.google import config as cfg
from hub.connectors.google.errors import ApiFailure, NeedsReconnect, NotConnected, OAuthError, ScopeMissing
from hub.connectors.google.store import SECRET_KEY, FileSecretStore
from tests.fakes.google_env import make_env


@pytest.fixture(autouse=True)
def _no_real_google(monkeypatch):
    monkeypatch.setenv("IRIS_GOOGLE_API_BASE", "http://127.0.0.1:9")   # a dead port: an escaped call fails loudly
    monkeypatch.delenv("IRIS_LOCAL_ONLY", raising=False)


def test_paste_back_flow_with_pkce(tmp_path):
    env = make_env(tmp_path, connect=False)
    sess = env.account.begin_connect(["calendar_read"], listen=False)
    q = {k: v[0] for k, v in parse_qs(urlparse(sess.url).query).items()}
    assert q["code_challenge_method"] == "S256" and q["access_type"] == "offline"
    assert q["redirect_uri"].startswith("http://127.0.0.1:") and "code_verifier" not in q
    assert sess.verifier not in sess.url
    res = env.account.finish_paste(env.fake.authorize(sess.url))
    assert res["account"] == "me@example.test" and res["capabilities"] == ["calendar_read"]
    assert env.account.state_name() == "healthy"


def test_paste_accepts_bare_query_and_rejects_garbage(tmp_path):
    env = make_env(tmp_path, connect=False)
    sess = env.account.begin_connect(["calendar_read"], listen=False)
    url = env.fake.authorize(sess.url)
    env.account.finish_paste(urlparse(url).query)           # just 'code=..&state=..'
    with pytest.raises(OAuthError, match="Nothing was pasted"):
        env.account.finish_paste("   ")
    with pytest.raises(OAuthError, match="does not look like"):
        env.account.finish_paste("hello")


def test_state_mismatch_is_refused_and_no_token_stored(tmp_path):
    env = make_env(tmp_path, connect=False)
    sess = env.account.begin_connect(["calendar_read"], listen=False)
    url = env.fake.authorize(sess.url, tamper_state=True)
    with pytest.raises(OAuthError, match="No sign-in attempt"):
        env.account.finish_paste(url)
    with pytest.raises(OAuthError, match="state mismatch"):   # pinned to the real session, wrong state
        env.account.finish_paste(url, state=sess.state)
    assert not env.account.is_connected()


def test_denied_consent(tmp_path):
    env = make_env(tmp_path, connect=False)
    sess = env.account.begin_connect(["calendar_read"], listen=False)
    with pytest.raises(OAuthError, match="cancelled or denied"):
        env.account.finish_paste(env.fake.authorize(sess.url, approve=False))
    assert not env.account.is_connected()


def test_loopback_listener_receives_redirect(tmp_path):
    env = make_env(tmp_path, connect=False)
    sess = env.account.begin_connect(["calendar_read"], listen=True)
    redirect = env.fake.authorize(sess.url)
    t = threading.Timer(0.05, lambda: urllib.request.urlopen(redirect, timeout=5).read())   # the "browser"
    t.start()
    res = env.account.finish_loopback(sess, timeout=5)
    t.join()
    assert res["capabilities"] == ["calendar_read"] and env.account.is_connected()


def test_session_is_single_use(tmp_path):
    env = make_env(tmp_path, connect=False)
    sess = env.account.begin_connect(["calendar_read"], listen=False)
    url = env.fake.authorize(sess.url)
    env.account.finish_paste(url)
    with pytest.raises(OAuthError):
        env.account.finish_paste(url)


def test_incremental_scopes_keep_existing_and_add_new(tmp_path):
    env = make_env(tmp_path, connect=["calendar_read"])
    assert env.account.capabilities() == ["calendar_read"]
    sess = env.account.begin_connect(["tasks_write"], listen=False)
    requested = set(parse_qs(urlparse(sess.url).query)["scope"][0].split())
    assert set(cfg.scopes_for(["calendar_read", "tasks_write"])) <= requested
    assert not any("gmail" in s or "drive" in s for s in requested)        # nothing unrelated is requested
    env.account.finish_paste(env.fake.authorize(sess.url))
    assert set(env.account.capabilities()) == {"calendar_read", "tasks_read", "tasks_write"}


def test_every_capability_requests_exactly_its_manifest_scopes():
    for cid, cap in cfg.CAPABILITIES.items():
        assert cfg.scopes_for([cid]) == list(cap.scopes)
    allscopes = set(cfg.scopes_for(list(cfg.CAPABILITIES)))
    assert not any(s.endswith("/auth/drive") or s.endswith("/auth/calendar") for s in allscopes)   # full-access never asked
    assert not any("mail.google.com" in s for s in allscopes)


def test_user_unticks_a_scope_on_the_consent_screen(tmp_path):
    env = make_env(tmp_path, connect=False)
    r = env.connect(["calendar_read", "calendar_write"], drop_scopes=(cfg.CAPABILITIES["calendar_write"].scopes[0],))
    assert r["missing_scopes"] and "calendar_write" not in r["capabilities"]
    with pytest.raises(ScopeMissing):
        env.account.request("calendar", "POST", "/calendars/primary/events", json_body={}, capability="calendar_write")


def test_token_stored_in_secret_store_not_plaintext_file(tmp_path):
    env = make_env(tmp_path)
    assert json.loads(env.store.get(SECRET_KEY))["refresh_token"].startswith("1//0")
    assert not (env.dir / "token.json").exists()
    for p in env.dir.rglob("*"):
        if p.is_file():
            assert "1//0" not in p.read_text(encoding="utf-8", errors="ignore")
    env.account.close()


def test_file_secret_store_roundtrip(tmp_path):
    s = FileSecretStore(tmp_path / "s.json")
    assert s.get("k") is None
    s.set("k", "v")
    assert FileSecretStore(tmp_path / "s.json").get("k") == "v"
    s.delete("k")
    assert s.get("k") is None


def test_legacy_token_json_is_migrated_once(tmp_path):
    env = make_env(tmp_path, connect=False)
    env.store.persistent = True                             # stands for a real store; a memory one keeps the file
    legacy = env.dir / "token.json"
    legacy.write_text(json.dumps({"token": "ya29.old", "refresh_token": "1//0legacyrefreshtokenvalue12345",
                                  "scopes": [cfg.CAPABILITIES["calendar_read"].scopes[0]]}), encoding="utf-8")
    assert env.account.migrate_legacy_token() is True
    assert "1//0legacy" not in legacy.read_text(encoding="utf-8")
    assert json.loads(env.store.get(SECRET_KEY))["refresh_token"].startswith("1//0legacy")
    assert env.account.capabilities() == ["calendar_read"]
    assert env.account.migrate_legacy_token() is False      # idempotent (stub is ignored)


def test_testing_mode_expiry_flow(tmp_path):
    env = make_env(tmp_path)
    assert env.account.state_name() == "healthy"
    env.clock.advance(days=6.1)
    assert env.account.state_name() == "expiring_soon"
    assert env.account.status()["expires_in_days"] < 1
    env.account.access_token()                       # still works on day 6
    env.clock.advance(days=1)                        # day 7+: Google answers invalid_grant
    env.account.invalidate_access()
    with pytest.raises(NeedsReconnect, match="sign in again"):
        env.account.access_token()
    assert env.account.state_name() == "needs_reconnect"
    before = len(env.fake.requests)
    with pytest.raises(NeedsReconnect):               # fails fast without hammering Google
        env.account.access_token()
    assert len(env.fake.requests) == before
    env.connect(["calendar_read"])                    # reconnect restores it without a restart
    assert env.account.state_name() == "healthy"
    assert env.account.access_token()


def test_revoked_at_google_means_reconnect(tmp_path):
    env = make_env(tmp_path)
    env.fake.revoke_all()
    env.account.invalidate_access()
    with pytest.raises(NeedsReconnect):
        env.account.request("calendar", "GET", "/calendars/primary/events", capability="calendar_read")
    assert env.account.state_name() == "needs_reconnect"


def test_disconnect_revokes_and_wipes(tmp_path):
    env = make_env(tmp_path)
    r = env.account.disconnect()
    assert r["revoked"] is True and env.fake.revoked
    assert not env.account.is_connected() and env.account.state_name() == "disconnected"
    with pytest.raises(NotConnected):
        env.account.access_token()


def test_not_configured_message_points_at_docs(tmp_path):
    env = make_env(tmp_path, connect=False)
    (env.dir / "client_secret.json").unlink()
    with pytest.raises(NotConnected, match="docs/connectors/google.md"):
        env.account.begin_connect(["calendar_read"], listen=False)


def test_local_only_blocks_google(tmp_path, monkeypatch):
    env = make_env(tmp_path)
    monkeypatch.setenv("IRIS_LOCAL_ONLY", "1")
    assert env.account.state_name() == "blocked"
    n = len(env.fake.requests)
    with pytest.raises(ApiFailure, match="Local-only"):
        env.account.request("calendar", "GET", "/calendars/primary/events", capability="calendar_read")
    assert len(env.fake.requests) == n


def test_scope_implication_calendar_events_covers_read():
    assert cfg.capability_granted({cfg.CAPABILITIES["calendar_write"].scopes[0]}, "calendar_read")
    assert not cfg.capability_granted({cfg.CAPABILITIES["calendar_read"].scopes[0]}, "calendar_write")
    assert not cfg.capability_granted({cfg.CAPABILITIES["gmail_draft"].scopes[0]}, "gmail_read")
