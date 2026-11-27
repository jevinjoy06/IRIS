"""OAuth device grant: flow, security properties, scope enforcement, revocation, CLI, doctor."""
import contextlib
import logging
import re
import sqlite3

import pytest

from tests.wsutil import assert_open
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from hub import api_auth, auth, memory
from hub.oauth import live, service, store, tokens

pytestmark = pytest.mark.no_auto_auth

TOKEN = "legacy-Vq3n9XzK2mP8wLr5TbY7cHf4JdG6sAe1UoN0iQx"
REMOTE = ("100.64.0.7", 50000)
LOCAL = ("127.0.0.1", 50000)
DEVICE = "urn:ietf:params:oauth:grant-type:device_code"
LEGACY = {"Authorization": f"Bearer {TOKEN}"}


@pytest.fixture
def clock(monkeypatch):
    t = [1_700_000_000.0]
    monkeypatch.setattr(store, "_now", lambda: t[0])
    return t


@pytest.fixture(autouse=True)
def oauth_env(temp_db, tmp_path, monkeypatch, clock):
    monkeypatch.setenv("IRIS_TOKEN", TOKEN)
    monkeypatch.delenv("IRIS_AUTH_MODE", raising=False)
    monkeypatch.setenv("IRIS_OAUTH_SECRET_FILE", str(tmp_path / "oauth_secret"))
    for mod in (store, tokens):
        mod.reset_cache()
    service.reset_state()
    live.reset()
    yield
    live.reset()


@pytest.fixture
def app():
    from hub.server import app as hub_app
    return hub_app


@pytest.fixture
def remote(app):
    return TestClient(app, client=REMOTE)


def start(c, client_id="iris-client", scope=None, name="Test Laptop"):
    body = {"client_id": client_id, "device_name": name}
    if scope:
        body["scope"] = scope
    r = c.post("/oauth/device_authorization", json=body)
    assert r.status_code == 200, r.text
    return r.json()


def poll(c, device_code, wait=6.0, clock_ref=None):
    if clock_ref is not None:
        clock_ref[0] += wait
    return c.post("/oauth/token", data={"grant_type": DEVICE, "device_code": device_code, "client_id": "iris-client"})


def approve(c, user_code, headers=LEGACY):
    return c.post("/api/oauth/approve", json={"user_code": user_code, "confirm_admin": True}, headers=headers)


def pair(c, clock, kind="client", scope=None, name="Test Laptop"):
    cid = "iris-client" if kind == "client" else "iris-agent"
    dev = start(c, cid, scope, name)
    assert approve(c, dev["user_code"]).status_code == 200
    r = poll(c, dev["device_code"], clock_ref=clock)
    assert r.status_code == 200, r.text
    return r.json()


def bearer(tok):
    return {"Authorization": f"Bearer {tok}"}


def closed_code(c, url, send=None):
    try:
        with c.websocket_connect(url) as ws:
            if send:
                ws.send_json(send)
            ws.receive_json()
    except WebSocketDisconnect as e:
        return e.code
    return None


# --- flow ------------------------------------------------------------------------

class TestFlow:
    def test_device_authorization_response_shape(self, remote):
        d = start(remote)
        assert re.fullmatch(r"[BCDFGHJKLMNPQRSTVWXZ]{4}-[BCDFGHJKLMNPQRSTVWXZ]{4}", d["user_code"])
        assert d["expires_in"] == 600 and d["interval"] == 5
        assert d["verification_uri"].endswith("/oauth/device")
        assert d["user_code"] in d["verification_uri_complete"]
        assert d["device_code"].startswith("idc_") and len(d["device_code"]) > 40

    def test_happy_path(self, remote, clock):
        t = pair(remote, clock)
        assert t["token_type"] == "Bearer" and t["expires_in"] == 900 and t["scope"] == "client"
        assert t["access_token"].startswith("iat1.") and t["refresh_token"].startswith("irt_")
        me = remote.get("/api/oauth/me", headers=bearer(t["access_token"])).json()
        assert me["via"] == "oauth" and me["grant_id"] == t["grant_id"]
        assert remote.get("/api/facts", headers=bearer(t["access_token"])).status_code == 200

    def test_form_and_json_bodies_both_accepted(self, remote, clock):
        d = start(remote)
        approve(remote, d["user_code"])
        clock[0] += 6
        r = remote.post("/oauth/token", json={"grant_type": DEVICE, "device_code": d["device_code"]})
        assert r.status_code == 200

    def test_authorization_pending(self, remote, clock):
        d = start(remote)
        r = poll(remote, d["device_code"], clock_ref=clock)
        assert r.status_code == 400 and r.json()["error"] == "authorization_pending"

    def test_slow_down_grows_interval(self, remote, clock):
        d = start(remote)
        poll(remote, d["device_code"], clock_ref=clock)
        r = poll(remote, d["device_code"], wait=1.0, clock_ref=clock)
        assert r.json()["error"] == "slow_down" and r.json()["interval"] == 10
        r = poll(remote, d["device_code"], wait=6.0, clock_ref=clock)   # 6 < 10 -> still too fast
        assert r.json()["error"] == "slow_down" and r.json()["interval"] == 15
        r = poll(remote, d["device_code"], wait=16.0, clock_ref=clock)
        assert r.json()["error"] == "authorization_pending"

    def test_expired_device_code(self, remote, clock):
        d = start(remote)
        clock[0] += 601
        assert poll(remote, d["device_code"]).json()["error"] == "expired_token"

    def test_denied(self, remote, clock):
        d = start(remote)
        assert remote.post("/api/oauth/deny", json={"user_code": d["user_code"]}, headers=LEGACY).status_code == 200
        assert poll(remote, d["device_code"], clock_ref=clock).json()["error"] == "access_denied"

    def test_user_code_is_single_use(self, remote):
        d = start(remote)
        assert approve(remote, d["user_code"]).status_code == 200
        assert approve(remote, d["user_code"]).status_code == 404      # already decided
        assert remote.post("/api/oauth/deny", json={"user_code": d["user_code"]}, headers=LEGACY).status_code == 404

    def test_user_code_input_is_forgiving(self, remote):
        d = start(remote)
        sloppy = d["user_code"].replace("-", " ").lower()
        assert approve(remote, sloppy).status_code == 200

    def test_device_code_reuse_revokes_the_grant(self, remote, clock):
        d = start(remote)
        approve(remote, d["user_code"])
        first = poll(remote, d["device_code"], clock_ref=clock)
        assert first.status_code == 200
        access = first.json()["access_token"]
        again = poll(remote, d["device_code"], clock_ref=clock)
        assert again.status_code == 400 and again.json()["error"] == "invalid_grant"
        assert remote.get("/api/facts", headers=bearer(access)).status_code == 401   # grant revoked

    def test_unknown_client_and_scopes(self, remote):
        assert remote.post("/oauth/device_authorization", json={"client_id": "nope"}).status_code == 401
        r = remote.post("/oauth/device_authorization", json={"client_id": "iris-agent", "scope": "admin"})
        assert r.status_code == 400 and r.json()["error"] == "invalid_scope"
        r = remote.post("/oauth/device_authorization", json={"client_id": "iris-client", "scope": "client admin"})
        assert r.status_code == 200

    def test_unsupported_grant_type(self, remote):
        r = remote.post("/oauth/token", data={"grant_type": "password", "username": "x"})
        assert r.json()["error"] == "unsupported_grant_type"

    def test_device_name_sanitised(self, remote):
        d = start(remote, name="<img src=x onerror=alert(1)>" + "A" * 200)
        pending = remote.get("/api/oauth/pending", headers=LEGACY).json()["requests"]
        name = [p for p in pending if p["user_code"] == d["user_code"]][0]["device_name"]
        assert "<" not in name and ">" not in name and len(name) <= 64


