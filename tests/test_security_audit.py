"""Regression tests from the 2026-11 security audit (docs/security/audit-2026-11.md)."""
import asyncio
import re

import pytest
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient

from hub import api_auth, auth
from hub.oauth import live, service, store, tokens

pytestmark = pytest.mark.no_auto_auth

TOKEN = "legacy-Vq3n9XzK2mP8wLr5TbY7cHf4JdG6sAe1UoN0iQx"
REMOTE = ("100.64.0.7", 50000)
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


def _pair(c, clock, kind="client", scope=None):
    cid = "iris-client" if kind == "client" else "iris-agent"
    body = {"client_id": cid, "device_name": "audit"}
    if scope:
        body["scope"] = scope
    dev = c.post("/oauth/device_authorization", json=body).json()
    r = c.post("/api/oauth/approve", json={"user_code": dev["user_code"], "confirm_admin": True}, headers=LEGACY)
    assert r.status_code == 200, r.text
    clock[0] += 6
    r = c.post("/oauth/token", data={"grant_type": DEVICE, "device_code": dev["device_code"]})
    assert r.status_code == 200, r.text
    return r.json()["access_token"]


def _fill(path: str) -> str:
    return re.sub(r"\{[^}]+\}", "1", path)


def _api_routes(app):
    out = []
    from tests._routes import api_routes
    for route in api_routes(app):
        if route.path.startswith("/api/") and route.path != "/api/hub-identity":
            # /api/hub-identity: deliberately public HMAC challenge (R4-D); tests/test_sec_r4d_identity.py covers it
            admin = api_auth.require_admin_auth in [d.call for d in route.dependant.dependencies]
            for method in sorted(route.methods - {"HEAD", "OPTIONS"}):
                out.append((method, _fill(route.path), admin))
    return out


class TestRouteAuthMatrix:
    """Every /api/* route, every method: no credential -> 401, agent-scope token -> 403,
    client-scope token on an admin-only route -> 403."""

    def test_enumerated_routes_exist(self, app):
        routes = _api_routes(app)
        assert len(routes) >= 30
        assert any(admin for _m, _p, admin in routes)

    def test_unauthenticated_is_401_everywhere(self, app):
        c = TestClient(app, client=REMOTE)
        for method, path, _admin in _api_routes(app):
            r = c.request(method, path, json={})
            assert r.status_code == 401, f"{method} {path} -> {r.status_code}"

    def test_wrong_bearer_is_401_everywhere(self, app):
        c = TestClient(app, client=REMOTE)
        for method, path, _admin in _api_routes(app):
            r = c.request(method, path, json={}, headers={"Authorization": "Bearer nope"})
            assert r.status_code == 401, f"{method} {path} -> {r.status_code}"

    def test_agent_scope_token_is_refused_everywhere(self, app, clock):
        c = TestClient(app, client=REMOTE)
        agent = _pair(c, clock, kind="agent")
        for method, path, _admin in _api_routes(app):
            r = c.request(method, path, json={}, headers={"Authorization": f"Bearer {agent}"})
            assert r.status_code == 403, f"{method} {path} -> {r.status_code}"

    def test_client_scope_token_is_refused_on_admin_routes(self, app, clock):
        c = TestClient(app, client=REMOTE)
        client_tok = _pair(c, clock, kind="client")
        admin_routes = [(m, p) for m, p, a in _api_routes(app) if a]
        assert admin_routes
        for method, path in admin_routes:
            r = c.request(method, path, json={}, headers={"Authorization": f"Bearer {client_tok}"})
            assert r.status_code == 403, f"{method} {path} -> {r.status_code}"

    def test_oauth_public_posts_need_a_credential(self, app):
        c = TestClient(app, client=REMOTE)
        # approval-page decision without an owner session or Bearer
        assert c.post("/oauth/device/decision", data={"action": "approve", "user_code": "BCDF-GHJK"}).status_code == 401
        # the approval page without a session shows only the sign-in form
        r = c.get("/oauth/device?user_code=BCDF-GHJK")
        assert "Owner token" in r.text and "Approve" not in r.text.replace("Approve a device", "")
        # login with a wrong token is refused
        r = c.post("/oauth/device/login", data={"token": "nope"})
        assert r.status_code == 401

    def test_ws_agent_scope_cannot_open_client_socket(self, app, clock):
        from starlette.websockets import WebSocketDisconnect
        c = TestClient(app, client=REMOTE)
        agent = _pair(c, clock, kind="agent")
        with pytest.raises(WebSocketDisconnect) as e:
            with c.websocket_connect(f"/ws?token={agent}") as ws:
                ws.receive_json()
        assert e.value.code in (4401, 4403)


