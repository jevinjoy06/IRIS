"""Client-side device flow (clients/laptop/oauth_client.py + agent wiring) against a fake hub."""
import asyncio
import json
import os
import sys
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "clients" / "laptop"))
import oauth_client  # noqa: E402
from oauth_client import CredentialStore, NeedsLogin, OAuthClient, OAuthFlowError  # noqa: E402

DEVICE = oauth_client.DEVICE_GRANT


class FakeHub:
    """Just enough of the hub's /oauth surface, with scriptable behaviour and request recording."""

    def __init__(self):
        self.pending_polls = 2          # authorization_pending answers before approval
        self.slow_down_once = True
        self.deny = False
        self.expire_first = False
        self.access_n = 0
        self.refresh_valid: set[str] = set()
        self.refresh_used: set[str] = set()
        self.revoked = False
        self.requests: list[tuple[str, dict]] = []
        self.lock = threading.Lock()
        self.codes = 0
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), self._handler())
        self.port = self.srv.server_address[1]
        self.url = f"ws://127.0.0.1:{self.port}/ws"
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()

    def _tokens(self):
        self.access_n += 1
        rt = f"irt_fake{self.access_n}"
        self.refresh_valid.add(rt)
        return {"access_token": f"iat1.fake{self.access_n}", "refresh_token": rt, "expires_in": 900,
                "token_type": "Bearer", "grant_id": "g1", "scope": "agent"}

    def handle(self, path, form):
        with self.lock:
            self.requests.append((path, form))
            if path == "/oauth/device_authorization":
                self.codes += 1
                return 200, {"device_code": f"idc_{self.codes}", "user_code": "BCDF-GHJK", "interval": 5, "expires_in": 600,
                             "verification_uri": f"http://127.0.0.1:{self.port}/oauth/device",
                             "verification_uri_complete": f"http://127.0.0.1:{self.port}/oauth/device?user_code=BCDF-GHJK"}
            if path == "/oauth/revoke":
                self.revoked = True
                return 200, {}
            if path != "/oauth/token":
                return 404, {}
            if form.get("grant_type") == DEVICE:
                if self.expire_first and self.codes == 1:
                    return 400, {"error": "expired_token"}
                if self.deny:
                    return 400, {"error": "access_denied"}
                if self.slow_down_once:
                    self.slow_down_once = False
                    return 400, {"error": "slow_down", "interval": 10}
                if self.pending_polls > 0:
                    self.pending_polls -= 1
                    return 400, {"error": "authorization_pending"}
                return 200, self._tokens()
            rt = form.get("refresh_token", "")
            if self.revoked or rt in self.refresh_used or rt not in self.refresh_valid:
                if rt in self.refresh_used:
                    self.revoked = True      # reuse detection: the whole family dies
                return 400, {"error": "invalid_grant"}
            self.refresh_used.add(rt)
            return 200, self._tokens()

    def _handler(self):
        hub = self

        class H(BaseHTTPRequestHandler):
            def do_POST(self):
                n = int(self.headers.get("Content-Length", 0))
                form = {k: v[0] for k, v in urllib.parse.parse_qs(self.rfile.read(n).decode()).items()}
                code, body = hub.handle(self.path, form)
                raw = json.dumps(body).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def log_message(self, *a):
                pass
        return H


@pytest.fixture
def hub():
    h = FakeHub()
    yield h
    h.close()


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


def make(hub, tmp_path, clock=None, **kw):
    clock = clock or Clock()
    out = []
    kw.setdefault("prompt", out.append)
    c = OAuthClient(hub.url, "agent", "Test box", store=CredentialStore(hub.url, "agent", tmp_path, use_keyring=False),
                    sleep=lambda s: None, clock=clock, **kw)
    return c, out, clock


class TestDeviceFlow:
    def test_prints_instruction_polls_and_stores_only_refresh_token(self, hub, tmp_path):
        c, out, _ = make(hub, tmp_path)
        token = c.access_token()
        assert token == "iat1.fake1"
        assert out[0] == f"Go to http://127.0.0.1:{hub.port}/oauth/device and enter code BCDF-GHJK"
        saved = c.store.load()
        assert saved["refresh_token"] == "irt_fake1" and "access_token" not in saved
        assert "iat1.fake1" not in c.store.path.read_text()
        if os.name != "nt":
            assert c.store.path.stat().st_mode & 0o777 == 0o600
        first = [r for r in hub.requests if r[0] == "/oauth/device_authorization"][0][1]
        assert first["client_id"] == "iris-agent" and first["device_name"] == "Test box"

    def test_honours_slow_down_and_pending(self, hub, tmp_path):
        sleeps = []
        c, _out, _ = make(hub, tmp_path)
        c._sleep = sleeps.append
        c.access_token()
        assert sleeps[0] == 5 and 10 in sleeps[1:]      # slow_down raised the interval
        assert len([r for r in hub.requests if r[1].get("grant_type") == DEVICE]) == 4

    def test_denied(self, hub, tmp_path):
        hub.deny = True
        c, _o, _ = make(hub, tmp_path)
        with pytest.raises(OAuthFlowError, match="denied"):
            c.access_token()
        assert c.store.load() is None

    def test_expired_code_is_reissued(self, hub, tmp_path):
        hub.expire_first = True
        c, out, _ = make(hub, tmp_path)
        assert c.access_token().startswith("iat1.")
        assert hub.codes == 2 and any("expired" in line for line in out)

    def test_non_interactive_never_prompts(self, hub, tmp_path):
        c, out, _ = make(hub, tmp_path, interactive=False)
        with pytest.raises(NeedsLogin):
            c.access_token()
        assert out == [] and hub.requests == []

    def test_hub_unreachable(self, tmp_path):
        c = OAuthClient("ws://127.0.0.1:9/ws", "agent", store=CredentialStore("ws://127.0.0.1:9/ws", "agent", tmp_path, use_keyring=False),
                        prompt=lambda m: None, sleep=lambda s: None)
        with pytest.raises(OAuthFlowError, match="cannot reach"):
            c.access_token()