# --- refresh tokens ----------------------------------------------------------------

class TestRefresh:
    def _refresh(self, c, rt):
        return c.post("/oauth/token", data={"grant_type": "refresh_token", "refresh_token": rt})

    def test_rotation(self, remote, clock):
        t = pair(remote, clock)
        r = self._refresh(remote, t["refresh_token"])
        assert r.status_code == 200
        n = r.json()
        assert n["refresh_token"] != t["refresh_token"] and n["grant_id"] == t["grant_id"]
        assert remote.get("/api/facts", headers=bearer(n["access_token"])).status_code == 200

    def test_reuse_revokes_the_whole_family(self, remote, clock):
        t = pair(remote, clock)
        n = self._refresh(remote, t["refresh_token"]).json()
        stale = self._refresh(remote, t["refresh_token"])               # the old one again: theft signal
        assert stale.status_code == 400 and stale.json()["error"] == "invalid_grant"
        assert self._refresh(remote, n["refresh_token"]).status_code == 400   # legit holder is cut off too
        assert remote.get("/api/facts", headers=bearer(n["access_token"])).status_code == 401
        grants = remote.get("/api/oauth/grants?include_revoked=true", headers=LEGACY).json()["grants"]
        assert grants[0]["revoked"] is True

    def test_sliding_thirty_days(self, remote, clock):
        t = pair(remote, clock)
        rt = t["refresh_token"]
        for _ in range(3):                      # 29 days each: would expire without sliding
            clock[0] += 29 * 86400
            r = self._refresh(remote, rt)
            assert r.status_code == 200
            rt = r.json()["refresh_token"]
        clock[0] += 31 * 86400
        assert self._refresh(remote, rt).json()["error"] == "invalid_grant"

    def test_access_token_expires_in_fifteen_minutes(self, remote, clock):
        t = pair(remote, clock)
        clock[0] += 899
        assert remote.get("/api/facts", headers=bearer(t["access_token"])).status_code == 200
        clock[0] += 2
        assert remote.get("/api/facts", headers=bearer(t["access_token"])).status_code == 401

    def test_unknown_refresh_token(self, remote):
        assert self._refresh(remote, "irt_nope").json()["error"] == "invalid_grant"

    def test_revoke_endpoint_with_refresh_token(self, remote, clock):
        t = pair(remote, clock)
        assert remote.post("/oauth/revoke", data={"token": t["refresh_token"]}).status_code == 200
        assert remote.get("/api/facts", headers=bearer(t["access_token"])).status_code == 401
        assert self._refresh(remote, t["refresh_token"]).status_code == 400

    def test_revoke_endpoint_never_reveals_existence(self, remote):
        assert remote.post("/oauth/revoke", data={"token": "irt_whatever"}).status_code == 200
        assert remote.post("/oauth/revoke", data={}).status_code == 200


# --- scopes, legacy token, modes ------------------------------------------------------