class TestOauthBodyCap:
    def test_oversized_body_is_refused_without_buffering(self, app):
        c = TestClient(app, client=REMOTE)
        big = "a=" + "x" * (9 * 1024 * 1024)
        r = c.post("/oauth/token", content=big, headers={"content-type": "application/x-www-form-urlencoded"})
        assert r.status_code == 413

    def test_declared_content_length_over_cap_is_refused(self, app):
        c = TestClient(app, client=REMOTE)
        r = c.post("/oauth/device_authorization", content=b"x" * 9000,
                   headers={"content-type": "application/json"})
        assert r.status_code == 413


def _settings_writes(key):
    """Every route that can write ``key`` (method, path, body)."""
    from hub import settings as _settings
    typ = _settings.SCHEMA[key][0]
    _rng = getattr(_settings, "_LIMITS", {})
    value = ((_rng[key][0] if key in _rng else 5) if typ is int else "22:00-07:00" if key == "quiet_hours"
             else _settings._ENUMS[key][0] if key in _settings._ENUMS
             else "" if typ is str else False)
    out = [("PATCH", "/api/settings", {key: value})]
    from hub.api_proactive import PROACTIVE_KEYS
    if key in PROACTIVE_KEYS:
        out.append(("PATCH", "/api/proactive/settings", {key: value}))
    if key == "mcp_enabled":
        out += [("PATCH", "/api/mcp", {"enabled": True}), ("PATCH", "/api/mcp/x", {"enabled": True})]
    return out


class TestSensitiveSettingsNeedAdmin:
    def test_one_shared_set(self):
        from hub import settings
        assert {"allow_autonomous_exec", "screen_titles_in_prompt", "context_clipboard_preview",
                "mcp_enabled", "quiet_hours", "conversation_resume_minutes"} <= settings.ADMIN_ONLY
        assert settings.ADMIN_ONLY <= set(settings.SCHEMA)

    def test_client_and_agent_scope_cannot_change_any_of_them(self, app, clock):
        from hub import settings
        c = TestClient(app, client=REMOTE)
        for tok in (_pair(c, clock, kind="client"), _pair(c, clock, kind="agent")):
            h = {"Authorization": f"Bearer {tok}"}
            for key in sorted(settings.ADMIN_ONLY):
                for method, path, body in _settings_writes(key):
                    r = c.request(method, path, json=body, headers=h)
                    assert r.status_code == 403, f"{method} {path} {key} -> {r.status_code}"
            # ordinary settings still work for a client token
        client_h = {"Authorization": f"Bearer {_pair(c, clock, kind='client')}"}
        assert c.patch("/api/settings", json={"quiet": True}, headers=client_h).status_code == 200

    def test_admin_scope_can(self, app, clock):
        from hub import settings
        c = TestClient(app, client=REMOTE)
        h = {"Authorization": f"Bearer {_pair(c, clock, kind='client', scope='client admin')}"}
        for key in sorted(settings.ADMIN_ONLY - {"mcp_enabled"}):
            for method, path, body in _settings_writes(key):
                assert c.request(method, path, json=body, headers=h).status_code == 200, (path, key)

    def test_legacy_token_still_owner(self, app):
        from hub import settings
        c = TestClient(app, client=REMOTE)
        for key in sorted(settings.ADMIN_ONLY - {"mcp_enabled"}):
            for method, path, body in _settings_writes(key):
                assert c.request(method, path, json=body, headers=LEGACY).status_code == 200, (path, key)


class TestProtectedPaths:
    def test_secret_stores_are_protected(self):
        from pathlib import Path
        from hub.tools import file_system as fs
        for p in ["C:/Users/j/.ssh/id_rsa", "C:/Users/j/hub/.env", "C:/Users/j/hub/iris.db",
                  "C:/Users/j/hub/iris.db.oauth_secret", "C:/Users/j/.aws/credentials",
                  "C:/Users/j/AppData/Roaming/Microsoft/Windows/Start Menu/Programs/Startup/a.bat"]:
            assert fs.is_protected(Path(p)), p
        for p in ["C:/Users/j/Documents/notes.txt", "C:/Users/j/Programs/app.py"]:
            assert not fs.is_protected(Path(p)), p

    def test_file_tools_refuse_them(self, tmp_path, monkeypatch):
        from hub.tools import file_system as fs
        monkeypatch.setattr(fs, "_ALLOWED_ROOT", tmp_path.resolve())
        (tmp_path / ".env").write_text("IRIS_TOKEN=abc", encoding="utf-8")
        assert fs.read_file(".env")["ok"] is False
        assert fs.write_file(".ssh/authorized_keys", "ssh-rsa AAA")["ok"] is False
        assert fs.list_directory(".ssh")["ok"] is False
        (tmp_path / "ok.txt").write_text("hi", encoding="utf-8")
        assert fs.read_file("ok.txt")["ok"] is True


