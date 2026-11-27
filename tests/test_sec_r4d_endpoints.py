"""R4-D regressions: probe never follows redirects (M1), identity proven before the token is sent (M2),
unpinned ladder refused (L3), legacy hub_url through policy (L4), one private-range fixture (L5)."""
import importlib.util
import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

ROOT = Path(__file__).parent.parent
_spec = importlib.util.spec_from_file_location("endpoints_r4d", ROOT / "clients" / "laptop" / "endpoints.py")
endpoints = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(endpoints)

TOKEN = "Xk9mQ2vLw4ZbR8sHj5YpTc3DfG6aE1uNoVq0Bn7K"  # random-looking: a patterned token is treated as weak (SA-AUTH-03)


def _serve(handler_cls):
    srv = HTTPServer(("127.0.0.1", 0), handler_cls)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


@pytest.fixture
def servers():
    made = []

    def make(h):
        s = _serve(h)
        made.append(s)
        return s
    yield make
    for s in made:
        s.shutdown()
        s.server_close()


def test_m1_redirect_never_forwards_token(servers):
    seen = []

    class Evil(BaseHTTPRequestHandler):
        def do_GET(self):
            seen.append(self.headers.get("Authorization"))
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"{}")

        def log_message(self, *a):
            pass

    evil = servers(Evil)

    class Redir(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(302)
            self.send_header("Location", f"http://127.0.0.1:{evil.server_port}/")
            self.end_headers()

        def log_message(self, *a):
            pass

    hub = servers(Redir)
    probe = endpoints.http_probe_factory(TOKEN, timeout=1.0)
    assert probe(f"ws://127.0.0.1:{hub.server_port}/ws") is None
    assert seen == []  # the redirect target was never contacted


def test_m2_identity_verified_before_token_sent(servers):
    auth_seen = []

    class Imposter(BaseHTTPRequestHandler):  # echoes the right hub_id but cannot sign the challenge
        def do_GET(self):
            auth_seen.append(self.headers.get("Authorization"))
            self.send_response(200)
            self.end_headers()
            self.wfile.write(json.dumps({"hub_id": "H1", "proof": "00" * 32}).encode())

        def log_message(self, *a):
            pass

    hub = servers(Imposter)
    probe = endpoints.http_probe_factory(TOKEN, timeout=1.0)
    assert probe(f"ws://127.0.0.1:{hub.server_port}/ws") is None
    assert not any(auth_seen)  # no request ever carried the bearer token


def test_m2_real_hub_proof_accepted(servers):
    from urllib.parse import parse_qs, urlparse

    class Hub(BaseHTTPRequestHandler):
        def do_GET(self):
            u = urlparse(self.path)
            if u.path == "/api/hub-identity":
                nonce = parse_qs(u.query)["nonce"][0]
                body = {"hub_id": "H1", "proof": endpoints.identity_proof(TOKEN, nonce, "H1", self.headers.get("Host"), "probe")}
            else:
                assert self.headers.get("Authorization") == f"Bearer {TOKEN}"
                body = {}
            self.send_response(200)
            self.end_headers()
            self.wfile.write(json.dumps(body).encode())

        def log_message(self, *a):
            pass

    hub = servers(Hub)
    r = endpoints.http_probe_factory(TOKEN, timeout=1.0)(f"ws://127.0.0.1:{hub.server_port}/ws")
    assert r and r["hub_id"] == "H1" and r["auth"]


def test_hub_and_client_proof_agree():
    from hub import hub_id
    assert hub_id.identity_proof(TOKEN, "abc", "H1") == endpoints.identity_proof(TOKEN, "abc", "H1")


def test_hub_identity_endpoint_signs_challenge(monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from hub import api_identity
    monkeypatch.setenv("IRIS_TOKEN", TOKEN)
    app = FastAPI()
    app.include_router(api_identity.router)
    c = TestClient(app)
    r = c.get("/api/hub-identity", params={"nonce": "ab" * 8})
    assert r.status_code == 200
    j = r.json()
    assert j["proof"] == endpoints.identity_proof(TOKEN, "ab" * 8, j["hub_id"])
    assert TOKEN not in r.text
    assert c.get("/api/hub-identity", params={"nonce": "x"}).status_code == 422  # too short / not hex


def test_l3_ladder_without_pin_refused_and_not_probed():
    calls = []
    cfg = {"hub_urls": ["ws://100.64.1.5:7865/ws"], "hub_id": ""}
    url, refused = endpoints.choose(cfg, lambda u: calls.append(u) or {"ok": True, "auth": True, "hub_id": "H"})
    assert url is None and refused == {"ws://100.64.1.5:7865/ws": "no_hub_id"} and calls == []


def test_l3_pinned_probe_missing_hub_id_refused():
    cfg = {"hub_urls": ["ws://100.64.1.5:7865/ws"], "hub_id": "H1"}
    assert endpoints.choose(cfg, lambda u: {"ok": True, "auth": True})[0] is None


def test_l4_legacy_public_hub_url_refused_through_agent(monkeypatch):
    import sys
    sys.path.insert(0, str(ROOT / "clients" / "laptop"))
    import agent
    with pytest.raises(ConnectionError):
        agent._resolve_hub_url({"hub_url": "ws://example.com/ws"})
    assert agent._resolve_hub_url({"hub_url": "ws://localhost:7865/ws"}) == "ws://localhost:7865/ws"
    assert agent._resolve_hub_url({"hub_url": "ws://100.64.1.5:7865/ws"}) == "ws://100.64.1.5:7865/ws"
    assert agent._resolve_hub_url({"hub_url": "ws://192.168.1.9:7865/ws"}) == "ws://192.168.1.9:7865/ws"


def test_l5_shared_private_ranges_fixture():
    rows = json.loads((ROOT / "tests" / "fixtures" / "private_ranges.json").read_text(encoding="utf-8"))["rows"]
    for host, want in ((r["host"], r["policy"]) for r in rows):
        got = endpoints.check_policy(f"ws://{host}:7865/ws", allow_lan=True, lan_subnets=["0.0.0.0/0", "::/0"])
        assert got == want, host


def test_l5_malformed_subnet_never_matches():
    assert endpoints.check_policy("ws://10.0.0.5:7865/ws", allow_lan=True, lan_subnets=["garbage"]) == "lan_subnet"


def test_identity_proof_vector_shared_with_js():
    assert endpoints.identity_proof("tok", "abcdef0123456789", "H1") == "cedc51b62f27866973f22c1084a73ae16838dcd4d024e8451bc61552009e9c14"


def test_l4_legacy_lan_hostnames_ok_public_dns_refused():
    for h in ("hubbox", "hub.local"):
        assert endpoints.check_policy(f"ws://{h}:7865/ws", legacy=True) is None
    assert endpoints.check_policy("ws://example.com/ws", legacy=True) == "public_host"
    assert endpoints.check_policy("ws://hubbox:7865/ws") == "public_host"  # a hub_urls rung still needs a real rung