class TestScopesAndModes:
    def test_agent_token_scope_enforcement(self, remote, clock):
        t = pair(remote, clock, kind="agent")
        assert t["scope"] == "agent"
        h = bearer(t["access_token"])
        assert remote.get("/api/facts", headers=h).status_code == 403
        assert remote.get("/api/oauth/grants", headers=h).status_code == 403
        assert closed_code(remote, "/ws", {"type": "auth", "token": t["access_token"]}) == 4403
        with remote.websocket_connect("/ws/agent") as ws:
            ws.send_json({"type": "auth", "token": t["access_token"]})
            ws.send_json({"type": "register", "device_id": "agent-1", "device_name": None})

    def test_client_token_cannot_use_admin_routes_or_agent_socket(self, remote, clock):
        t = pair(remote, clock, scope="client")
        h = bearer(t["access_token"])
        assert remote.get("/api/facts", headers=h).status_code == 200
        assert remote.get("/api/oauth/grants", headers=h).status_code == 403
        assert approve(remote, "BCDF-GHJK", headers=h).status_code == 403
        assert closed_code(remote, "/ws/agent", {"type": "auth", "token": t["access_token"]}) == 4403

    def test_admin_token_manages_grants(self, remote, clock):
        t = pair(remote, clock, scope="client admin")
        h = bearer(t["access_token"])
        g = remote.get("/api/oauth/grants", headers=h).json()["grants"]
        assert len(g) == 1 and g[0]["current"] is True and g[0]["name"] == "Test Laptop"
        assert remote.get("/api/oauth/pending", headers=h).status_code == 200

    def test_ws_with_oauth_token_all_three_ways(self, remote, clock):
        t = pair(remote, clock)
        a = t["access_token"]
        for url, hdr in (("/ws", bearer(a)), (f"/ws?token={a}", {})):
            with remote.websocket_connect(url, headers=hdr) as ws:
                assert_open(ws)  # a rejected socket raises here
        with remote.websocket_connect("/ws") as ws:
            ws.send_json({"type": "auth", "token": a})
            assert_open(ws)

    def test_legacy_token_still_works_in_hybrid_mode(self, remote):
        assert remote.get("/api/facts", headers=LEGACY).status_code == 200
        with remote.websocket_connect("/ws", headers=LEGACY) as _ws:
            assert_open(_ws)
        assert remote.get("/api/oauth/grants", headers=LEGACY).status_code == 200

    def test_forged_and_garbage_tokens_rejected(self, remote, clock):
        t = pair(remote, clock)
        a = t["access_token"]
        head, body, sig = a.split(".")
        for bad in (f"{head}.{body}.{sig[:-2]}AA", f"{head}.{body}x.{sig}", "iat1.", "iat1.a.b", a + "x", "iat1"):
            assert remote.get("/api/facts", headers=bearer(bad)).status_code == 401
        assert closed_code(remote, "/ws?token=" + a[:-3] + "AAA") == 4401

    def test_oauth_only_disables_legacy_for_remote_rest_and_ws(self, remote, clock, monkeypatch):
        t = pair(remote, clock, scope="client admin")
        monkeypatch.setenv("IRIS_AUTH_MODE", "oauth_only")
        assert remote.get("/api/facts", headers=LEGACY).status_code == 401
        assert closed_code(remote, "/ws?token=" + TOKEN) == 4401
        assert remote.get("/api/facts", headers=bearer(t["access_token"])).status_code == 200
        with remote.websocket_connect("/ws", headers=bearer(t["access_token"])) as _ws:
            assert_open(_ws)

    def test_oauth_only_keeps_legacy_for_loopback_and_owner_bootstrap(self, app, remote, monkeypatch):
        monkeypatch.setenv("IRIS_AUTH_MODE", "oauth_only")
        local = TestClient(app, client=LOCAL, base_url="http://localhost")
        assert local.get("/api/facts", headers=LEGACY).status_code == 200
        with local.websocket_connect("/ws", headers={**LEGACY, "host": "localhost:7865"}) as _ws:
            assert_open(_ws)
        # the owner bootstrap endpoints accept the legacy token from anywhere
        assert remote.get("/api/oauth/grants", headers=LEGACY).status_code == 200
        d = start(remote)
        assert approve(remote, d["user_code"]).status_code == 200

    def test_dev_mode_no_token_loopback_only(self, app, monkeypatch):
        monkeypatch.delenv("IRIS_TOKEN")
        local = TestClient(app, client=LOCAL, base_url="http://localhost")
        assert local.get("/api/oauth/grants").status_code == 200
        assert TestClient(app, client=REMOTE).get("/api/oauth/grants").status_code == 401

    def test_every_oauth_api_route_requires_auth(self, app):
        from fastapi.routing import APIRoute
        n = 0
        from tests._routes import api_routes
        for route in api_routes(app):
            if route.path.startswith("/api/oauth"):
                assert auth.require_api_auth in [d.call for d in route.dependant.dependencies], route.path
                n += 1
        assert n >= 5
        for route in api_routes(app):
            if route.path in ("/api/oauth/grants", "/api/oauth/pending",
                                                              "/api/oauth/approve", "/api/oauth/deny"):
                assert api_auth.require_admin_auth in [d.call for d in route.dependant.dependencies], route.path

    def test_scope_helper(self):
        assert api_auth.scope_allows({"admin"}, "client") and not api_auth.scope_allows({"agent"}, "client")
        assert not api_auth.scope_allows({"client"}, "admin") and api_auth.scope_allows({"agent"}, "agent")


# --- revocation -----------------------------------------------------------------------