class TestRefresh:
    def test_cached_then_refreshed_before_expiry_and_rotation_persisted(self, hub, tmp_path):
        c, _o, clock = make(hub, tmp_path)
        assert c.access_token() == "iat1.fake1"
        assert c.access_token() == "iat1.fake1"                   # cached: no request
        clock.t += 900 - 30                                       # inside the 60 s margin
        assert c.access_token() == "iat1.fake2"
        assert c.store.load()["refresh_token"] == "irt_fake2"     # the NEW refresh token is on disk

    def test_new_process_resumes_from_stored_credential_without_login(self, hub, tmp_path):
        make(hub, tmp_path)[0].access_token()
        c2, out, _ = make(hub, tmp_path)
        assert c2.has_credential()
        assert c2.access_token() == "iat1.fake2" and out == []
        assert hub.codes == 1

    def test_concurrent_callers_refresh_once(self, hub, tmp_path):
        c, _o, clock = make(hub, tmp_path)
        c.access_token()
        clock.t += 2000
        results = []
        threads = [threading.Thread(target=lambda: results.append(c.access_token())) for _ in range(8)]
        [t.start() for t in threads]
        [t.join() for t in threads]
        assert len(set(results)) == 1 and not hub.revoked        # a double refresh would trip reuse detection
        assert len([r for r in hub.requests if r[1].get("grant_type") == "refresh_token"]) == 1

    def test_revoked_grant_triggers_relogin(self, hub, tmp_path):
        c, out, clock = make(hub, tmp_path)
        c.access_token()
        hub.revoked = True
        clock.t += 2000
        hub.revoked_after = True

        orig = hub.handle

        def handle(path, form):           # the hub forgets the revocation once the owner re-approves
            if path == "/oauth/device_authorization":
                hub.revoked = False
            return orig(path, form)
        hub.handle = handle
        assert c.access_token().startswith("iat1.")
        assert hub.codes == 2 and any("Go to" in line for line in out)

    def test_invalidate_forces_refresh(self, hub, tmp_path):
        c, _o, _ = make(hub, tmp_path)
        c.access_token()
        c.invalidate()
        assert c.access_token() == "iat1.fake2"

    def test_logout_revokes_and_forgets(self, hub, tmp_path):
        c, _o, _ = make(hub, tmp_path)
        c.access_token()
        c.logout()
        assert hub.revoked and c.store.load() is None

    def test_async_wrapper(self, hub, tmp_path):
        c, _o, _ = make(hub, tmp_path)
        assert asyncio.run(c.aaccess_token()).startswith("iat1.")


