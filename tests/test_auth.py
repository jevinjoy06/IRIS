"""Tests for hub/auth.py: token auth, dev mode, origins, rate limiting."""
import asyncio
import time

import pytest

from tests.wsutil import assert_open
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from hub import auth

pytestmark = pytest.mark.no_auto_auth

TOKEN = "s3cret-token-value-0123456789abcdef0123456789"
REMOTE = ("100.64.0.7", 50000)
LOCAL = ("127.0.0.1", 50000)
LOCAL_HOST = {"host": "localhost:7865"}  # what a real loopback client sends; TestClient defaults to "testserver"


@pytest.fixture
def app(temp_db):
    from hub.server import app as hub_app
    return hub_app


@pytest.fixture
def with_token(monkeypatch):
    monkeypatch.setenv("IRIS_TOKEN", TOKEN)


def _closed_code(client, url, **kw):
    """Connect and return the close code the hub sent (or None if it stayed open)."""
    try:
        with client.websocket_connect(url, **kw) as ws:
            ws.receive_json()  # blocks until the hub closes
    except WebSocketDisconnect as e:
        return e.code
    return None


class TestWebSocketToken:
    def test_token_via_query_param(self, app, with_token):
        c = TestClient(app, client=REMOTE)
        with c.websocket_connect(f"/ws?token={TOKEN}") as ws:
            assert_open(ws)

    def test_token_via_first_frame(self, app, with_token):
        c = TestClient(app, client=REMOTE)
        with c.websocket_connect("/ws") as ws:
            ws.send_json({"type": "auth", "token": TOKEN})
            assert_open(ws)

    def test_token_via_bearer_header(self, app, with_token):
        c = TestClient(app, client=REMOTE)
        with c.websocket_connect("/ws", headers={"Authorization": f"Bearer {TOKEN}"}) as ws:
            assert_open(ws)

    def test_agent_socket_first_frame(self, app, with_token):
        c = TestClient(app, client=REMOTE)
        with c.websocket_connect("/ws/agent") as ws:
            ws.send_json({"type": "auth", "token": TOKEN})
            assert_open(ws, agent=True)

    def test_wrong_token_query_closes_4401(self, app, with_token):
        c = TestClient(app, client=REMOTE)
        assert _closed_code(c, "/ws?token=nope") == 4401

    def test_wrong_token_first_frame_closes_4401(self, app, with_token):
        c = TestClient(app, client=REMOTE)
        with pytest.raises(WebSocketDisconnect) as ei:
            with c.websocket_connect("/ws") as ws:
                ws.send_json({"type": "auth", "token": "nope"})
                ws.receive_json()
        assert ei.value.code == 4401

    def test_non_auth_first_frame_closes_4401(self, app, with_token):
        c = TestClient(app, client=REMOTE)
        with pytest.raises(WebSocketDisconnect) as ei:
            with c.websocket_connect("/ws") as ws:
                ws.send_json({"type": "message", "text": "hi"})
                ws.receive_json()
        assert ei.value.code == 4401

    def test_non_string_token_closes_4401(self, app, with_token):
        c = TestClient(app, client=REMOTE)
        with pytest.raises(WebSocketDisconnect) as ei:
            with c.websocket_connect("/ws") as ws:
                ws.send_json({"type": "auth", "token": 12345})
                ws.receive_json()
        assert ei.value.code == 4401

    def test_missing_token_times_out_4401(self, app, with_token, monkeypatch):
        monkeypatch.setattr(auth, "AUTH_TIMEOUT_SECONDS", 0.2)
        c = TestClient(app, client=REMOTE)
        assert _closed_code(c, "/ws") == 4401

    def test_loopback_still_needs_token_when_set(self, app, with_token, monkeypatch):
        monkeypatch.setattr(auth, "AUTH_TIMEOUT_SECONDS", 0.2)
        c = TestClient(app, client=LOCAL)
        assert _closed_code(c, "/ws") == 4401

    def test_agent_wrong_token(self, app, with_token):
        c = TestClient(app, client=REMOTE)
        assert _closed_code(c, "/ws/agent?token=bad") == 4401