class TestRevocation:
    def test_revoke_via_api_takes_effect_immediately(self, remote, clock):
        a = pair(remote, clock, name="A")
        b = pair(remote, clock, name="B")
        gid = a["grant_id"]
        r = remote.delete(f"/api/oauth/grants/{gid}", headers=LEGACY)
        assert r.status_code == 200
        assert remote.get("/api/facts", headers=bearer(a["access_token"])).status_code == 401
        assert remote.get("/api/facts", headers=bearer(b["access_token"])).status_code == 200
        assert remote.delete(f"/api/oauth/grants/{gid}", headers=LEGACY).status_code == 404
        names = [g["name"] for g in remote.get("/api/oauth/grants", headers=LEGACY).json()["grants"]]
        assert names == ["B"]

    def test_revoke_closes_live_websocket(self, app, clock, monkeypatch):
        from contextlib import asynccontextmanager

        @asynccontextmanager
        async def no_lifespan(_app):
            yield
        monkeypatch.setattr(app.router, "lifespan_context", no_lifespan)
        with TestClient(app, client=REMOTE) as c:       # one shared event loop for ws + DELETE
            t = pair(c, clock)
            with c.websocket_connect("/ws", headers=bearer(t["access_token"])) as ws:
                ws.send_json({"type": "register_device", "device_id": "d1", "device_name": None})
                r = c.delete(f"/api/oauth/grants/{t['grant_id']}", headers=LEGACY)
                assert r.json()["closed_sockets"] == 1
                with pytest.raises(WebSocketDisconnect) as ei:
                    ws.receive_json()
                assert ei.value.code == 4401

    def test_live_registry_closes_all_sockets_of_a_grant(self):
        import asyncio

        class FakeWS:
            def __init__(self):
                self.code = None

            async def close(self, code):
                self.code = code
        a, b, other = FakeWS(), FakeWS(), FakeWS()
        live.register("g1", a)
        live.register("g1", b)
        live.register("g2", other)
        assert asyncio.run(live.close_grant("g1")) == 2
        assert a.code == b.code == 4401 and other.code is None


class TestLiveCredentialRevalidation:
    def test_revoked_grant_closes_ws_on_next_privileged_message(self, remote, clock):
        t = pair(remote, clock)
        with remote.websocket_connect("/ws", headers=bearer(t["access_token"])) as ws:
            ws.send_json({"type": "register_device", "device_id": "d1", "device_name": None})
            service.revoke_grant(t["grant_id"])        # no running loop here: the socket is NOT closed for us
            ws.send_json({"type": "message", "text": "run something"})
            with pytest.raises(WebSocketDisconnect) as ei:
                ws.receive_json()
            assert ei.value.code == 4401

    def test_revoked_grant_closes_agent_ws_on_next_message(self, remote, clock):
        t = pair(remote, clock, kind="agent")
        with remote.websocket_connect("/ws/agent", headers=bearer(t["access_token"])) as ws:
            ws.send_json({"type": "register", "device_id": "a1", "device_name": None})
            service.revoke_grant(t["grant_id"])
            ws.send_json({"type": "exec_result", "request_id": "r", "stdout": "x"})
            with pytest.raises(WebSocketDisconnect) as ei:
                ws.receive_json()
            assert ei.value.code == 4401

    def test_expired_access_token_on_live_ws(self, remote, clock):
        t = pair(remote, clock)
        with remote.websocket_connect("/ws", headers=bearer(t["access_token"])) as ws:
            ws.send_json({"type": "register_device", "device_id": "d1", "device_name": None})
            clock[0] += 901
            ws.send_json({"type": "message", "text": "hello"})
            with pytest.raises(WebSocketDisconnect) as ei:
                ws.receive_json()
            assert ei.value.code == 4401

    def test_in_band_reauth_keeps_socket_alive_past_expiry(self, remote, clock):
        t = pair(remote, clock)
        with remote.websocket_connect("/ws", headers=bearer(t["access_token"])) as ws:
            clock[0] += 800
            fresh = remote.post("/oauth/token", data={"grant_type": "refresh_token",
                                                      "refresh_token": t["refresh_token"]}).json()
            ws.send_json({"type": "auth", "token": fresh["access_token"]})
            clock[0] += 400                      # the ORIGINAL token is now expired; the renewed one is not
            ws.send_json({"type": "oauth_decision", "user_code": "BCDF-GHJK", "approve": True})
            assert "admin scope" in ws.receive_json()["text"]   # still connected and answering

    def test_reauth_with_another_grants_token_is_ignored(self, remote, clock):
        a, b = pair(remote, clock, name="A"), pair(remote, clock, name="B")
        with remote.websocket_connect("/ws", headers=bearer(a["access_token"])) as ws:
            ws.send_json({"type": "auth", "token": b["access_token"]})
            clock[0] += 901
            ws.send_json({"type": "message", "text": "x"})
            with pytest.raises(WebSocketDisconnect):
                ws.receive_json()

    def test_revoked_admin_cannot_decide_over_ws(self, remote, clock):
        admin = pair(remote, clock, scope="client admin")
        d = start(remote)
        with remote.websocket_connect("/ws", headers=bearer(admin["access_token"])) as ws:
            service.revoke_grant(admin["grant_id"])
            ws.send_json({"type": "oauth_decision", "user_code": d["user_code"], "approve": True})
            with pytest.raises(WebSocketDisconnect):
                ws.receive_json()
        assert service.list_pending()[0]["status"] == "pending"

    def test_watchdog_drops_idle_socket(self, remote, clock, monkeypatch):
        monkeypatch.setattr(auth, "REVALIDATE_SECONDS", 0.05)
        t = pair(remote, clock)
        with remote.websocket_connect("/ws", headers=bearer(t["access_token"])) as ws:
            service.revoke_grant(t["grant_id"])
            with pytest.raises(WebSocketDisconnect) as ei:
                ws.receive_json()          # no message sent: the periodic check closes it
            assert ei.value.code == 4401

    def test_secret_rotation_drops_live_socket(self, remote, clock):
        t = pair(remote, clock)
        with remote.websocket_connect("/ws", headers=bearer(t["access_token"])) as ws:
            tokens.rotate_secret()
            ws.send_json({"type": "message", "text": "hi"})
            with pytest.raises(WebSocketDisconnect):
                ws.receive_json()

    def test_secret_rotated_by_another_process_is_noticed(self):
        a = tokens.load_secret()
        tokens.secret_path().write_text("Z" * 64)       # what `python -m hub auth rotate-secret` does
        assert tokens.load_secret() != a

    def test_revoke_all_and_rotate_close_every_live_socket(self, app, clock, monkeypatch):
        from contextlib import asynccontextmanager

        @asynccontextmanager
        async def no_lifespan(_app):
            yield
        monkeypatch.setattr(app.router, "lifespan_context", no_lifespan)
        with TestClient(app, client=REMOTE) as c:
            a, b = pair(c, clock, name="A"), pair(c, clock, name="B")
            with c.websocket_connect("/ws", headers=bearer(a["access_token"])) as wa,                     c.websocket_connect("/ws", headers=bearer(b["access_token"])) as wb:
                c.portal.call(service.revoke_all)
                for w in (wa, wb):
                    with pytest.raises(WebSocketDisconnect) as ei:
                        w.receive_json()
                    assert ei.value.code == 4401
            t = pair(c, clock, name="C")
            with c.websocket_connect("/ws", headers=bearer(t["access_token"])) as w:
                c.portal.call(tokens.rotate_secret)
                with pytest.raises(WebSocketDisconnect):
                    w.receive_json()