class TestWiring:
    def test_legacy_hub_token_wins(self, tmp_path):
        assert oauth_client.from_config({"hub_token": "x" * 40, "auth": "oauth"}, "agent") is None

    def test_oauth_config_enables_and_plain_dev_config_does_not(self, hub, tmp_path, monkeypatch):
        monkeypatch.setenv("HOME", str(tmp_path))
        monkeypatch.setenv("USERPROFILE", str(tmp_path))
        assert oauth_client.from_config({"hub_url": hub.url, "auth": "oauth"}, "agent") is not None
        assert oauth_client.from_config({"hub_url": hub.url}, "agent") is None

    def test_http_base(self):
        assert oauth_client.hub_http_base("ws://100.1.2.3:7865/ws") == "http://100.1.2.3:7865"
        assert oauth_client.hub_http_base("wss://h.example/ws") == "https://h.example"

    def test_agent_sends_oauth_token_as_first_frame_and_renews_in_band(self, monkeypatch):
        sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "clients" / "laptop"))
        import agent

        sent = []

        class FakeWS:
            async def send(self, m):
                sent.append(json.loads(m))

            def __aiter__(self):
                return self

            async def __anext__(self):
                await asyncio.sleep(0.05)
                if len(sent) >= 3:
                    raise StopAsyncIteration
                await asyncio.sleep(0.15)
                return json.dumps({"type": "noop"})

        class Ctx:
            async def __aenter__(self):
                return FakeWS()

            async def __aexit__(self, *a):
                return False

        class StubAuth:
            tokens = ["iat1.first", "iat1.second", "iat1.second", "iat1.second"]

            async def aaccess_token(self):
                return self.tokens.pop(0) if len(self.tokens) > 1 else self.tokens[0]

        monkeypatch.setattr(agent.websockets, "connect", lambda *a, **k: Ctx())
        monkeypatch.setattr(agent, "RENEW_CHECK_SECONDS", 0.05)
        monkeypatch.setattr(agent.context_sensor, "start_sensor", lambda *a, **k: None)
        asyncio.run(agent.run_once({"hub_url": "ws://h:1/ws", "allow_insecure_hub": True}, StubAuth()))
        assert sent[0] == {"type": "auth", "token": "iat1.first"}
        assert sent[1]["type"] == "register"
        assert {"type": "auth", "token": "iat1.second"} in sent[2:]

    def test_agent_legacy_token_path_unchanged(self, monkeypatch):
        import agent
        sent = []

        class FakeWS:
            async def send(self, m):
                sent.append(json.loads(m))

            def __aiter__(self):
                return self

            async def __anext__(self):
                raise StopAsyncIteration

        class Ctx:
            async def __aenter__(self):
                return FakeWS()

            async def __aexit__(self, *a):
                return False
        monkeypatch.setattr(agent.websockets, "connect", lambda *a, **k: Ctx())
        monkeypatch.setattr(agent.context_sensor, "start_sensor", lambda *a, **k: None)
        asyncio.run(agent.run_once({"hub_url": "ws://h:1/ws", "hub_token": "T" * 40, "allow_insecure_hub": True}))
        assert sent[0] == {"type": "auth", "token": "T" * 40}


def test_pair_oauth_hint_names_the_flow_and_contains_no_secret():
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
    import pair
    text = pair.oauth_hint({"hub_url": "ws://100.1.2.3:7865/ws", "token": "SUPERSECRET" * 4}, "laptop")
    assert "--client-only --oauth --hub-url ws://100.1.2.3:7865/ws" in text
    assert "http://100.1.2.3:7865/oauth/device" in text and "SUPERSECRET" not in text


def test_credential_store_keeps_proof_key(tmp_path):
    st = CredentialStore("ws://127.0.0.1:1/ws", "client", directory=tmp_path, use_keyring=False)
    c = OAuthClient("ws://127.0.0.1:1/ws", store=st)
    c._take({"refresh_token": "irt_x", "grant_id": "g1", "proof_key": "PK", "access_token": "a", "expires_in": 900})
    assert c.proof() == ("PK", "g1")


# --- first-run UX / old hub -------------------------------------------------------------

def test_old_hub_404_gives_clear_message(tmp_path):
    msgs = []
    mgr = OAuthClient("ws://127.0.0.1:7865/ws", store=CredentialStore("ws://127.0.0.1:7865/ws", "client", tmp_path, use_keyring=False),
                      prompt=msgs.append, post=lambda url, data, timeout=15.0: (404, {"error": "server_error"}))
    with pytest.raises(oauth_client.HubLacksOAuth) as ei:
        mgr.access_token()
    assert "does not support OAuth pairing yet" in str(ei.value) and "npm run hub" in str(ei.value)
    assert "404" not in str(ei.value)


def test_first_use_pairs_once_then_never_asks_again(hub, tmp_path):
    cfg = {"hub_url": hub.url, "auth": "oauth"}
    msgs = []
    store = CredentialStore(hub.url, "client", tmp_path, use_keyring=False)
    mgr = oauth_client.from_config(cfg, "client", store=store, prompt=msgs.append, sleep=lambda s: None)
    assert mgr is not None and not mgr.has_credential()
    tok = asyncio.run(mgr.aaccess_token())
    assert tok and any("enter code" in m for m in msgs) and hub.codes == 1
    # a fresh process: credential is on disk, no new code is requested
    msgs.clear()
    mgr2 = oauth_client.from_config(cfg, "client", store=store, prompt=msgs.append, sleep=lambda s: None)
    assert mgr2.has_credential() and asyncio.run(mgr2.aaccess_token()) and hub.codes == 1 and not msgs


class TestRevokedAndRepairHints:
    def test_revoked_noninteractive_says_to_repair_with_main_py_pair(self, hub, tmp_path):
        c, out, clock = make(hub, tmp_path)
        c.access_token()
        hub.revoked = True
        clock.t += 10_000 if hasattr(clock, "t") else 0
        c2, out2, _ = make(hub, tmp_path, interactive=False)
        with pytest.raises(NeedsLogin, match=r"main\.py --pair") as e:
            c2.access_token()
        assert "agent.py" not in str(e.value)
        assert any("revoked" in line for line in out2) and c2.store.load() is None
