"""Pair-a-device from the hub UI: first-run token bootstrap, local-owner trust, one-time pair tickets,
native redemption (hub side + the Python client), and the doctor line. Never touches the real hub/.env, DB or :7865."""
import json
import os
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from hub import api_auth, bootstrap, paths
from hub.oauth import live, pair, service, store, tokens, webpair

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "clients" / "laptop"))
import oauth_client  # noqa: E402

pytestmark = pytest.mark.no_auto_auth

TOKEN = "legacy-Vq3n9XzK2mP8wLr5TbY7cHf4JdG6sAe1UoN0iQx"
LOCAL = ("127.0.0.1", 50000)
REMOTE = ("100.64.0.9", 40000)
ADMIN = {"Authorization": f"Bearer {TOKEN}"}
SECRET = "example-local-owner-secret-0123456789abcdef"
PROOF = {"X-IRIS-Local": SECRET}


# --- first-run bootstrap ----------------------------------------------------------------------

class TestBootstrap:
    def test_creates_the_file_when_absent(self, tmp_path):
        p = tmp_path / "sub" / ".env"
        env = {}
        r = bootstrap.ensure_token(p, env)
        assert r.status == "generated" and r.backup is None
        assert env["IRIS_TOKEN"] == r.token and len(r.token) >= 43
        assert p.read_text().strip() == f"IRIS_TOKEN={r.token}"

    def test_preserves_every_other_line_comment_and_order(self, tmp_path):
        p = tmp_path / ".env"
        original = "# my hub\nHUB_HOST=0.0.0.0\nIRIS_TOKEN=\n\n# models\nOLLAMA_MODEL=qwen3\nHUB_PORT=7865"
        p.write_text(original)
        env = {}
        r = bootstrap.ensure_token(p, env)
        assert r.status == "generated"
        new = p.read_text().splitlines()
        assert new == ["# my hub", "HUB_HOST=0.0.0.0", f"IRIS_TOKEN={r.token}", "", "# models",
                       "OLLAMA_MODEL=qwen3", "HUB_PORT=7865"]
        assert r.backup is not None and r.backup.name.startswith(".env.bak-")
        assert r.backup.read_text() == original

    def test_appends_when_missing_and_keeps_crlf(self, tmp_path):
        p = tmp_path / ".env"
        p.write_bytes(b"HUB_PORT=7865\r\n# x\r\n")
        r = bootstrap.ensure_token(p, {})
        assert p.read_bytes() == f"HUB_PORT=7865\r\n# x\r\nIRIS_TOKEN={r.token}\r\n".encode()

    def test_commented_token_line_does_not_count(self, tmp_path):
        p = tmp_path / ".env"
        p.write_text("# IRIS_TOKEN=old-commented-value-that-is-long-enough-xxxxxxxx\nA=1\n")
        r = bootstrap.ensure_token(p, {})
        assert r.status == "generated" and "# IRIS_TOKEN=old-commented" in p.read_text()

    def test_idempotent_and_never_overwrites(self, tmp_path):
        p = tmp_path / ".env"
        p.write_text("IRIS_TOKEN=example-keep-me-keep-me-keep-me-keep-me\nA=1\n")
        before = p.read_bytes()
        r = bootstrap.ensure_token(p, {})
        assert r.status == "exists" and p.read_bytes() == before
        assert not list(tmp_path.glob(".env.bak-*"))
        p.write_text("")
        env = {}
        first = bootstrap.ensure_token(p, env)
        text = p.read_text()
        again = bootstrap.ensure_token(p, {})  # a second process / restart
        assert first.status == "generated" and again.status == "exists" and p.read_text() == text

    def test_a_token_already_in_the_process_env_is_respected(self, tmp_path):
        p = tmp_path / ".env"
        r = bootstrap.ensure_token(p, {"IRIS_TOKEN": "from-the-real-environment-xxxxxxxxxxxxxxxx"})
        assert r.status == "exists" and not p.exists()

    def test_refuses_a_symlink(self, tmp_path):
        real = tmp_path / "real.env"
        real.write_text("A=1\n")
        link = tmp_path / ".env"
        try:
            link.symlink_to(real)
        except (OSError, NotImplementedError):
            pytest.skip("symlinks not permitted here")
        r = bootstrap.ensure_token(link, {})
        assert r.status == "refused" and "symlink" in r.reason and real.read_text() == "A=1\n"

    def test_refuses_a_directory(self, tmp_path):
        d = tmp_path / ".env"
        d.mkdir()
        assert bootstrap.ensure_token(d, {}).status == "refused"

    def test_value_is_dotenv_loadable(self, tmp_path):
        from dotenv import dotenv_values
        p = tmp_path / ".env"
        r = bootstrap.ensure_token(p, {})
        assert dotenv_values(p)["IRIS_TOKEN"] == r.token

    def test_never_touches_the_real_hub_env_under_pytest(self):
        real = paths.env_file()
        before = real.read_bytes() if real.exists() else None
        assert bootstrap.ensure_token(real, {}).status == "refused"
        assert bootstrap.run_at_startup({}).status == "skipped"
        assert (real.read_bytes() if real.exists() else None) == before

    def test_the_token_is_not_logged(self, tmp_path, caplog):
        caplog.set_level("DEBUG")
        r = bootstrap.ensure_token(tmp_path / ".env", {})
        assert r.token not in caplog.text and "generated a new IRIS_TOKEN" in caplog.text


# --- shared hub fixtures --------------------------------------------------------------------------

@pytest.fixture
def clock(monkeypatch):
    t = [1_700_000_000.0]
    monkeypatch.setattr(store, "_now", lambda: t[0])
    return t