# --- brute force / abuse ----------------------------------------------------------------

class TestBruteForce:
    def test_bad_device_codes_are_tarpitted_with_growing_delay(self, remote):
        for _ in range(5):
            r = remote.post("/oauth/token", data={"grant_type": DEVICE, "device_code": "idc_guess"})
            assert r.json()["error"] == "invalid_grant"
        d = auth.TEST_SLEPT
        assert len(d) == 5 and d == sorted(d) and d[-1] > d[0]

    def test_bad_refresh_tokens_are_tarpitted(self, remote):
        remote.post("/oauth/token", data={"grant_type": "refresh_token", "refresh_token": "irt_x"})
        assert len(auth.TEST_SLEPT) == 1

    def test_valid_device_flow_is_never_tarpitted(self, remote, clock):
        pair(remote, clock)
        assert auth.TEST_SLEPT == []

    def test_device_authorization_per_ip_rate_limit(self, remote):
        codes = []
        for _ in range(5):
            codes.append(start(remote))
        r = remote.post("/oauth/device_authorization", json={"client_id": "iris-client"})
        assert r.status_code == 429 and r.json()["error"] == "slow_down"
        # another address is unaffected
        other = TestClient(remote.app, client=("100.64.0.9", 1))
        assert other.post("/oauth/device_authorization", json={"client_id": "iris-client"}).status_code == 200

    def test_global_pending_cap(self, app, monkeypatch):
        monkeypatch.setattr(service, "MAX_ACTIVE_CODES", 3)
        n = 0
        for i in range(5):
            c = TestClient(app, client=(f"100.64.1.{i}", 1))
            n += c.post("/oauth/device_authorization", json={"client_id": "iris-client"}).status_code == 200
        assert n == 3

    def test_user_code_guessing_locks_lookups_hub_wide(self, remote):
        d = start(remote)
        for i in range(10):
            assert approve(remote, "BCDF-GH" + "JKLMNP"[i % 6] + "Z").status_code in (404,)
        r = approve(remote, d["user_code"])            # even the right code is refused during the lockout
        assert r.status_code == 429

    def test_malformed_user_codes_rejected(self):
        for bad in ("", "ABC", "AEIO-1234", "BCDF-GHJ", "BCDF-GHJKL", None, 5, "B" * 100):
            assert service.normalize_user_code(bad) is None

    def test_user_code_alphabet_is_unambiguous(self):
        alphabet = set(service.USER_CODE_ALPHABET)
        assert len(alphabet) == 20
        assert not alphabet & set("AEIOU0123456789")
        for _ in range(300):
            assert re.fullmatch(r"[BCDFGHJKLMNPQRSTVWXZ]{4}-[BCDFGHJKLMNPQRSTVWXZ]{4}", service.generate_user_code())

    def test_user_codes_have_no_obvious_bias(self):
        seen = {c for _ in range(200) for c in service.generate_user_code().replace("-", "")}
        assert len(seen) >= 18


# --- secrets hygiene -----------------------------------------------------------------------