class TestDevMode:
    def test_loopback_allowed_without_token(self, app, caplog):
        c = TestClient(app, client=LOCAL)
        with caplog.at_level("WARNING", logger="iris.auth"):
            with c.websocket_connect("/ws", headers=LOCAL_HOST) as ws:  # dev mode also checks Host (DNS rebinding)
                assert_open(ws)
            with c.websocket_connect("/ws", headers=LOCAL_HOST) as _ws:
                assert_open(_ws)
        warnings = [r for r in caplog.records if "dev mode" in r.getMessage()]
        assert len(warnings) == 1  # one-time warning

    def test_redundant_auth_frame_ignored_in_dev_mode(self, app):
        c = TestClient(app, client=LOCAL)
        with c.websocket_connect("/ws", headers=LOCAL_HOST) as ws:
            ws.send_json({"type": "auth", "token": "anything"})
            assert_open(ws)

    def test_non_loopback_denied_without_token(self, app):
        c = TestClient(app, client=REMOTE)
        assert _closed_code(c, "/ws") == 4401
        assert _closed_code(c, "/ws/agent") == 4401

    def test_hub_host_peer_is_not_loopback_in_dev_mode(self, app, monkeypatch):
        monkeypatch.setenv("HUB_HOST", "100.101.102.50")
        c = TestClient(app, client=("100.101.102.50", 50000))
        assert _closed_code(c, "/ws") == 4401

    def test_rest_loopback_allowed_remote_denied(self, app):
        local = TestClient(app, client=LOCAL, base_url="http://localhost")
        assert local.get("/api/facts").status_code == 200
        assert TestClient(app, client=REMOTE).get("/api/facts").status_code == 401

    def test_rest_dns_rebinding_host_denied(self, app):
        # Loopback peer but attacker hostname in Host: a rebinding page.
        rebound = TestClient(app, client=LOCAL, base_url="http://evil.example")
        assert rebound.get("/api/facts").status_code == 401

    def test_rest_null_origin_denied_in_dev_mode(self, app):
        local = TestClient(app, client=LOCAL, base_url="http://localhost")
        assert local.get("/api/facts", headers={"Origin": "null"}).status_code == 403


class TestRest:
    def test_missing_bearer_401(self, app, with_token):
        assert TestClient(app, client=REMOTE).get("/api/facts").status_code == 401

    def test_wrong_bearer_401(self, app, with_token):
        r = TestClient(app, client=REMOTE).get("/api/facts", headers={"Authorization": "Bearer x"})
        assert r.status_code == 401

    def test_non_bearer_scheme_401(self, app, with_token):
        r = TestClient(app, client=REMOTE).get("/api/facts", headers={"Authorization": f"Basic {TOKEN}"})
        assert r.status_code == 401

    def test_correct_bearer_ok(self, app, with_token):
        r = TestClient(app, client=REMOTE).get("/api/facts", headers={"Authorization": f"Bearer {TOKEN}"})
        assert r.status_code == 200

    def test_token_not_accepted_as_query_on_rest(self, app, with_token):
        assert TestClient(app, client=REMOTE).get(f"/api/facts?token={TOKEN}").status_code == 401

    def test_every_api_route_requires_auth(self, app):
        from fastapi.routing import APIRoute
        checked = 0
        from tests._routes import api_routes
        for route in api_routes(app):
            # /api/hub-identity is the one deliberately public route: an HMAC challenge that reveals no secret (R4-D)
            if route.path.startswith("/api/") and route.path != "/api/hub-identity":
                deps = route.dependency_calls
                assert auth.require_api_auth in deps, f"{route.path} lacks auth"
                checked += 1
        assert checked >= 9

    def test_status_and_index_public_and_leak_no_token(self, app, with_token):
        c = TestClient(app, client=REMOTE)
        r = c.get("/status")
        assert r.status_code == 200 and TOKEN not in r.text
        assert c.get("/").status_code == 200