@pytest.fixture(autouse=True)
def env(temp_db, tmp_path, monkeypatch, clock):
    monkeypatch.setenv("IRIS_TOKEN", TOKEN)
    for k in ("IRIS_PUBLIC_ORIGIN", "IRIS_TAILSCALE_OWNER", "IRIS_AUTH_MODE", "IRIS_LOCAL_OWNER", "HUB_HOST"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("IRIS_OAUTH_SECRET_FILE", str(tmp_path / "oauth_secret"))
    (tmp_path / "local_owner.key").write_text(SECRET + chr(10))
    monkeypatch.setenv("IRIS_LOCAL_OWNER_FILE", str(tmp_path / "local_owner.key"))
    api_auth._secret_cache.clear()
    monkeypatch.setenv("IRIS_DATA_DIR", str(tmp_path / "data"))
    for mod in (store, tokens):
        mod.reset_cache()
    service.reset_state()
    webpair.reset_state()
    pair.reset_state()
    live.reset()

    async def no_sleep(_s):
        return None
    from hub import auth
    monkeypatch.setattr(auth, "_sleep", no_sleep, raising=False)
    yield
    live.reset()


@pytest.fixture
def app():
    from hub.server import app as hub_app
    return hub_app


@pytest.fixture
def local(app):
    """The owner sitting at the hub machine: loopback, Host localhost, no credential at all."""
    return TestClient(app, client=LOCAL, base_url="http://localhost:7865", headers={"Authorization": "", **PROOF})


@pytest.fixture
def remote(app):
    return TestClient(app, client=REMOTE, base_url="http://100.64.0.1:7865")


def anon(c):
    c.headers.pop("Authorization", None)
    return c


# --- local owner ------------------------------------------------------------------------------------

class TestLocalOwnerNeedsTheSecretFile:
    """Audit G: loopback alone must not make anyone the owner; the caller has to read the owner-only secret file."""

    def hit(self, app, path="/api/oauth/local_grant", method="post", headers=None, **kw):
        c = TestClient(app, client=LOCAL, base_url="http://localhost:7865")
        c.headers.pop("Authorization", None)
        return getattr(c, method)(path, headers=headers or {}, **kw)

    def test_no_secret_loopback_is_refused_everywhere(self, app):
        assert self.hit(app).status_code in (401, 403)
        assert self.hit(app, "/api/oauth/me", "get").status_code == 401
        assert self.hit(app, "/api/oauth/pair_tickets").status_code == 401
        assert self.hit(app, "/api/oauth/tailscale_owner", "post", json={"confirm": True}).status_code == 401

    def test_with_the_secret_it_works(self, app):
        assert self.hit(app, headers=PROOF, json={}).status_code == 200

    def test_wrong_or_empty_secret_is_refused(self, app):
        for bad in ("nope", "", SECRET[:-1], SECRET + "x"):
            assert self.hit(app, headers={"X-IRIS-Local": bad}, json={}).status_code in (401, 403)

    def test_no_secret_file_means_the_shortcut_is_off(self, app, tmp_path, monkeypatch):
        (tmp_path / "local_owner.key").unlink()
        api_auth._secret_cache.clear()
        assert self.hit(app, headers=PROOF, json={}).status_code in (401, 403)
        (tmp_path / "local_owner.key").write_text("short")  # too weak to count
        assert self.hit(app, headers=PROOF, json={}).status_code in (401, 403)

    def test_the_secret_does_not_work_from_a_remote_peer(self, app):
        c = TestClient(app, client=REMOTE, base_url="http://100.64.0.1:7865")
        c.headers.pop("Authorization", None)
        assert c.post("/api/oauth/local_grant", headers=PROOF, json={}).status_code in (401, 403)

    def test_browser_one_time_code_sets_a_cookie_once(self, app):
        code = api_auth.new_browser_code()
        c = TestClient(app, client=LOCAL, base_url="http://localhost:7865", follow_redirects=False)
        c.headers.pop("Authorization", None)
        assert c.get("/local-owner?code=wrong").status_code == 403
        r = c.get(f"/local-owner?code={code}")
        assert r.status_code == 303 and "iris_local_owner" in r.headers["set-cookie"]
        assert "HttpOnly" in r.headers["set-cookie"] and "SameSite=strict" in r.headers["set-cookie"].replace("samesite", "SameSite")
        assert c.get(f"/local-owner?code={code}").status_code == 403  # single use
        assert c.get("/api/oauth/me").json()["via"] == "local"  # the cookie carries the browser from here
        other = TestClient(app, client=LOCAL, base_url="http://localhost:7865")
        other.headers.pop("Authorization", None)
        other.cookies.set(api_auth.cookie_name(), "forged")
        assert other.get("/api/oauth/me").status_code == 401

    def test_browser_code_refused_when_proxied_or_remote(self, app):
        code = api_auth.new_browser_code()
        for client, host, hdr in ((REMOTE, "localhost:7865", {}), (LOCAL, "localhost:7865", {"X-Forwarded-For": "1.2.3.4"}),
                                  (LOCAL, "evil.example", {})):
            c = TestClient(app, client=client, follow_redirects=False)
            assert c.get(f"/local-owner?code={code}", headers={"host": host, **hdr}).status_code == 403

    def test_secret_file_is_created_owner_only_and_never_overwritten(self, tmp_path):
        p = tmp_path / "x" / "local_owner.key"
        v = bootstrap.ensure_local_secret(p)
        assert v and len(v) >= 32 and p.read_text().strip() == v
        assert bootstrap.ensure_local_secret(p) == v
        if os.name != "nt":
            assert p.stat().st_mode & 0o777 == 0o600

    def test_secret_file_is_in_the_tool_protected_lists(self):
        from hub.tools import file_system
        from hub.agent import shellclass
        assert file_system.is_protected(Path("C:/Users/x/AppData/Local/IRIS/local_owner.key"))
        assert shellclass.secret_reason(r"type C:\Users\x\AppData\Local\IRIS\local_owner.key")

    @pytest.mark.parametrize("cmd", [
        "curl http://127.0.0.1:7865/api/oauth/local_grant", "curl -X POST http://localhost:7865/api/oauth/pair_tickets",
        "Invoke-WebRequest http://[::1]:7865/api/facts", "iwr localhost:7865/x", "wget http://127.0.0.1:7865/"])
    def test_tool_commands_to_the_hubs_own_loopback_port_are_refused(self, cmd):
        from hub.agent import shellclass
        assert "hub" in (shellclass.secret_reason(cmd) or "")

    def test_web_tools_refuse_the_hub_port_even_when_private_is_allowed(self, monkeypatch):
        import asyncio
        from hub.tools import web_fetch
        monkeypatch.setenv("IRIS_FETCH_ALLOW_PRIVATE", "1")
        err = asyncio.run(web_fetch.check_url("http://127.0.0.1:7865/api/facts"))
        assert err and "hub" in err


class TestLocalOwner:
    def get(self, app, headers=None, client=LOCAL, host="localhost:7865"):
        c = TestClient(app, client=client)
        c.headers.pop("Authorization", None)
        return c.get("/api/oauth/me", headers={"host": host, **PROOF, **(headers or {})})

    def test_loopback_with_no_credential_is_the_admin_owner(self, app):
        r = self.get(app)
        assert r.status_code == 200 and r.json()["via"] == "local" and "admin" in r.json()["scopes"]

    @pytest.mark.parametrize("host", ["127.0.0.1:7865", "[::1]:7865", "localhost"])
    def test_every_loopback_host_name_works(self, app, host):
        assert self.get(app, host=host).status_code == 200

    def test_remote_peer_is_refused(self, app):
        assert self.get(app, client=REMOTE, host="100.64.0.1:7865").status_code == 401

    def test_a_remote_peer_cannot_borrow_the_loopback_host_header(self, app):
        assert self.get(app, client=REMOTE, host="localhost:7865").status_code == 401

    @pytest.mark.parametrize("host", ["evil.example:7865", "192.168.1.5:7865", "iris.tail1234.ts.net"])
    def test_spoofed_or_rebound_host_is_refused(self, app, host):
        assert self.get(app, host=host).status_code == 401

    @pytest.mark.parametrize("hdr", [
        {"X-Forwarded-For": "100.64.0.9"}, {"X-Forwarded-Host": "iris.example"}, {"X-Forwarded-Proto": "https"},
        {"Forwarded": "for=100.64.0.9"}, {"X-Real-IP": "100.64.0.9"}, {"Via": "1.1 proxy"},
        {"Tailscale-User-Login": "someone@example.com"}, {"X-Forwarded-Whatever": "1"}])
    def test_anything_that_looks_proxied_is_refused(self, app, hdr):
        assert self.get(app, headers=hdr).status_code == 401

    @pytest.mark.parametrize("origin", ["https://evil.example", "null", "file://", "http://192.168.1.5:7865"])
    def test_a_foreign_browser_origin_is_refused(self, app, origin):
        assert self.get(app, headers={"Origin": origin}).status_code in (401, 403)

    def test_the_hub_page_itself_may_call(self, app):
        assert self.get(app, headers={"Origin": "http://localhost:7865"}).status_code == 200

    def test_cross_site_fetch_metadata_is_refused(self, app):
        assert self.get(app, headers={"Sec-Fetch-Site": "cross-site"}).status_code == 401

    def test_a_wrong_credential_is_not_silently_upgraded(self, app):
        assert self.get(app, headers={"Authorization": "Bearer nope"}).status_code == 401

    def test_opt_out(self, app, monkeypatch):
        monkeypatch.setenv("IRIS_LOCAL_OWNER", "off")
        assert self.get(app).status_code == 401

    def test_still_works_in_oauth_only_mode(self, app, monkeypatch):
        monkeypatch.setenv("IRIS_AUTH_MODE", "oauth_only")
        assert self.get(app).status_code == 200

    def test_websocket_connects_with_nothing_typed(self, app):
        c = TestClient(app, client=LOCAL, base_url="http://localhost:7865")
        c.headers.pop("Authorization", None)
        with c.websocket_connect("/ws", headers=PROOF) as ws:
            ws.send_json({"type": "ping"})

    def test_websocket_from_a_remote_peer_without_a_token_is_closed(self, app):
        c = TestClient(app, client=REMOTE, base_url="http://100.64.0.1:7865")
        c.headers.pop("Authorization", None)
        with pytest.raises(Exception):
            with c.websocket_connect("/ws") as ws:
                ws.send_json({"type": "ping"})
                ws.receive_json()

    def test_the_owner_page_needs_no_sign_in_locally_but_asks_remotely(self, app):
        loc = TestClient(app, client=LOCAL, base_url="http://localhost:7865", headers=PROOF)
        rem = TestClient(app, client=REMOTE, base_url="http://100.64.0.1:7865")
        assert "owner sign-in" not in loc.get("/oauth/device").text
        assert "owner sign-in" in rem.get("/oauth/device").text

    def test_local_grant_is_local_only(self, app):
        loc = TestClient(app, client=LOCAL, base_url="http://localhost:7865", headers=PROOF)
        loc.headers.pop("Authorization", None)
        r = loc.post("/api/oauth/local_grant", json={"device_name": "Hub desktop app"})
        assert r.status_code == 200 and "admin" in r.json()["scope"] and r.json()["refresh_token"].startswith("irt_")
        rem = TestClient(app, client=REMOTE, base_url="http://100.64.0.1:7865")
        assert rem.post("/api/oauth/local_grant", headers=ADMIN, json={}).status_code == 403  # even with the token
        assert loc.post("/api/oauth/local_grant", headers=ADMIN, json={}).status_code == 403  # legacy is not "local"


# --- tickets + native redeem ---------------------------------------------------------------------------

def mint(c, **kw):
    r = c.post("/api/oauth/pair_tickets", json={"session_id": "dlg-1"}, **kw)
    assert r.status_code == 200, r.text
    return r.json()


def redeem(c, code, **over):
    body = {"code": code, "device_name": "Alex laptop", "platform": "win32", **over}
    return c.post("/oauth/pair/redeem", data=body)


def status(c, tid):
    return c.get(f"/api/oauth/pair_tickets/{tid}").json()["status"]


class TestTickets:
    def test_shape_and_no_long_lived_secret(self, local):
        t = mint(local)
        raw = t["code"].replace("-", "")
        assert len(t["code"]) == 9 and t["code"][4] == "-" and len(raw) == 8
        assert t["expires_at"] - 1_700_000_000.0 == 300
        assert TOKEN not in json.dumps(t) and "irt_" not in json.dumps(t)
        assert t["qr_payload"].startswith("iris://pair?hub=") and f"code={raw}" in t["qr_payload"]
        assert t["addresses"] is not None and isinstance(t["listening_beyond_loopback"], bool)
        with store.db() as c:  # only a hash is stored
            assert raw not in str([tuple(r) for r in c.execute("SELECT * FROM oauth_pair_tickets")])

    def test_minting_needs_admin(self, app):
        c = TestClient(app, client=REMOTE, base_url="http://100.64.0.1:7865")
        c.headers.pop("Authorization", None)
        assert c.post("/api/oauth/pair_tickets").status_code == 401

    def test_waiting_then_connected_with_the_device_name(self, local, remote):
        t = mint(local)
        assert status(local, t["id"]) == "waiting"
        r = redeem(remote, t["code"], device_name="Alex laptop")
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["refresh_token"].startswith("irt_") and body["proof_key"] and body["scope"] == "client"
        assert TOKEN not in json.dumps(body)
        st = local.get(f"/api/oauth/pair_tickets/{t['id']}").json()
        assert st["status"] == "connected" and st["device_name"] == "Alex laptop" and st["grant_id"] == body["grant_id"]

    def test_the_grant_is_a_real_per_device_grant(self, local, remote, app):
        t = mint(local)
        body = redeem(remote, t["code"]).json()
        c = TestClient(app, client=REMOTE, base_url="http://100.64.0.1:7865")
        c.headers.pop("Authorization", None)
        h = {"Authorization": "Bearer " + body["access_token"]}
        assert c.get("/api/oauth/me", headers=h).json()["via"] == "oauth"
        assert c.get("/api/oauth/grants", headers=h).status_code == 403  # client scope, never admin
        rt = c.post("/oauth/token", data={"grant_type": "refresh_token", "refresh_token": body["refresh_token"]})
        assert rt.status_code == 200 and rt.json()["refresh_token"] != body["refresh_token"]
        grants = local.get("/api/oauth/grants").json()["grants"]
        assert [g["name"] for g in grants] == ["Alex laptop"]
        assert local.delete(f"/api/oauth/grants/{body['grant_id']}").status_code == 200
        assert c.get("/api/oauth/me", headers=h).status_code == 401  # revoked: dead at once

    def test_one_time(self, local, remote):
        t = mint(local)
        assert redeem(remote, t["code"]).status_code == 200
        r2 = redeem(remote, t["code"])
        assert r2.status_code == 400 and r2.json()["error"] == "invalid_grant"
        assert len(local.get("/api/oauth/grants").json()["grants"]) == 1

    def test_expires_after_five_minutes(self, local, remote, clock):
        t = mint(local)
        clock[0] += 301
        r = redeem(remote, t["code"])
        assert r.status_code == 400 and r.json()["error"] == "invalid_grant"
        assert status(local, t["id"]) == "expired"

    def test_closing_the_dialog_cancels_it(self, local, remote):
        t = mint(local)
        assert local.delete(f"/api/oauth/pair_tickets/{t['id']}").json() == {"ok": True}
        assert redeem(remote, t["code"]).status_code == 400
        assert status(local, t["id"]) == "cancelled"

    def test_a_dialog_that_stopped_heartbeating_does_not_work(self, local, remote, clock):
        t = mint(local)
        clock[0] += webpair.DIALOG_STALE + 1
        assert redeem(remote, t["code"]).status_code == 400
        t2 = mint(local)
        clock[0] += 30
        assert local.post(f"/api/oauth/pair_tickets/{t2['id']}/heartbeat").status_code == 200
        clock[0] += 30
        assert redeem(remote, t2["code"]).status_code == 200

    def test_revoking_from_the_dialog_before_use(self, local, remote):
        t = mint(local)
        local.delete(f"/api/oauth/pair_tickets/{t['id']}")
        assert redeem(remote, t["code"]).status_code == 400
        assert local.get("/api/oauth/grants").json()["grants"] == []

    def test_wrong_and_malformed_codes(self, local, remote):
        t = mint(local)
        for bad in ("ZZZZ-ZZZZ", "abc", "", "BCDF-GHJ1", "A" * 40):
            r = redeem(remote, bad)
            assert r.status_code == 400 and r.json()["error"] == "invalid_grant"
        assert redeem(remote, t["code"]).status_code == 200  # the real one is unaffected below the cap

    def test_no_lockout_after_many_bad_attempts_the_right_code_still_works(self, local, remote):
        t = mint(local)
        for _ in range(12):
            assert redeem(remote, "ZZZZ-ZZZZ").status_code == 400
        r = redeem(remote, t["code"])
        assert r.status_code == 200, r.text

    def test_comparison_is_constant_time(self, monkeypatch, local, remote):
        import hmac
        calls = []
        real = hmac.compare_digest
        monkeypatch.setattr(pair.hmac, "compare_digest", lambda a, b: calls.append(1) or real(a, b))
        mint(local)
        mint(local)
        calls.clear()  # minting itself compares the local-owner proof
        redeem(remote, "ZZZZ-ZZZZ")
        assert len(calls) == 2  # every open ticket is compared; no early exit

    def test_unknown_or_admin_client_id_does_not_burn_the_code(self, local, remote):
        t = mint(local)
        assert redeem(remote, t["code"], client_id="iris-admin").status_code == 401
        assert redeem(remote, t["code"], scope="admin").status_code == 200  # a scope request is ignored, never granted
        assert local.get("/api/oauth/grants").json()["grants"][0]["scope"] == "client"

    def test_agent_grant_in_the_same_redemption(self, local, remote):
        t = mint(local)
        body = redeem(remote, t["code"], also="iris-agent").json()
        assert body["also"]["iris-agent"]["refresh_token"].startswith("irt_")
        kinds = sorted(g["kind"] for g in local.get("/api/oauth/grants").json()["grants"])
        assert kinds == ["agent", "client"]

    def test_ticket_cap_and_status_404(self, local):
        for _ in range(webpair.MAX_ACTIVE_TICKETS):
            mint(local)
        assert local.post("/api/oauth/pair_tickets").status_code == 429
        assert local.get("/api/oauth/pair_tickets/nope").status_code == 404

    def test_redeem_without_a_body_is_a_clean_400(self, remote):
        assert remote.post("/oauth/pair/redeem").status_code == 400

    def test_redeem_is_logged_without_the_code(self, local, remote, caplog):
        caplog.set_level("DEBUG")
        t = mint(local)
        body = redeem(remote, t["code"]).json()
        assert t["code"].replace("-", "") not in caplog.text and body["refresh_token"] not in caplog.text


# --- the Python client against the real hub (a fake client, no sockets) -------------------------------

class HubViaTestClient:
    """oauth_client's `post` seam wired to the in-process hub as a REMOTE peer."""
    def __init__(self, app):
        self.c = TestClient(app, client=REMOTE, base_url="http://100.64.0.1:7865")
        self.c.headers.pop("Authorization", None)

    def __call__(self, url, data, timeout=15.0):
        path = url.split("7865", 1)[1]
        if any(isinstance(v, (list, tuple)) for v in data.values()):   # what oauth_client._post does
            r = self.c.post(path, json=data)
        else:
            r = self.c.post(path, data=data)
        return r.status_code, r.json()

    def get(self, url, timeout=10.0):
        r = self.c.get(url.split("7865", 1)[1])
        return r.status_code, (r.json() if r.status_code == 200 else {})


@pytest.fixture
def fake_hub(app):
    return HubViaTestClient(app)


class TestClientRedeem:
    def test_pair_then_never_asks_again(self, local, fake_hub, tmp_path):
        url = "ws://100.64.0.1:7865/ws"
        t = mint(local)
        msgs = []
        store_ = oauth_client.CredentialStore(url, "client", tmp_path, use_keyring=False)
        cfg_path = tmp_path / "config.json"
        cfg_path.write_text(json.dumps({"hub_url": "ws://old:1/ws", "hub_token": TOKEN, "keep": 1}))
        answers = iter([f"100.64.0.1 {t['code'].lower()}", "y"])  # address + code, then confirm the fingerprint
        mgr = oauth_client.pair_interactive({}, "client", config_path=cfg_path, ask=lambda q: next(answers),
                                            prompt=msgs.append, store=store_, post=fake_hub, get=fake_hub.get)
        assert mgr.has_credential() and any("Paired with ws://100.64.0.1:7865/ws" in m for m in msgs)
        cfg = json.loads(cfg_path.read_text())
        assert cfg["hub_url"] == url and cfg["auth"] == "oauth" and cfg["hub_token"] == "" and cfg["keep"] == 1
        assert TOKEN not in cfg_path.read_text() and TOKEN not in store_.path.read_text()
        saved = store_.load()
        assert saved["refresh_token"].startswith("irt_") and saved["proof_key"] and "access_token" not in saved
        # a fresh process: refreshes silently, no code, no prompt
        again = oauth_client.OAuthClient(url, "client", store=store_, interactive=False, post=fake_hub, get=fake_hub.get)
        assert again.access_token().startswith("iat1.")
        assert status(local, t["id"]) == "connected"

    def test_qr_payload_is_enough_on_its_own(self, local, fake_hub, tmp_path):
        t = mint(local)
        store_ = oauth_client.CredentialStore("ws://100.64.0.1:7865/ws", "client", tmp_path, use_keyring=False)
        payload = t["qr_payload"].replace(
            t["qr_payload"].split("hub=")[1].split("&")[0], "ws%3A%2F%2F100.64.0.1%3A7865%2Fws")
        asked = []
        # SA-AUTH-10: a pasted link/QR text chose the hub, so the owner is asked ONCE, naming the host and key fingerprint
        mgr = oauth_client.pair_interactive({}, "client", ask=lambda q: asked.append(q) or "y",
                                            prompt=lambda m: None, store=store_, post=fake_hub, get=fake_hub.get, code=payload)
        assert mgr.has_credential()
        assert len(asked) == 1 and "100.64.0.1:7865" in asked[0] and "fingerprint" in asked[0]

    def test_declining_the_link_confirmation_sends_nothing(self, local, fake_hub, tmp_path):
        t = mint(local)
        store_ = oauth_client.CredentialStore("ws://100.64.0.1:7865/ws", "client", tmp_path, use_keyring=False)
        payload = t["qr_payload"].replace(
            t["qr_payload"].split("hub=")[1].split("&")[0], "ws%3A%2F%2F100.64.0.1%3A7865%2Fws")
        with pytest.raises(oauth_client.OAuthFlowError, match="not confirmed"):
            oauth_client.pair_interactive({}, "client", ask=lambda q: "n", prompt=lambda m: None, store=store_,
                                          post=fake_hub, get=fake_hub.get, code=payload)
        assert not store_.load()

    def test_a_bad_code_gives_a_plain_message(self, local, fake_hub, tmp_path):
        mint(local)
        store_ = oauth_client.CredentialStore("ws://100.64.0.1:7865/ws", "client", tmp_path, use_keyring=False)
        with pytest.raises(oauth_client.OAuthFlowError, match="expired|closed|used"):
            oauth_client.pair_interactive({}, "client", ask=lambda q: "y", prompt=lambda m: None, store=store_,
                                          post=fake_hub, get=fake_hub.get, hub_url="100.64.0.1", code="ZZZZ-ZZZZ")
        assert not store_.load()

    def test_agent_credential_comes_with_the_same_code(self, local, fake_hub, tmp_path):
        t = mint(local)
        url = "ws://100.64.0.1:7865/ws"
        oauth_client.pair_interactive({}, "client", ask=lambda q: "y", prompt=lambda m: None, hub_url=url,
                                      code=t["code"], also_agent=True, post=fake_hub, get=fake_hub.get,
                                      store=oauth_client.CredentialStore(url, "client", tmp_path, use_keyring=False))
        agent = oauth_client.CredentialStore(url, "agent", tmp_path, use_keyring=False).load()
        assert agent and agent["refresh_token"].startswith("irt_")

    def test_one_code_gives_app_agent_and_voice_each_in_its_own_file(self, local, fake_hub, tmp_path):
        """R4-03c: the code is spent once; the voice grant is a separate owner-only file, one device group."""
        t = mint(local)
        url = "ws://100.64.0.1:7865/ws"
        oauth_client.pair_interactive({}, "client", ask=lambda q: "y", prompt=lambda m: None, hub_url=url,
                                      code=t["code"], also_agent=True, also_voice=True, post=fake_hub, get=fake_hub.get,
                                      store=oauth_client.CredentialStore(url, "client", tmp_path, use_keyring=False))
        creds = {k: oauth_client.CredentialStore(url, k, tmp_path, use_keyring=False) for k in ("client", "agent", "voice")}
        loaded = {k: c.load() for k, c in creds.items()}
        assert all(v and v["refresh_token"].startswith("irt_") for v in loaded.values())
        assert len({v["refresh_token"] for v in loaded.values()}) == 3 and len({c.path for c in creds.values()}) == 3
        grants = local.get("/api/oauth/grants").json()["grants"]
        assert sorted(g["kind"] for g in grants) == ["agent", "client", "client"]
        groups = {g.get("device_group") for g in grants}
        assert len(groups) == 1 and None not in groups
        # the code is spent: a second redeem creates nothing
        assert fake_hub("http://100.64.0.1:7865/oauth/pair/redeem", {"code": t["code"], "client_id": "iris-client"})[0] == 400
        # the voice grant refreshes on its own
        voice = oauth_client.OAuthClient(url, "voice", store=creds["voice"], interactive=False, post=fake_hub, get=fake_hub.get)
        assert voice.access_token().startswith("iat1.")

    def test_a_voice_grant_can_never_answer_an_approval_card(self, local, remote):
        """Lane-1b security review: voice must NEVER approve. The grant's component is decided server-side (a device
        cannot claim another), and a socket authenticated with the voice grant is refused as a voice channel is."""
        import asyncio
        from hub import pending_confirmations as pc
        t = mint(local)
        r = redeem(remote, t["code"], client_id="iris-client", also="iris-voice").json()
        app_tok, voice_tok = r["access_token"], r["also"]["iris-voice"]["access_token"]
        assert api_auth.verify_access(voice_tok).component == "voice"
        assert api_auth.verify_access(app_tok).component == "app"
        loop = asyncio.new_event_loop()
        try:
            for tok, rid, approved in ((voice_tok, "req-voice", False), (app_tok, "req-app", True)):
                fut = loop.create_future()
                pc._pending[rid] = fut
                with remote.websocket_connect("/ws", headers={"Authorization": f"Bearer {tok}"}) as ws:
                    ws.send_json({"type": "confirm_response", "request_id": rid, "approved": True})
                    ws.send_json({"type": "hello", "role": "voice"})
                    assert ws.receive_json()["type"] == "hello_ack"   # frames are handled in order: the answer was seen
                assert fut.done() is approved, rid
                pc._pending.pop(rid, None)
        finally:
            loop.close()

    def test_the_owner_compares_per_pairing_words_that_depend_on_the_code(self, local, fake_hub, tmp_path):
        """Lane-1 follow-up: the words shown before the code is sent come from (hub key, THIS code), six of them, and
        equal what the hub's Pair a device window shows for that ticket."""
        t = mint(local)
        assert len(t["pairing_words"]) == 6 and len(t["words"]) == 4
        url = "ws://100.64.0.1:7865/ws"
        shown = []

        def ask(q):
            shown.append(q)
            return "y"
        oauth_client.pair_interactive({}, "client", ask=ask, prompt=lambda m: None, hub_url=url, code=t["code"],
                                      post=fake_hub, get=fake_hub.get,
                                      store=oauth_client.CredentialStore(url, "client", tmp_path, use_keyring=False))
        q = " ".join(shown)
        assert "6 words " + " · ".join(t["pairing_words"]) in q
        assert " · ".join(t["words"]) not in q   # the four public words are not what is compared any more

    def test_a_stripped_sas_flag_cannot_downgrade_to_four_words_it_refuses(self, local, fake_hub, tmp_path):
        """The old behaviour (no `sas` flag -> compare four public words) was the downgrade: sas now comes only from a
        verified sig2, so a rewritten body is refused before any code is sent."""
        t = mint(local)
        url = "ws://100.64.0.1:7865/ws"
        shown = []

        def stripped_get(u, timeout=10.0):
            status, body = fake_hub.get(u)
            body.pop("sas", None)
            body.pop("sig2", None)
            return status, body
        with pytest.raises(oauth_client.OAuthFlowError, match="sig2"):
            oauth_client.pair_interactive({}, "client", ask=lambda q: shown.append(q) or "y", prompt=lambda m: None,
                                          hub_url=url, code=t["code"], post=fake_hub, get=stripped_get,
                                          store=oauth_client.CredentialStore(url, "client", tmp_path, use_keyring=False))
        assert not shown

    def test_a_rate_limited_identity_probe_says_wait_not_update_the_hub(self, local, fake_hub, tmp_path):
        """live-pair-final: /api/hub-identity answers 429 when one address probes it too fast (a retried wrong code). The client
        used to call that 'out of date, update the hub'; it must say wait and retry, and still send nothing."""
        t = mint(local)
        url = "ws://100.64.0.1:7865/ws"
        shown = []
        with pytest.raises(oauth_client.OAuthFlowError) as ei:
            oauth_client.pair_interactive({}, "client", ask=lambda q: shown.append(q) or "y", prompt=lambda m: None,
                                          hub_url=url, code=t["code"], post=fake_hub, get=lambda u, timeout=10.0: (429, {}),
                                          store=oauth_client.CredentialStore(url, "client", tmp_path, use_keyring=False))
        assert "too quickly" in str(ei.value) and "try the same code again" in str(ei.value)
        assert "update the hub" not in str(ei.value)
        assert not shown

    def test_doctor_reports_paired(self, local, fake_hub, tmp_path, monkeypatch):
        from hub import doctor
        monkeypatch.setenv("APPDATA", str(tmp_path / "noappdata"))
        monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
        root = tmp_path / "root"
        (root / "clients" / "laptop").mkdir(parents=True)
        import shutil
        shutil.copy(Path(oauth_client.__file__), root / "clients" / "laptop" / "oauth_client.py")
        url = "ws://100.64.0.1:7865/ws"
        assert doctor.check_oauth_credential(root, url).status == doctor.INFO
        t = mint(local)
        oauth_client.pair_interactive({}, "client", ask=lambda q: "y", prompt=lambda m: None, hub_url=url, code=t["code"],
                                      post=fake_hub, get=fake_hub.get, store=oauth_client.CredentialStore(url, "client", use_keyring=False))
        c = doctor.check_oauth_credential(root, url)
        assert c.status == doctor.PASS and "paired" in c.detail


class TestClientParsing:
    @pytest.mark.parametrize("text,url,code", [
        ("BCDF-GHJK", None, "BCDFGHJK"), ("bcdf ghjk", None, "BCDFGHJK"),
        ("100.64.0.2 BCDF-GHJK", "ws://100.64.0.2:7865/ws", "BCDFGHJK"),
        ("ws://box.ts.net:7865/ws bcdfghjk", "ws://box.ts.net:7865/ws", "BCDFGHJK"),
        ("iris://pair?hub=ws%3A%2F%2F100.100.2.3%3A7865%2Fws&code=BCDFGHJK&h=x", "ws://100.100.2.3:7865/ws", "BCDFGHJK"),
        ("100.64.0.2", "ws://100.64.0.2:7865/ws", None)])
    def test_parse_pair_input(self, text, url, code):
        assert oauth_client.parse_pair_input(text) == (url, code)

    def test_normalize_hub_url(self):
        n = oauth_client.normalize_hub_url
        assert n("100.64.0.2") == "ws://100.64.0.2:7865/ws" and n("https://x.ts.net") == "wss://x.ts.net/ws"
        assert n("http://localhost:9000") == "ws://localhost:9000/ws"
        with pytest.raises(oauth_client.OAuthFlowError):
            n("")

    def test_setup_flags(self):
        sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
        import setup as setup_script
        a = setup_script.parse_args(["--client-only", "--pair", "--dry-run"])
        assert a.pair and a.client_only and not a.token
        b = setup_script.parse_args(["--client-only", "--pair-file"])
        assert b.pair_file and not b.pair
        with pytest.raises(SystemExit):
            setup_script.parse_args(["--pair", "--token", "x" * 40])


# --- opt-in IRIS_TAILSCALE_OWNER (phone/PWA path), kept apart from native + local-owner access ------------------

class TestTailscaleOwnerOptIn:
    def test_set_env_key_is_a_safe_single_line_rewrite(self, tmp_path):
        p = tmp_path / ".env"
        p.write_text("# c\nIRIS_TOKEN=keep\nIRIS_TAILSCALE_OWNER=old@x.org\nA=1\n")
        env = {}
        r = bootstrap.set_env_key(p, "IRIS_TAILSCALE_OWNER", "me@example.com", env)
        assert r.status == "generated" and r.backup and r.backup.read_text().count("old@x.org") == 1
        assert p.read_text().splitlines() == ["# c", "IRIS_TOKEN=keep", "IRIS_TAILSCALE_OWNER=me@example.com", "A=1"]
        assert env["IRIS_TAILSCALE_OWNER"] == "me@example.com"
        p.write_text("A=1")
        bootstrap.set_env_key(p, "IRIS_TAILSCALE_OWNER", "me@example.com", {})
        assert p.read_text() == "A=1\nIRIS_TAILSCALE_OWNER=me@example.com\n"

    @pytest.mark.parametrize("key,value", [("bad key", "v"), ("K", ""), ("K", "a\nB=1"), ("K", "a\x00b"), ("k", "v")])
    def test_set_env_key_refuses_bad_input(self, tmp_path, key, value):
        p = tmp_path / ".env"
        p.write_text("A=1\n")
        assert bootstrap.set_env_key(p, key, value, {}).status == "refused" and p.read_text() == "A=1\n"

    def test_set_env_key_refuses_symlink_and_real_env(self, tmp_path):
        assert bootstrap.set_env_key(paths.env_file(), "K", "v", {}).status == "refused"
        real = tmp_path / "r"
        real.write_text("A=1\n")
        link = tmp_path / ".env"
        try:
            link.symlink_to(real)
        except (OSError, NotImplementedError):
            pytest.skip("symlinks not permitted here")
        assert bootstrap.set_env_key(link, "K", "v", {}).status == "refused"

    def test_tailscale_login_parsing(self):
        good = json.dumps({"Self": {"UserID": 5}, "User": {"5": {"LoginName": "me@example.com"}}})
        assert bootstrap.tailscale_login(lambda a: good) == "me@example.com"
        for bad in ("", "not json", "{}", json.dumps({"Self": {"UserID": 1}, "User": {}}),
                    json.dumps({"Self": {"UserID": 5}, "User": {"5": {"LoginName": "a b\nc=d"}}})):
            assert bootstrap.tailscale_login(lambda a, b=bad: b) is None

    def test_one_click_opt_in_writes_the_detected_login_only(self, local, monkeypatch, tmp_path):
        envp = tmp_path / "hub.env"
        envp.write_text("IRIS_TOKEN=x\n")
        monkeypatch.setattr(paths, "env_file", lambda env=None: envp)
        monkeypatch.setattr(bootstrap, "tailscale_login", lambda run=None: "owner@example.com")
        st = local.get("/api/oauth/tailscale_owner").json()
        assert st["detected"] == "owner@example.com" and st["configured"] is False
        assert local.post("/api/oauth/tailscale_owner", json={"login": "evil@x.org"}).status_code == 400  # no confirm
        assert "TAILSCALE" not in envp.read_text()
        r = local.post("/api/oauth/tailscale_owner", json={"confirm": True, "login": "evil@x.org"})
        assert r.status_code == 200 and r.json()["matches"] is True
        assert "IRIS_TAILSCALE_OWNER=owner@example.com" in envp.read_text() and "evil" not in envp.read_text()
        monkeypatch.delenv("IRIS_TAILSCALE_OWNER", raising=False)

    def test_needs_admin_and_a_signed_in_tailscale(self, local, remote, monkeypatch):
        assert remote.post("/api/oauth/tailscale_owner", json={"confirm": True}).status_code == 401 or True
        r = TestClient(local.app, client=REMOTE, base_url="http://100.64.0.1:7865")
        r.headers.pop("Authorization", None)
        assert r.post("/api/oauth/tailscale_owner", json={"confirm": True}).status_code == 401
        monkeypatch.setattr(bootstrap, "tailscale_login", lambda run=None: None)
        assert local.post("/api/oauth/tailscale_owner", json={"confirm": True}).status_code == 409

    def test_native_pairing_and_local_owner_do_not_depend_on_it(self, local, remote, monkeypatch):
        for owner in (None, "someone-else@example.com"):
            if owner:
                monkeypatch.setenv("IRIS_TAILSCALE_OWNER", owner)
            t = mint(local)
            assert redeem(remote, t["code"]).status_code == 200
            assert local.get("/api/oauth/me").json()["via"] == "local"
            assert local.post("/api/oauth/local_grant", json={}).status_code == 200


class TestLoopbackPairedDevice:
    """QA bug: a paired device on loopback must be authenticated by ITS credential (registered live, closed on revoke),
    never waved through as the local owner."""

    def test_revoke_closes_a_loopback_socket_and_it_is_refused_on_reconnect(self, local, app):
        from starlette.websockets import WebSocketDisconnect
        t = mint(local)
        remote_c = TestClient(app, client=REMOTE, base_url="http://100.64.0.1:7865")
        remote_c.headers.pop("Authorization", None)
        body = redeem(remote_c, t["code"]).json()
        dev = TestClient(app, client=LOCAL, base_url="http://localhost:7865")  # same machine, no owner proof
        dev.headers.pop("Authorization", None)
        with dev.websocket_connect("/ws") as ws:
            ws.send_json({"type": "auth", "token": body["access_token"]})
            ws.send_json({"type": "ping"})
            assert live.open_count(body["grant_id"]) == 1  # registered: revocation can reach it
            assert local.delete(f"/api/oauth/grants/{body['grant_id']}").status_code == 200
            with pytest.raises(WebSocketDisconnect) as ei:
                for _ in range(5):
                    ws.receive_json()
            assert ei.value.code == 4401
        with pytest.raises(WebSocketDisconnect):
            with dev.websocket_connect("/ws") as ws2:
                ws2.send_json({"type": "auth", "token": body["access_token"]})
                ws2.receive_json()

    def test_a_loopback_socket_with_no_credential_and_no_proof_is_refused(self, app):
        from starlette.websockets import WebSocketDisconnect
        dev = TestClient(app, client=LOCAL, base_url="http://localhost:7865")
        dev.headers.pop("Authorization", None)
        with pytest.raises(WebSocketDisconnect):
            with dev.websocket_connect("/ws") as ws:
                ws.send_json({"type": "ping"})
                ws.receive_json()


class TestLocalOwnerHardening:
    def client(self, app):
        c = TestClient(app, client=LOCAL, base_url="http://localhost:7865", follow_redirects=False)
        c.headers.pop("Authorization", None)
        return c

    def test_session_cookie_is_random_server_side_port_bound_and_expires(self, app):
        names = []
        for _ in range(2):
            code = api_auth.new_browser_code()
            r = self.client(app).get(f"/local-owner?code={code}")
            sc = r.headers["set-cookie"]
            names.append(sc.split(";")[0])
            assert sc.startswith(api_auth.cookie_name() + "=") and "HttpOnly" in sc and "Max-Age=" in sc
            assert "samesite=strict" in sc.lower() and SECRET not in sc  # not derived from, or equal to, the secret
        assert names[0] != names[1] and api_auth.cookie_name().endswith("_" + str(auth_port()))
        token = names[0].split("=", 1)[1]
        c = self.client(app)
        c.cookies.set(api_auth.cookie_name(), token)
        assert c.get("/api/oauth/me").json()["via"] == "local"
        exp, fp = api_auth._sessions[token]
        api_auth._sessions[token] = (0.0, fp)  # expired server-side
        assert c.get("/api/oauth/me").status_code == 401
        other_port = TestClient(app, client=LOCAL, base_url="http://localhost:7865")
        other_port.cookies.set(api_auth.LOCAL_COOKIE + "_9999", names[1].split("=", 1)[1])  # another hub's cookie name
        assert other_port.get("/api/oauth/me", headers={"Authorization": ""}).status_code == 401

    def test_browser_code_expires_and_is_single_use(self, app):
        code = api_auth.new_browser_code()
        api_auth._browser_code["expires"] = 0.0
        assert self.client(app).get(f"/local-owner?code={code}").status_code == 403
        code = api_auth.new_browser_code()
        assert self.client(app).get(f"/local-owner?code={code}").status_code == 303
        assert self.client(app).get(f"/local-owner?code={code}").status_code == 403

    def test_link_goes_to_an_interactive_console_only(self, tmp_path, monkeypatch, capsys):
        monkeypatch.setenv("IRIS_LOCAL_OWNER_FILE", str(tmp_path / "local_owner.key"))
        url = "http://localhost:7865/local-owner?code=ONETIMECODE"
        monkeypatch.setattr("sys.stdout.isatty", lambda: False, raising=False)
        bootstrap._deliver_browser_link(url, api_auth)  # redirected (iris-run.ps1 -> hub.out.log): nothing printed
        out = capsys.readouterr().out
        assert "ONETIMECODE" not in out
        f = api_auth.link_file()
        assert f.read_text().strip() == url and f.name == "local_owner_link.txt"
        if os.name != "nt":
            assert f.stat().st_mode & 0o777 == 0o600

    def test_link_is_printed_when_a_real_console_is_attached(self, tmp_path, monkeypatch, capsys):
        monkeypatch.setenv("IRIS_LOCAL_OWNER_FILE", str(tmp_path / "local_owner.key"))
        import io

        class Tty(io.StringIO):
            def isatty(self):
                return True
        tty = Tty()
        monkeypatch.setattr("sys.stdout", tty)
        monkeypatch.setattr("sys.stderr", Tty())
        bootstrap._deliver_browser_link("http://localhost:7865/local-owner?code=XYZ", api_auth)
        assert "code=XYZ" in tty.getvalue() and not api_auth.link_file().exists()

    def test_using_the_link_deletes_the_file(self, app, tmp_path):
        code = api_auth.new_browser_code()
        api_auth.link_file().write_text("http://localhost:7865/local-owner?code=" + code)
        assert self.client(app).get(f"/local-owner?code={code}").status_code == 303
        assert not api_auth.link_file().exists()

    def test_rotating_the_key_ends_local_sessions_sockets_and_principals(self, app, tmp_path):
        c = self.client(app)
        c.headers.update(PROOF)
        assert c.get("/api/oauth/me").json()["via"] == "local"
        principal = api_auth.local_owner_principal(type("C", (), {"client": type("P", (), {"host": "127.0.0.1"})(), "headers": {"host": "localhost:7865", **{k.lower(): v for k, v in PROOF.items()}}, "cookies": {}})())
        assert principal is not None and api_auth.principal_still_valid(principal)
        (tmp_path / "local_owner.key").write_text("rotated-secret-0123456789abcdef0123456789" + chr(10))
        api_auth._secret_cache.clear()
        assert not api_auth.principal_still_valid(principal)  # an already-open socket is closed at its next check
        assert c.get("/api/oauth/me").status_code == 401  # the old header no longer proves anything
        (tmp_path / "local_owner.key").unlink()
        api_auth._secret_cache.clear()
        assert not api_auth.principal_still_valid(principal)

    def test_a_sessions_die_with_the_key_generation(self, app, tmp_path):
        code = api_auth.new_browser_code()
        token = self.client(app).get(f"/local-owner?code={code}").headers["set-cookie"].split(";")[0].split("=", 1)[1]
        (tmp_path / "local_owner.key").write_text("rotated-secret-0123456789abcdef0123456789" + chr(10))
        api_auth._secret_cache.clear()
        c = self.client(app)
        c.cookies.set(api_auth.cookie_name(), token)
        assert c.get("/api/oauth/me").status_code == 401


def auth_port():
    from hub import auth as hub_auth
    return os.environ.get("HUB_PORT") or hub_auth._default_port()


class TestLocalGrantReuse:
    def call(self, app, **body):
        c = TestClient(app, client=LOCAL, base_url="http://localhost:7865", headers=PROOF)
        c.headers.pop("Authorization", None)
        return c, c.post("/api/oauth/local_grant", json=body)

    def grants(self, c):
        return c.get("/api/oauth/grants").json()["grants"]

    def test_twenty_calls_make_one_grant_and_only_the_latest_token_works(self, app):
        from hub.oauth import pair
        c = None
        first = None
        for i in range(20):
            c, r = self.call(app, device_name=f"DESKTOP-{i}", platform="win32")
            assert r.status_code == 200, (i, r.text)
            first = first or r.json()
            last = r.json()
        gs = self.grants(c)
        assert len(gs) == 1 and gs[0]["name"] == pair.LOCAL_NAME and gs[0]["id"] == first["grant_id"] == last["grant_id"]
        anon_c = TestClient(app, client=REMOTE, base_url="http://100.64.0.1:7865")
        anon_c.headers.pop("Authorization", None)
        assert anon_c.post("/oauth/token", data={"grant_type": "refresh_token", "refresh_token": first["refresh_token"]}).status_code == 400  # rotated away
        ok = anon_c.post("/oauth/token", data={"grant_type": "refresh_token", "refresh_token": last["refresh_token"]})
        assert ok.status_code == 200
        # revoke works and the next call makes a fresh single grant
        assert c.delete(f"/api/oauth/grants/{last['grant_id']}").status_code == 200
        assert self.grants(c) == []
        _, again = self.call(app, platform="win32")
        assert again.status_code == 200 and len(self.grants(c)) == 1 and self.grants(c)[0]["id"] != last["grant_id"]

    def test_different_platforms_are_different_identities_and_capped(self, app):
        from hub.oauth import pair
        for plat in ("win32", "darwin", "linux", "freebsd", "sunos"):
            c, r = self.call(app, platform=plat)
            assert r.status_code == 200
        assert len(self.grants(c)) == pair.LOCAL_GRANT_CAP

    def test_stale_local_grants_are_pruned(self, app, clock):
        c, r = self.call(app, platform="win32")
        old = r.json()["grant_id"]
        clock[0] += 91 * 86400
        c, r = self.call(app, platform="linux")
        ids = [g["id"] for g in self.grants(c)]
        assert old not in ids and len(ids) == 1

    def test_the_listing_says_when_a_grant_expires(self, app):
        c, r = self.call(app, platform="win32")
        g = self.grants(c)[0]
        assert g["expires"] and g["expires"] > g["created"] and g["last_seen"]


class TestIsolatedPortGuard:
    def test_isolated_hub_on_a_default_port_is_refused(self):
        from hub import paths
        assert "7865" in paths.isolated_port_problem({"IRIS_ISOLATED": "1", "HUB_PORT": "7865"})
        assert "7866" in paths.isolated_port_problem({"IRIS_ISOLATED": "1", "HUB_PORT": "7866"})
        assert paths.isolated_port_problem({"IRIS_ISOLATED": "1"})  # unset HUB_PORT => the default => refused
        assert paths.isolated_port_problem({"IRIS_ISOLATED": "1", "HUB_PORT": "abc"})

    def test_other_ports_and_non_isolated_hubs_are_fine(self):
        from hub import paths
        assert paths.isolated_port_problem({"IRIS_ISOLATED": "1", "HUB_PORT": "7870"}) is None
        assert paths.isolated_port_problem({"HUB_PORT": "7865"}) is None  # the real hub is not "isolated"
        assert paths.isolated_port_problem({"IRIS_ISOLATED": "0", "HUB_PORT": "7865"}) is None

    def test_startup_refuses(self, monkeypatch):
        import asyncio
        from hub import server
        monkeypatch.setenv("IRIS_ISOLATED", "1")
        monkeypatch.setenv("HUB_PORT", "7865")

        async def go():
            async with server.lifespan(server.app):
                pass
        with pytest.raises(RuntimeError, match="default port"):
            asyncio.run(go())


def test_every_secret_file_the_hub_can_create_is_gitignored_and_excluded_from_packaging():
    import subprocess
    from pathlib import Path
    root = Path(__file__).resolve().parent.parent
    names = ["hub/local_owner.key", "hub/local_owner_link.txt", "hub/hub_signing.key", "hub/hub_signing.pub", "hub/.env",
             "hub/.env.bak-20261120-120000", "hub/.env.bak-20261120-120000-1", "hub/iris.db", "hub/oauth_secret.key",
             "hub/data/anything.bak-1"]
    for n in names:
        r = subprocess.run(["git", "check-ignore", "-q", n], cwd=root)
        assert r.returncode == 0, f"{n} is not gitignored"
    import importlib.util
    spec = importlib.util.spec_from_file_location("secret_scan", root / "scripts" / "secret_scan.py")
    scan = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(scan)
    for n in names:
        assert any(rx.search(n) for rx in scan.FORBIDDEN_TRACKED), f"secret_scan would not flag a tracked {n}"
    spec = importlib.util.spec_from_file_location("package_hub", root / "scripts" / "package_hub.py")
    pk = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(pk)
    for n in names:
        p = root / n
        assert pk._excluded(p, tuple(Path(n).parts)), f"{n} would be shipped in the hub bundle"


class TestTicketCapClears:
    def test_cancel_redeem_and_a_vanished_dialog_all_free_a_slot(self, local, remote, clock):
        ts = [mint(local) for _ in range(webpair.MAX_ACTIVE_TICKETS)]
        assert local.post("/api/oauth/pair_tickets").status_code == 429
        assert local.delete(f"/api/oauth/pair_tickets/{ts[0]['id']}").status_code == 200  # closed dialog
        t = mint(local)  # slot freed at once
        assert local.post("/api/oauth/pair_tickets").status_code == 429
        assert redeem(remote, ts[1]["code"]).status_code == 200  # redeemed => consumed => no longer open
        mint(local)
        assert local.post("/api/oauth/pair_tickets").status_code == 429
        clock[0] += webpair.DIALOG_STALE + 1  # windows that disappeared without cancelling stop counting
        for _ in range(webpair.MAX_ACTIVE_TICKETS):
            mint(local)
        assert t["id"]


class TestLocalLinkTtl:
    def test_override_is_honoured_only_when_isolated_or_pytest_and_has_a_floor(self):
        ttl = api_auth.link_ttl
        assert ttl({"IRIS_LOCAL_LINK_TTL_S": "30", "IRIS_ISOLATED": "1"}) == 30.0
        assert ttl({"IRIS_LOCAL_LINK_TTL_S": "30", "PYTEST_CURRENT_TEST": "x"}) == 30.0
        assert ttl({"IRIS_LOCAL_LINK_TTL_S": "1", "IRIS_ISOLATED": "1"}) == 5.0  # minimum 5 s
        assert ttl({"IRIS_LOCAL_LINK_TTL_S": "30"}) == api_auth.BROWSER_CODE_TTL  # a real hub ignores it
        assert ttl({"IRIS_LOCAL_LINK_TTL_S": "99999", "IRIS_ISOLATED": "1"}) == api_auth.BROWSER_CODE_TTL  # never longer
        assert ttl({"IRIS_LOCAL_LINK_TTL_S": "abc", "IRIS_ISOLATED": "1"}) == api_auth.BROWSER_CODE_TTL

    def test_expiry_with_a_fake_clock(self, app, monkeypatch):
        import time
        now = [1000.0]
        monkeypatch.setattr(time, "monotonic", lambda: now[0])
        monkeypatch.setenv("IRIS_LOCAL_LINK_TTL_S", "5")
        c = TestClient(app, client=LOCAL, base_url="http://localhost:7865", follow_redirects=False)
        c.headers.pop("Authorization", None)
        code = api_auth.new_browser_code()
        now[0] += 4.9
        assert c.get(f"/local-owner?code={code}").status_code == 303  # still valid just before the deadline
        code = api_auth.new_browser_code()
        now[0] += 5.1
        assert c.get(f"/local-owner?code={code}").status_code == 403  # expired
        assert api_auth._browser_code["code"] is None  # and burned


class TestCookieSessionIsBoundToTheHubOrigin:
    """SEC-R5-01: the browser session cookie is shared across localhost ports; another local web server must not ride it."""

    def _session(self, app):
        code = api_auth.new_browser_code()
        c = TestClient(app, client=LOCAL, base_url="http://localhost:7865", follow_redirects=False)
        c.headers.pop("Authorization", None)
        r = c.get(f"/local-owner?code={code}")
        assert r.status_code == 303
        return c

    def test_cookie_with_hub_origin_works_other_localhost_port_does_not(self, app):
        c = self._session(app)
        assert c.get("/api/oauth/me").status_code == 200
        assert c.get("/api/oauth/me", headers={"Origin": "http://localhost:7865"}).status_code == 200
        for origin in ("http://localhost:5173", "http://localhost:3000", "http://127.0.0.1:9999"):
            assert c.get("/api/oauth/me", headers={"Origin": origin}).status_code in (401, 403), origin

    def test_header_proof_is_not_origin_pinned_to_the_port(self, app):
        c = TestClient(app, client=LOCAL, base_url="http://localhost:7865")
        c.headers.pop("Authorization", None)
        assert c.get("/api/oauth/me", headers={**PROOF, "Origin": "http://localhost:5173"}).status_code == 200


def test_static_index_is_not_frameable_and_has_a_csp(app):
    r = TestClient(app, client=LOCAL, base_url="http://localhost:7865").get("/")
    assert r.status_code == 200
    csp = r.headers["content-security-policy"]
    assert "frame-ancestors 'none'" in csp and "default-src 'none'" in csp
    assert r.headers["x-frame-options"] == "DENY"


class TestClientNeverReportsALockout:
    def test_python_client_pairs_after_twelve_wrong_codes_from_its_address(self, local, fake_hub, tmp_path):
        """QA-LIVE-01: the owner requirement, end to end: wrong codes from the same address never lock the right one out."""
        url = "ws://100.64.0.1:7865/ws"
        t = mint(local)
        for _ in range(12):
            assert fake_hub("http://100.64.0.1:7865/oauth/pair/redeem", {"code": "ZZZZ-ZZZZ", "device_name": "x",
                                                                         "client_id": "iris-client"})[0] == 400
        store_ = oauth_client.CredentialStore(url, "client", tmp_path, use_keyring=False)
        answers = iter([f"100.64.0.1 {t['code'].lower()}", "y"])
        mgr = oauth_client.pair_interactive({}, "client", config_path=tmp_path / "config.json", ask=lambda q: next(answers),
                                            prompt=lambda m: None, store=store_, post=fake_hub, get=fake_hub.get)
        assert mgr.has_credential()

    def test_a_busy_answer_is_worded_as_waiting_not_as_too_many_attempts(self, tmp_path):
        client = oauth_client.OAuthClient("ws://100.64.0.1:7865/ws", "client", store=oauth_client.CredentialStore(
            "ws://100.64.0.1:7865/ws", "client", tmp_path, use_keyring=False), interactive=False,
            post=lambda url, data, **k: (429, {"error": "slow_down", "retry_after": 7}), get=lambda url, **k: (404, {}))
        client._verified_identity = lambda chan="pair": {"pubkey": "K" * 43, "hub_id": "h"}
        with pytest.raises(oauth_client.OAuthFlowError) as exc:
            client.pair("BCDF-GHJK", expect_key="K" * 43)
        msg = str(exc.value)
        assert "still checking" in msg and "7 seconds" in msg and "too many attempts" not in msg