class TestSecretsHygiene:
    def test_no_credential_in_logs_db_or_listings(self, remote, clock, caplog, temp_db):
        caplog.set_level(logging.DEBUG)
        d = start(remote)
        approve(remote, d["user_code"])
        t = poll(remote, d["device_code"], clock_ref=clock).json()
        n = remote.post("/oauth/token", data={"grant_type": "refresh_token", "refresh_token": t["refresh_token"]}).json()
        remote.post("/oauth/token", data={"grant_type": DEVICE, "device_code": "idc_wrong"})
        remote.get("/api/facts", headers=bearer("iat1.forged.sig"))
        listing = remote.get("/api/oauth/grants", headers=LEGACY).text + remote.get("/api/oauth/pending", headers=LEGACY).text
        secrets_ = [d["device_code"], t["refresh_token"], t["access_token"], n["refresh_token"], n["access_token"], TOKEN]
        for s in secrets_:
            assert s not in caplog.text
            assert s not in listing
        raw = memory._db_path().read_bytes()
        for s in (d["device_code"], t["refresh_token"], n["refresh_token"]):
            assert s.encode() not in raw                       # only SHA-256 hashes are stored
        with sqlite3.connect(memory._db_path()) as conn:
            hashes = {r[0] for r in conn.execute("SELECT token_hash FROM oauth_refresh_tokens")}
        assert store.sha256(t["refresh_token"]) in hashes and len(hashes) == 2

    def test_token_responses_are_not_cacheable(self, remote):
        r = remote.post("/oauth/token", data={"grant_type": "refresh_token", "refresh_token": "x"})
        assert r.headers["cache-control"] == "no-store"

    def test_secret_file_created_owner_only_and_strong(self, tmp_path):
        tokens.reset_cache()
        key = tokens.load_secret()
        assert len(key) >= 32 and tokens.secret_path().exists()
        import os
        if os.name != "nt":
            assert tokens.secret_path().stat().st_mode & 0o777 == 0o600
        assert tokens.load_secret() == key                   # stable across calls / reloads
        tokens.reset_cache()
        assert tokens.load_secret() == key

    def test_short_secret_refused(self, tmp_path):
        p = tokens.secret_path()
        p.write_text("short")
        tokens.reset_cache()
        with pytest.raises(tokens.SecretError):
            tokens.load_secret()
        assert tokens.weak_secret_reason() is not None

    def test_rotating_the_secret_invalidates_access_tokens_not_refresh(self, remote, clock):
        t = pair(remote, clock)
        tokens.rotate_secret()
        assert remote.get("/api/facts", headers=bearer(t["access_token"])).status_code == 401
        r = remote.post("/oauth/token", data={"grant_type": "refresh_token", "refresh_token": t["refresh_token"]})
        assert r.status_code == 200
        assert remote.get("/api/facts", headers=bearer(r.json()["access_token"])).status_code == 200

    def test_signature_compare_is_constant_time(self, monkeypatch):
        calls = []
        real = tokens.hmac.compare_digest
        monkeypatch.setattr(tokens.hmac, "compare_digest", lambda a, b: calls.append(1) or real(a, b))
        tok = tokens.make_access_token("g", "u", "client", 60)
        assert tokens.verify_access_token(tok) is not None
        assert calls
        calls.clear()
        auth.tokens_match("a", "b")  # the legacy path uses compare_digest too (auth.hmac)

    def test_token_purposes_do_not_cross(self):
        session = tokens.make_session("u1")
        assert tokens.verify_access_token(session) is None
        access = tokens.make_access_token("g", "u", "client", 60)
        assert tokens.verify_session(access) is None
        assert tokens.verify(access.replace("iat1.", "ios1."), "session", "ios1.") is None


# --- approval page: auth, CSRF, origin ------------------------------------------------------

def login(c, origin="http://testserver", token=TOKEN, user_code=""):
    return c.post("/oauth/device/login", data={"token": token, "user_code": user_code},
                  headers={"Origin": origin}, follow_redirects=False)


class TestApprovalPage:
    def test_requires_owner_sign_in(self, remote):
        r = remote.get("/oauth/device")
        assert "Owner token" in r.text and "Deny" not in r.text
        d = start(remote)
        r = remote.get(f"/oauth/device?user_code={d['user_code']}")
        assert "Owner token" in r.text and "Test Laptop" not in r.text and "Deny" not in r.text

    def test_security_headers(self, remote):
        h = remote.get("/oauth/device").headers
        assert "frame-ancestors 'none'" in h["content-security-policy"]
        assert h["x-frame-options"] == "DENY" and h["cache-control"] == "no-store"

    def test_login_sets_strict_httponly_cookie(self, remote):
        r = login(remote)
        assert r.status_code == 303
        cookie = r.headers["set-cookie"].lower()
        assert "httponly" in cookie and "samesite=strict" in cookie and "path=/oauth" in cookie
        assert TOKEN not in r.headers["set-cookie"]

    def test_login_rejects_wrong_token_with_tarpit(self, remote):
        r = login(remote, token="nope")
        assert r.status_code == 401 and "set-cookie" not in r.headers and len(auth.TEST_SLEPT) == 1

    def test_login_rejects_cross_origin(self, remote):
        assert login(remote, origin="https://evil.example").status_code == 403
        assert login(remote, origin="null").status_code == 403

    def test_full_browser_approval(self, remote, clock):
        d = start(remote, name="Kitchen PC")
        login(remote)  # the TestClient keeps the cookie jar
        page = remote.get(f"/oauth/device?user_code={d['user_code']}")
        assert page.status_code == 200 and "Kitchen PC" in page.text and d["user_code"] in page.text
        assert "100.64.0.7" in page.text and "Approve" in page.text and "Deny" in page.text
        csrf = re.search(r'name=csrf value="([^"]+)"', page.text).group(1)
        r = remote.post("/oauth/device/decision", data={"csrf": csrf, "user_code": d["user_code"], "action": "approve"},
                        headers={"Origin": "http://testserver"})
        assert r.status_code == 200 and "Approved" in r.text
        assert poll(remote, d["device_code"], clock_ref=clock).status_code == 200

    def test_decision_without_csrf_token_refused(self, remote):
        d = start(remote)
        login(remote)
        r = remote.post("/oauth/device/decision", data={"user_code": d["user_code"], "action": "approve"},
                        headers={"Origin": "http://testserver"})
        assert r.status_code == 403
        assert service.list_pending()[0]["status"] == "pending"

    def test_decision_with_foreign_csrf_token_refused(self, app, remote):
        d = start(remote)
        login(remote)
        other = TestClient(app, client=REMOTE)
        login(other)  # a different session: its CSRF token must not work here
        page = other.get(f"/oauth/device?user_code={d['user_code']}")
        foreign = re.search(r'name=csrf value="([^"]+)"', page.text).group(1)
        r = remote.post("/oauth/device/decision", data={"csrf": foreign, "user_code": d["user_code"], "action": "approve"},
                        headers={"Origin": "http://testserver"})
        assert r.status_code == 403

    def test_decision_cross_origin_refused_even_with_csrf(self, remote):
        d = start(remote)
        login(remote)
        page = remote.get(f"/oauth/device?user_code={d['user_code']}")
        csrf = re.search(r'name=csrf value="([^"]+)"', page.text).group(1)
        r = remote.post("/oauth/device/decision", data={"csrf": csrf, "user_code": d["user_code"], "action": "approve"},
                        headers={"Origin": "https://evil.example"})
        assert r.status_code == 403 and service.list_pending()[0]["status"] == "pending"

    def test_decision_with_no_session_refused(self, remote):
        d = start(remote)
        r = remote.post("/oauth/device/decision", data={"user_code": d["user_code"], "action": "approve"})
        assert r.status_code == 401

    def test_bearer_owner_can_decide_without_csrf(self, remote, clock):
        d = start(remote)
        r = remote.post("/oauth/device/decision", data={"user_code": d["user_code"], "action": "deny"}, headers=LEGACY)
        assert r.status_code == 200
        assert poll(remote, d["device_code"], clock_ref=clock).json()["error"] == "access_denied"

    def test_unknown_code_on_page(self, remote):
        login(remote)
        r = remote.get("/oauth/device?user_code=BCDF-GHJK")
        assert r.status_code == 404 and "No pending device" in r.text and len(auth.TEST_SLEPT) == 1

    def test_non_admin_oauth_token_cannot_sign_in(self, remote, clock):
        t = pair(remote, clock, scope="client")
        assert login(remote, token=t["access_token"]).status_code == 401
        t2 = pair(remote, clock, scope="client admin", name="Admin box")
        assert login(remote, token=t2["access_token"]).status_code == 303

    def test_expired_session_cookie(self, remote, clock):
        login(remote)
        clock[0] += tokens.SESSION_TTL + 5
        assert "Owner token" in remote.get("/oauth/device").text