class TestRateLimit:
    def test_valid_token_always_works_after_many_failures(self, app, with_token):
        # No lockout: a correct token authenticates whatever the peer's history.
        c = TestClient(app, client=REMOTE)
        for _ in range(100):
            assert _closed_code(c, "/ws?token=bad") == 4401
        with c.websocket_connect(f"/ws?token={TOKEN}") as _ws:
            assert_open(_ws)
        for _ in range(20):
            assert c.get("/api/facts", headers={"Authorization": "Bearer bad"}).status_code == 401
        r = c.get("/api/facts", headers={"Authorization": f"Bearer {TOKEN}"})
        assert r.status_code == 200

    def test_bad_token_delay_grows_and_is_capped(self, app, with_token):
        c = TestClient(app, client=REMOTE)
        for _ in range(12):
            _closed_code(c, "/ws?token=bad")
        d = auth.TEST_SLEPT
        assert d[0] == pytest.approx(auth.TARPIT_BASE_SECONDS)
        assert d[1] == pytest.approx(auth.TARPIT_BASE_SECONDS * 2)
        assert d == sorted(d) and max(d) == auth.TARPIT_CAP_SECONDS == d[-1]

    def test_loopback_cap_is_lower(self, app, with_token):
        c = TestClient(app, client=("127.0.0.1", 9), headers={"host": "localhost"})
        for _ in range(12):
            c.get("/api/facts", headers={"Authorization": "Bearer bad"})
        assert max(auth.TEST_SLEPT) == auth.TARPIT_CAP_LOOPBACK_SECONDS

    def test_failures_from_one_peer_do_not_delay_another(self, app, with_token):
        a = TestClient(app, client=REMOTE)
        for _ in range(6):
            _closed_code(a, "/ws?token=bad")
        auth.TEST_SLEPT.clear()
        b = TestClient(app, client=("100.64.0.8", 1))
        _closed_code(b, "/ws?token=bad")
        assert auth.TEST_SLEPT == [auth.TARPIT_BASE_SECONDS]
        with b.websocket_connect(f"/ws?token={TOKEN}") as _ws:
            assert_open(_ws)
        assert auth.TEST_SLEPT == [auth.TARPIT_BASE_SECONDS]  # valid token: no delay

    def test_failures_decay_after_quiet_period(self):
        assert auth.failure_delay("p", now=100.0) == auth.TARPIT_BASE_SECONDS
        assert auth.failure_delay("p", now=101.0) == auth.TARPIT_BASE_SECONDS * 2
        assert auth.failure_delay("p", now=101.0 + auth.FAIL_DECAY_SECONDS + 1) == auth.TARPIT_BASE_SECONDS

    def test_token_comparison_runs_for_every_attempt(self, app, with_token, monkeypatch):
        calls = []
        real = auth.tokens_match
        monkeypatch.setattr(auth, "tokens_match", lambda a, b: calls.append(a) or real(a, b))
        c = TestClient(app, client=REMOTE)
        for _ in range(15):
            _closed_code(c, "/ws?token=bad")
        with c.websocket_connect(f"/ws?token={TOKEN}") as _ws:
            assert_open(_ws)
        assert len(calls) == 16

    def test_concurrent_unauthenticated_cap(self, app, with_token):
        # only sockets waiting on a FIRST FRAME count; non-loopback cap is hard
        auth._unauth_conns[REMOTE[0]] = auth.MAX_UNAUTH_CONNS_PER_PEER
        c = TestClient(app, client=REMOTE)
        with c.websocket_connect("/ws") as ws:
            ws.send_json({"type": "auth", "token": TOKEN})
            with pytest.raises(Exception):
                ws.receive_json()
        # a header/query token never waits, so it is not subject to the cap
        with c.websocket_connect(f"/ws?token={TOKEN}") as _ws:
            assert_open(_ws)
        auth._unauth_conns.clear()
        with c.websocket_connect("/ws") as ws:
            ws.send_json({"type": "auth", "token": TOKEN})
        assert not auth._unauth_conns  # counter released

    def test_loopback_gets_larger_cap_and_shorter_timeout(self, app, with_token, monkeypatch):
        seen = []
        real = asyncio.wait_for

        async def spy(aw, timeout):
            seen.append(timeout)
            return await real(aw, timeout)
        monkeypatch.setattr(auth.asyncio, "wait_for", spy)
        monkeypatch.setenv("IRIS_LOCAL_OWNER", "off")  # this test is about the first-frame path, not the local owner
        c = TestClient(app, client=("127.0.0.1", 9), headers={"host": "localhost"})
        auth._unauth_conns["127.0.0.1"] = auth.MAX_UNAUTH_CONNS_PER_PEER  # crowded, below loopback cap
        with c.websocket_connect("/ws") as ws:
            ws.send_json({"type": "auth", "token": TOKEN})
        assert auth.AUTH_TIMEOUT_CROWDED_SECONDS in seen
        auth._unauth_conns["127.0.0.1"] = auth.MAX_UNAUTH_CONNS_LOOPBACK
        with c.websocket_connect("/ws") as ws:
            ws.send_json({"type": "auth", "token": TOKEN})
            with pytest.raises(Exception):
                ws.receive_json()

    def test_weak_token_refuses_to_start(self, app, monkeypatch):
        monkeypatch.setenv("IRIS_TOKEN", "short-1234")
        with pytest.raises(RuntimeError, match="token_urlsafe"):
            with TestClient(app):
                pass

    def test_strong_token_starts(self, app, with_token):
        auth.validate_token_config()  # 32+ chars: no error
        monkeypatch_free = TOKEN
        assert len(monkeypatch_free) >= auth.MIN_TOKEN_CHARS

    def test_unset_token_still_dev_mode_and_weak_never_downgrades(self, app, monkeypatch):
        monkeypatch.delenv("IRIS_TOKEN", raising=False)
        auth.validate_token_config()  # unset: allowed (loopback-only dev mode)
        # a weak token appearing after startup must fail closed, not authenticate or open up
        monkeypatch.setenv("IRIS_TOKEN", "short-1234")
        assert auth.get_token() == "short-1234"
        assert auth._accept("short-1234", "short-1234") is False
        remote = TestClient(app, client=REMOTE)
        assert remote.get("/api/facts", headers={"Authorization": "Bearer short-1234"}).status_code == 401
        monkeypatch.setenv("IRIS_LOCAL_OWNER", "off")
        local = TestClient(app, client=("127.0.0.1", 9), headers={"host": "localhost"})
        assert local.get("/api/facts").status_code == 401  # not dev mode: a token is configured

    def test_parallel_bad_attempts_serialized_and_queue_capped(self):
        order = []

        async def slow(delay):
            order.append(("start", delay))
            await asyncio.sleep(0.05)
            order.append(("end", delay))

        async def run():
            auth._sleep = slow
            try:
                return await asyncio.gather(*[auth._tarpit("1.1.1.1", False) for _ in range(auth.MAX_TARPIT_QUEUE + 3)])
            finally:
                auth._sleep = asyncio.sleep
        results = asyncio.run(run())
        assert results.count(False) == 3 and results.count(True) == auth.MAX_TARPIT_QUEUE
        kinds = [k for k, _ in order]
        assert kinds == ["start", "end"] * auth.MAX_TARPIT_QUEUE  # never two delays in flight
        assert not auth._tarpit_waiters and not auth._tarpit_locks

    def test_valid_token_passes_even_when_tarpit_queue_full(self, app, with_token):
        auth._tarpit_waiters[REMOTE[0]] = auth.MAX_TARPIT_QUEUE
        c = TestClient(app, client=REMOTE)
        assert c.get("/api/facts", headers={"Authorization": f"Bearer {TOKEN}"}).status_code == 200
        assert c.get("/api/facts", headers={"Authorization": "Bearer bad"}).status_code == 429

    def test_message_rate_limiter_unit(self):
        lim = auth.MessageRateLimiter(limit=3, window=10)
        assert [lim.allow() for _ in range(5)] == [True, True, True, False, False]

    def test_ws_message_flood_gets_error(self, app, with_token, monkeypatch):
        monkeypatch.setattr(auth, "MSG_LIMIT", 3)
        c = TestClient(app, client=REMOTE)
        with c.websocket_connect(f"/ws?token={TOKEN}") as ws:
            for _ in range(4):
                ws.send_json({"type": "noop"})
            msg = ws.receive_json()
            assert msg["type"] == "error" and "Rate limit" in msg["text"]