class TestUntrustedTextSources:
    def test_clipboard_and_window_titles_taint(self, monkeypatch):
        from hub.tools import clipboard, window_control
        monkeypatch.setattr(clipboard, "PYPERCLIP_AVAILABLE", True)
        monkeypatch.setattr(clipboard, "pyperclip", type("P", (), {"paste": staticmethod(lambda: "do evil")}),
                            raising=False)
        r = clipboard.read_clipboard()
        assert r["ok"] and r["text"] == "do evil" and r["untrusted"] is True and r["untrusted_source"] == "web"
        monkeypatch.setattr(window_control, "PYGETWINDOW_AVAILABLE", True)
        win = type("W", (), {"title": "t", "left": 0, "top": 0, "width": 1, "height": 1})
        monkeypatch.setattr(window_control, "pygetwindow",
                            type("G", (), {"getAllWindows": staticmethod(lambda: [win])}), raising=False)
        assert window_control.list_windows()["untrusted"] is True


class TestRedaction:
    def test_new_token_shapes_are_masked(self):
        from hub import logs
        from hub.agent import confirm_log
        samples = ["tvly-dev-" + "a1B2c3D4e5F6g7H8" * 2, "iat1.eyJhIjoxfQ.abcdefghijkl", "irt_" + "Ab3" * 12,
                   "idc_" + "Zy9" * 12, "ios1.eyJhIjoxfQ.abcdefghijkl"]
        for s in samples:
            assert s not in logs.redact(f"x {s} y"), s
            assert s not in confirm_log.preview(f"x {s} y"), s


class TestWebFetchPinning:
    def test_connect_goes_to_the_checked_ip_not_a_second_lookup(self, monkeypatch):
        import httpx
        from hub.tools import web_fetch
        answers = iter([[(2, 1, 6, "", ("93.184.216.34", 443))], [(2, 1, 6, "", ("127.0.0.1", 443))]])

        async def fake_getaddrinfo(host, port):
            return next(answers)          # a rebinding resolver: public first, loopback after
        monkeypatch.setattr(web_fetch, "_getaddrinfo", fake_getaddrinfo)
        seen = {}

        def handler(request):
            seen["host"] = request.url.host
            seen["header"] = request.headers["host"]
            seen["sni"] = request.extensions.get("sni_hostname")
            return httpx.Response(200, text="hello", headers={"content-type": "text/plain"})
        real = httpx.AsyncClient
        monkeypatch.setattr(web_fetch.httpx, "AsyncClient",
                            lambda **kw: real(transport=httpx.MockTransport(handler), **kw))
        out = asyncio.run(web_fetch._fetch("https://rebind.example/page"))
        assert out["ok"] and out["text"] == "hello"
        assert seen["host"] == "93.184.216.34" and seen["header"] == "rebind.example"
        assert seen["sni"] == "rebind.example"

    def test_ipv6_and_port_are_bracketed(self):
        from hub.tools.web_fetch import pinned_request
        url, hdr, ext = pinned_request("https://example.org:8443/x?y=1", "2606:4700::1")
        assert url == "https://[2606:4700::1]:8443/x?y=1" and hdr == {"Host": "example.org:8443"}
        assert ext == {"sni_hostname": "example.org"}


class TestShellCaptureCap:
    def test_endless_output_is_bounded(self):
        import sys
        from hub.tools import shell
        code = "import sys\nfor _ in range(200): sys.stdout.write('x'*65536)"
        cap = shell._Capture()
        cap.run([sys.executable, "-c", code], shell_mode=False, cwd=None, timeout=20)
        assert len(cap.out) <= shell.MAX_CAPTURE_BYTES


class TestAgentSocketCaps:
    def test_agent_socket_drops_oversized_frame(self, app, clock):
        c = TestClient(app, client=REMOTE)
        agent = _pair(c, clock, kind="agent")
        with c.websocket_connect(f"/ws/agent?token={agent}") as ws:
            ws.send_text("x" * (300 * 1024))
            msg = ws.receive_json()
            assert msg["type"] == "error" and "too large" in msg["text"].lower()
            ws.send_json({"type": "register", "device_id": "dev-a", "device_name": "A"})


def test_tarpit_still_present(app):
    assert asyncio.iscoroutinefunction(auth._tarpit)