class TestSessionBinding:
    def _signed_in(self, c):
        return "Owner token" not in c.get("/oauth/device").text

    def test_cookie_from_revoked_grant_is_rejected(self, remote, clock):
        t = pair(remote, clock, scope="client admin")
        assert login(remote, token=t["access_token"]).status_code == 303
        assert self._signed_in(remote)
        service.revoke_grant(t["grant_id"])
        assert not self._signed_in(remote)
        d = start(remote)
        r = remote.post("/oauth/device/decision", data={"user_code": d["user_code"], "action": "approve"},
                        headers={"Origin": "http://testserver"})
        assert r.status_code == 401

    def test_hub_secret_rotation_kills_sessions(self, remote):
        login(remote)
        assert self._signed_in(remote)
        tokens.rotate_secret()
        assert not self._signed_in(remote)

    def test_iris_token_rotation_kills_legacy_sessions(self, remote, monkeypatch):
        login(remote)
        assert self._signed_in(remote)
        monkeypatch.setenv("IRIS_TOKEN", "another-token-0123456789abcdef0123456789")
        assert not self._signed_in(remote)

    def test_session_is_short_lived_and_bound(self):
        assert tokens.SESSION_TTL <= 900
        p = tokens.verify_session(tokens.make_session("u", "g1", None))
        assert p["g"] == "g1"
        assert not __import__("hub.oauth.routes", fromlist=["x"])._session_source_valid({"u": "u"})


# --- events / Command Center card ------------------------------------------------------------

class TestCommandCenterChannel:
    def test_request_publishes_card_event(self, remote):
        from hub import events
        sub = events.subscribe(["oauth"])
        try:
            d = start(remote, name="Garage PC")
            topic, payload = sub.queue.get_nowait()
            assert topic == "oauth" and payload["type"] == "device_request"
            assert payload["request"]["user_code"] == d["user_code"] and payload["request"]["device_name"] == "Garage PC"
            approve(remote, d["user_code"])
            assert sub.queue.get_nowait()[1] == {"type": "device_request_resolved", "user_code": d["user_code"],
                                                 "status": "approved"}
        finally:
            events.unsubscribe(sub)

    def test_decision_over_ws_is_admin_only(self, remote, clock):
        admin = pair(remote, clock, scope="client admin", name="Admin")
        plain = pair(remote, clock, scope="client", name="Plain")
        d = start(remote, name="New thing")
        with remote.websocket_connect("/ws", headers=bearer(plain["access_token"])) as ws:
            ws.send_json({"type": "oauth_decision", "user_code": d["user_code"], "approve": True})
            assert ws.receive_json()["type"] == "error"
        assert service.list_pending()[0]["user_code"] == d["user_code"]
        with remote.websocket_connect("/ws", headers=bearer(admin["access_token"])) as ws:
            ws.send_json({"type": "oauth_decision", "user_code": d["user_code"], "approve": True})
            ws.send_json({"type": "oauth_decision", "user_code": "BCDF-GHJK", "approve": True})  # sentinel
            assert ws.receive_json()["type"] == "error"     # replies are in order: the first one succeeded
        assert service.list_pending() == []
        assert poll(remote, d["device_code"], clock_ref=clock).status_code == 200

    def test_oauth_topic_subscription_is_admin_only(self):
        import asyncio
        from types import SimpleNamespace
        from hub import server

        class FakeWS:
            def __init__(self, scopes):
                self.state = SimpleNamespace(principal=api_auth.Principal("u", "owner", frozenset(scopes), "oauth", "g"))
                self.sent = []

            async def send_json(self, m):
                self.sent.append(m)

        async def run(scopes):
            ws, st = FakeWS(scopes), {}
            await server._handle_agent_message(ws, {"type": "subscribe", "topics": ["oauth"]}, st)
            await server._cleanup_agent_state(ws, st)
            return ws.sent
        assert asyncio.run(run({"client"})) == []
        assert asyncio.run(run({"client", "admin"}))[0]["type"] == "device_requests"