class TestOrigin:
    def test_disallowed_origin_rejected_even_with_valid_token(self, app, with_token):
        c = TestClient(app, client=REMOTE)
        code = _closed_code(c, f"/ws?token={TOKEN}", headers={"Origin": "https://evil.example"})
        assert code == 4403

    def test_missing_origin_allowed(self, app, with_token):
        with TestClient(app, client=REMOTE).websocket_connect(f"/ws?token={TOKEN}") as ws:
            assert_open(ws)

    @pytest.mark.parametrize("origin", ["http://localhost:5173", "null", "http://localhost:7865"])
    def test_default_allowed_origins(self, app, with_token, origin):
        c = TestClient(app, client=REMOTE)
        with c.websocket_connect(f"/ws?token={TOKEN}", headers={"Origin": origin}) as ws:
            assert_open(ws)

    def test_null_origin_rejected_in_dev_mode(self, app):
        c = TestClient(app, client=LOCAL)
        assert _closed_code(c, "/ws", headers={"Origin": "null"}) == 4403

    def test_evil_origin_rejected_in_dev_mode(self, app):
        c = TestClient(app, client=LOCAL)
        assert _closed_code(c, "/ws", headers={"Origin": "https://evil.example"}) == 4403

    def test_env_override(self, app, with_token, monkeypatch):
        monkeypatch.setenv("IRIS_ALLOWED_ORIGINS", "https://hub.example")
        c = TestClient(app, client=REMOTE)
        with c.websocket_connect(f"/ws?token={TOKEN}", headers={"Origin": "https://hub.example"}) as _ws:
            assert_open(_ws)
        assert _closed_code(c, f"/ws?token={TOKEN}", headers={"Origin": "http://localhost:5173"}) == 4403

    def test_public_origin_added_to_defaults(self, app, with_token, monkeypatch):
        monkeypatch.setenv("IRIS_PUBLIC_ORIGIN", "https://hub.tail1234.ts.net/")
        monkeypatch.setenv("IRIS_PWA_LEGACY", "on")  # AP-01/D10: without this the owner token is refused from this origin
        c = TestClient(app, client=REMOTE)
        with c.websocket_connect(f"/ws?token={TOKEN}", headers={"Origin": "https://hub.tail1234.ts.net"}) as _ws:
            assert_open(_ws)
        assert "http://localhost:5173" in auth.allowed_origins()  # defaults kept
        assert _closed_code(c, f"/ws?token={TOKEN}", headers={"Origin": "https://evil.example"}) == 4403

    @pytest.mark.parametrize("bad", ["*", "https://x.ts.net/path", "https://u:p@x.ts.net", "ftp://x", "hub.ts.net"])
    def test_public_origin_rejects_malformed(self, monkeypatch, bad):
        monkeypatch.setenv("IRIS_PUBLIC_ORIGIN", bad)
        assert bad not in auth.allowed_origins()

    def test_default_cors_not_wildcard(self):
        origins = auth.allowed_origins()
        assert "*" not in origins and "http://localhost:5173" in origins


class TestHelpers:
    def test_tokens_match(self):
        assert auth.tokens_match("abc", "abc")
        assert not auth.tokens_match("abd", "abc")
        assert not auth.tokens_match(None, "abc")
        assert not auth.tokens_match("", "")
        assert auth.tokens_match("päss", "päss")

    def test_log_filter_redacts_token(self):
        import logging
        rec = logging.LogRecord(
            "uvicorn.access", 20, "", 0, '%s "WebSocket %s"',
            ("1.2.3.4", "/ws?token=abc123&x=1"), None,
        )
        auth._RedactTokenFilter().filter(rec)
        assert "abc123" not in rec.getMessage() and "token=[redacted]" in rec.getMessage()