# --- storage / migrations / owner ---------------------------------------------------------------

class TestStorage:
    def test_schema_version_and_idempotent_migration(self):
        with store.db() as conn:
            assert conn.execute("SELECT value FROM oauth_meta WHERE key='schema_version'").fetchone()[0] == str(len(store.MIGRATIONS))
        store.reset_cache()
        with store.db() as conn:
            store._apply_migrations(conn)
            tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert {"oauth_users", "oauth_grants", "oauth_refresh_tokens", "oauth_device_codes"} <= tables

    def test_owner_created_implicitly_once(self):
        a = store.get_owner_id()
        assert store.get_owner_id() == a
        with store.db() as conn:
            rows = conn.execute("SELECT role FROM oauth_users").fetchall()
        assert [r[0] for r in rows] == ["owner"]

    def test_grant_belongs_to_owner_user(self, remote, clock):
        t = pair(remote, clock)
        g = remote.get("/api/oauth/grants", headers=LEGACY).json()["grants"][0]
        assert g["user_id"] == store.get_owner_id() and g["kind"] == "client" and g["created"]

    def test_last_seen_updates(self, remote, clock):
        t = pair(remote, clock)
        clock[0] += 120
        remote.get("/api/facts", headers=bearer(t["access_token"]))
        g = remote.get("/api/oauth/grants", headers=LEGACY).json()["grants"][0]
        assert g["last_seen"] == clock[0]


# --- CLI and doctor --------------------------------------------------------------------------------

class TestCliAndDoctor:
    def test_cli_list_revoke_reset(self, remote, clock, capsys):
        from hub.oauth import cli
        a = pair(remote, clock, name="Alpha")
        pair(remote, clock, kind="agent", name="Beta")
        assert cli.main(["list"]) == 0
        out = capsys.readouterr().out
        assert "Alpha" in out and "Beta" in out
        assert cli.main(["revoke", a["grant_id"][:8]]) == 0
        assert remote.get("/api/facts", headers=bearer(a["access_token"])).status_code == 401
        assert cli.main(["status"]) == 0
        assert TOKEN not in capsys.readouterr().out
        assert cli.main(["reset-owner", "--yes"]) == 0
        assert service.count_active_grants() == 0

    def test_cli_reset_owner_kills_everything_and_owner_can_still_bootstrap(self, remote, clock):
        from hub.oauth import cli
        t = pair(remote, clock, scope="client admin")
        cli.main(["reset-owner", "--yes"])
        assert remote.get("/api/facts", headers=bearer(t["access_token"])).status_code == 401
        assert remote.post("/oauth/token", data={"grant_type": "refresh_token",
                                                 "refresh_token": t["refresh_token"]}).status_code == 400
        d = start(remote)                                   # legacy token can approve a fresh device
        assert approve(remote, d["user_code"]).status_code == 200

    def test_cli_works_without_hub_running(self, capsys):
        from hub.oauth import cli
        assert cli.main(["list", "--all"]) == 0          # no app, no uvicorn: just SQLite + the secret file

    def test_doctor_reports_mode_grants_and_legacy_warning(self, remote, clock, tmp_path):
        from hub import doctor
        pair(remote, clock)
        root = tmp_path / "repo"
        (root / "hub").mkdir(parents=True)
        db = root / "hub" / "iris.db"
        db.write_bytes(memory._db_path().read_bytes())
        checks = {c.name: c for c in doctor.check_oauth(root, {"IRIS_TOKEN": TOKEN, "HUB_HOST": "0.0.0.0"})}
        assert "hybrid" in checks["Auth mode"].detail
        assert "1 active" in checks["Paired devices"].detail
        assert checks["Legacy token"].status == doctor.WARN
        only = {c.name: c for c in doctor.check_oauth(root, {"IRIS_TOKEN": TOKEN, "IRIS_AUTH_MODE": "oauth_only"})}
        assert "Legacy token" not in only and only["Auth mode"].status == doctor.PASS

    def test_doctor_flags_weak_secret(self, tmp_path):
        from hub import doctor
        root = tmp_path / "repo"
        (root / "hub").mkdir(parents=True)
        (root / "hub" / "iris.db").write_bytes(b"")
        (root / "hub" / "iris.db.oauth_secret").write_text("tiny")
        checks = {c.name: c for c in doctor.check_oauth(root, {})}
        assert checks["OAuth secret"].status == doctor.FAIL

    def test_doctor_missing_secret_is_not_an_error(self, tmp_path):
        from hub import doctor
        root = tmp_path / "repo"
        (root / "hub").mkdir(parents=True)
        checks = {c.name: c for c in doctor.check_oauth(root, {})}
        assert checks["OAuth secret"].status == doctor.INFO


@contextlib.contextmanager
def _noop():
    yield
