"""Audit G #2: the client refuses plaintext pairing to a public/LAN address and pins the hub it paired with."""
import json

import pytest

from tests.test_pair_code import (  # noqa: F401 - fixtures are collected from here
    app, clock, env, fake_hub, local, mint, oauth_client, redeem, remote, status,
)

pytestmark = pytest.mark.no_auto_auth

URL = "ws://100.64.0.1:7865/ws"


class Pairer:
    def __init__(self, fake_hub, tmp_path):
        self.hub, self.dir = fake_hub, tmp_path
        self.st = oauth_client.CredentialStore(URL, "client", tmp_path, use_keyring=False)
        self.cfg = tmp_path / "config.json"

    def pair(self, code, hub_url=URL, ask=lambda q: "y", identity=True, **kw):
        get = self.hub.get if identity else (lambda u, t=1: (404, {}))
        return oauth_client.pair_interactive({}, "client", config_path=self.cfg, ask=ask, prompt=lambda m: None,
                                             store=self.st, post=self.hub, get=get, hub_url=hub_url, code=code, **kw)


@pytest.fixture
def pairer(fake_hub, tmp_path):
    return Pairer(fake_hub, tmp_path)


@pytest.mark.parametrize("url", ["ws://8.8.8.8:7865/ws", "http://192.168.1.5:7865", "ws://example.com:7865/ws",
                                 "ws://10.0.0.2:7865/ws"])
def test_plaintext_to_a_public_or_lan_address_is_refused(local, pairer, url):
    t = mint(local)
    with pytest.raises(oauth_client.OAuthFlowError, match="plaintext"):
        pairer.pair(t["code"], hub_url=url)
    assert not pairer.st.load() and not pairer.cfg.exists()
    assert status(local, t["id"]) == "waiting"  # nothing was redeemed


@pytest.mark.parametrize("url", ["ws://127.0.0.1:7865/ws", "ws://localhost:7865/ws", "ws://[::1]:7865/ws",
                                 "ws://100.64.0.1:7865/ws", "ws://100.127.255.254:7865/ws",
                                 "ws://box.tail1234.ts.net:7865/ws", "wss://hub.example.com:443/ws"])
def test_loopback_tailscale_tsnet_and_tls_are_allowed(url):
    oauth_client.check_hub_url(url)


def test_insecure_flag_allows_it_explicitly():
    assert oauth_client.normalize_hub_url("192.168.1.5", insecure=True) == "ws://192.168.1.5:7865/ws"
    with pytest.raises(oauth_client.OAuthFlowError):
        oauth_client.normalize_hub_url("192.168.1.5")


OTHER_KEY = "A" * 43


def _qr(t, **over):
    from urllib.parse import quote
    q = {"hub": quote(URL, safe=""), "code": t["code"].replace("-", ""), "h": t["hub_id"], "k": t["hub_key"], **over}
    return "iris://pair?" + "&".join(f"{k}={v}" for k, v in q.items())


def test_qr_key_mismatch_aborts_before_the_code_is_sent(local, pairer):
    t = mint(local)
    with pytest.raises(oauth_client.OAuthFlowError, match="hub key mismatch"):
        pairer.pair(_qr(t, k=OTHER_KEY), hub_url=None)
    assert not pairer.st.load() and not pairer.cfg.exists()
    assert status(local, t["id"]) == "waiting"  # the code was never sent


def test_unreachable_identity_refuses_instead_of_sending_the_code(local, pairer):
    t = mint(local)
    with pytest.raises(oauth_client.OAuthFlowError, match="no code was sent"):
        pairer.pair(t["code"], identity=False)
    with pytest.raises(oauth_client.OAuthFlowError, match="no code was sent"):
        pairer.pair(_qr(t), hub_url=None, identity=False)
    assert not pairer.st.load() and status(local, t["id"]) == "waiting"
    assert local.get("/api/oauth/grants").json()["grants"] == []


def test_signature_for_another_dialed_host_is_rejected(local, pairer, app):
    from fastapi.testclient import TestClient
    t = mint(local)
    c = TestClient(app, client=("100.64.0.9", 1), base_url="http://100.64.0.1:7865")
    c.headers.pop("Authorization", None)

    def relayed(url, timeout=1):  # an imposter forwards the real hub's answer, but it was signed for ANOTHER host
        r = c.get(url.split("7865", 1)[1], headers={"host": "evil.example:7865"})
        return r.status_code, r.json()
    pairer.hub.get = relayed
    with pytest.raises(oauth_client.OAuthFlowError, match="did not verify"):
        pairer.pair(_qr(t), hub_url=None)
    assert status(local, t["id"]) == "waiting"


def test_replayed_identity_answer_is_rejected(local, pairer):
    t = mint(local)
    first = pairer.hub.get("http://100.64.0.1:7865/api/hub-identity?nonce=" + "ab" * 16 + "&chan=pair")
    pairer.hub.get = lambda url, timeout=1: first  # a recorded, once-valid answer for a different nonce
    with pytest.raises(oauth_client.OAuthFlowError, match="did not verify"):
        pairer.pair(_qr(t), hub_url=None)
    assert status(local, t["id"]) == "waiting"


def test_redeem_time_hub_id_mismatch_revokes_and_says_so(local, pairer):
    t = mint(local)
    real_get = pairer.hub.get

    def forged_id(url, timeout=1):
        st, body = real_get(url)
        return st, {**body, "hub_id": "forged-hub-id-0000"}  # hub_id is not signed; the redeem response disagrees
    pairer.hub.get = forged_id
    with pytest.raises(oauth_client.OAuthFlowError, match="was revoked"):
        pairer.pair(_qr(t), hub_url=None)
    assert not pairer.st.load() and local.get("/api/oauth/grants").json()["grants"] == []


def test_failed_revoke_tells_the_user_to_remove_the_grant_by_hand(local, pairer):
    t = mint(local)
    hub = pairer.hub

    class Flaky:
        def get(self, url, timeout=1):
            st, body = hub.get(url)
            return st, {**body, "hub_id": "forged-hub-id-0000"}

        def __call__(self, url, data, timeout=15.0):
            return (500, {}) if url.endswith("/oauth/revoke") else hub(url, data)
    pairer.hub = Flaky()
    with pytest.raises(oauth_client.OAuthFlowError, match="WARNING: could not revoke"):
        pairer.pair(_qr(t), hub_url=None)


def test_matching_qr_pin_is_persisted(local, pairer):
    t = mint(local)
    pairer.pair(_qr(t), hub_url=None)
    cfg = json.loads(pairer.cfg.read_text())
    assert cfg["hub_id"] == t["hub_id"] and cfg["hub_key"] == t["hub_key"]
    assert pairer.st.load()["hub_key"] == t["hub_key"]


def test_typed_address_shows_the_key_fingerprint_and_needs_confirmation_before_the_code_is_sent(local, pairer):
    t = mint(local)
    asked = []
    with pytest.raises(oauth_client.OAuthFlowError, match="not confirmed"):
        pairer.pair(t["code"], ask=lambda q: asked.append(q) or "n")
    assert oauth_client.hub_fingerprint(t["hub_key"]) in asked[0] and t["hub_fingerprint"] in asked[0]
    assert not pairer.st.load() and status(local, t["id"]) == "waiting"
    pairer.pair(t["code"], ask=lambda q: "y")
    assert json.loads(pairer.cfg.read_text())["hub_key"] == t["hub_key"]


def test_pair_without_any_identity_check_is_refused(fake_hub, tmp_path):
    st = oauth_client.CredentialStore(URL, "client", tmp_path, use_keyring=False)
    c = oauth_client.OAuthClient(URL, "client", store=st, post=fake_hub, get=fake_hub.get)
    with pytest.raises(oauth_client.OAuthFlowError, match="checking which hub"):
        c.pair("BCDF-GHJK")


def test_pure_python_ed25519_agrees_with_the_hub_key(local):
    from hub import hub_key
    n = "ef" * 16
    pub, sig = hub_key.public_b64(), hub_key.sign(n, "100.64.0.1:7865", "pair")
    msg = b"|".join([b"iris-hub-key-v1", n.encode(), b"100.64.0.1:7865", b"pair"])
    b64d = oauth_client._b64d
    assert oauth_client._ed25519_verify_pure(b64d(pub), b64d(sig), msg)
    assert not oauth_client._ed25519_verify_pure(b64d(pub), b64d(sig), msg + b"x")
    assert not oauth_client._ed25519_verify_pure(b64d(OTHER_KEY), b64d(sig), msg)
    raw = b64d(sig)   # flip a bit: overwriting the top byte of s with 0 changes nothing about 1 time in 16
    assert not oauth_client._ed25519_verify_pure(b64d(pub), raw[:-1] + bytes([raw[-1] ^ 1]), msg)


def test_ticket_carries_the_key_and_a_matching_fingerprint(local):
    t = mint(local)
    assert t["hub_fingerprint"] == oauth_client.hub_fingerprint(t["hub_key"])
    assert f"&k={t['hub_key']}" in t["qr_payload"]


def test_the_hub_signing_key_is_a_protected_secret():
    from pathlib import Path
    from hub.agent import shellclass
    from hub.tools import file_system
    assert file_system.is_protected(Path("C:/Users/x/AppData/Local/IRIS/hub_signing.key"))
    assert shellclass.secret_reason(r"type C:\Users\x\AppData\Local\IRIS\hub_signing.key")
    assert shellclass.secret_reason("type hub_signing*")  # wildcard target


def _cases():
    import pathlib
    data = json.loads((pathlib.Path(__file__).parent / "data" / "hub_host_cases.json").read_text(encoding="utf-8"))
    return data["cases"]


@pytest.mark.parametrize("case", _cases(), ids=lambda c: c["url"])
def test_shared_host_policy_fixture(case):
    """The SAME cases run in clients/laptop/test/pair_client.test.mjs: Python and JS must agree on every one."""
    try:
        oauth_client.check_hub_url(case["url"])
        got = True
    except oauth_client.OAuthFlowError:
        got = False
    assert got is case["allowed"]


# --- key rotation: runtime pin check, loud re-pin, hub-side rotate command ------------------------------------------------

@pytest.fixture
def keyfile(tmp_path, monkeypatch):
    from hub import hub_key
    monkeypatch.setenv("IRIS_HUB_KEY_FILE", str(tmp_path / "hub_signing.key"))
    hub_key.reset()
    hub_key._load()
    yield tmp_path / "hub_signing.key"
    hub_key.reset()


def _client(fake_hub, tmp_path, now=None):
    st = oauth_client.CredentialStore(URL, "client", tmp_path, use_keyring=False)
    clk = now or (lambda: 1000.0)
    return oauth_client.OAuthClient(URL, "client", store=st, post=fake_hub, get=fake_hub.get, clock=clk, interactive=False), st


def test_paired_client_verifies_the_pinned_key_on_every_connection(local, pairer, fake_hub, tmp_path, keyfile):
    t = mint(local)
    pairer.pair(_qr(t), hub_url=None)
    calls = []
    real = fake_hub.get
    fake_hub.get = lambda url, timeout=1: calls.append(url) or real(url)
    now = [1000.0]
    c, st = _client(fake_hub, tmp_path, lambda: now[0])
    c.store = pairer.st
    assert c.access_token().startswith("iat1.")
    n = len(calls)
    assert n >= 1 and all("chan=conn" in u for u in calls)  # the runtime check uses its own channel label
    c.access_token()
    assert len(calls) == n  # throttled: at most once a minute
    now[0] += 61
    c.access_token()
    assert len(calls) == n + 1


def test_after_a_rotation_the_client_refuses_loudly_and_keeps_its_credential(local, pairer, fake_hub, tmp_path, keyfile):
    from hub import hub_key
    t = mint(local)
    pairer.pair(_qr(t), hub_url=None)
    old_fp = hub_key.fingerprint(t["hub_key"])
    old, new = hub_key.rotate()
    assert old == old_fp and new != old
    c, _ = _client(fake_hub, tmp_path)
    c.store = pairer.st
    with pytest.raises(oauth_client.HubKeyChanged) as ei:
        c.access_token()
    msg = str(ei.value)
    assert "HUB KEY CHANGED" in msg and old in msg and new in msg
    assert "rotation" in msg and "impersonating" in msg and "--pair" in msg and "RE-PIN" in msg
    assert pairer.st.load()["refresh_token"]  # nothing was deleted: re-pairing is a deliberate act


def test_unreachable_identity_is_transient_but_an_unsigned_hub_is_refused(local, pairer, fake_hub, tmp_path, keyfile):
    t = mint(local)
    pairer.pair(_qr(t), hub_url=None)
    c, _ = _client(fake_hub, tmp_path)
    c.store = pairer.st

    def down(url, timeout=1):
        raise oauth_client.OAuthFlowError("cannot reach the hub: down")
    c._get = down
    with pytest.raises(oauth_client.OAuthFlowError) as ei:
        c.access_token()
    assert not isinstance(ei.value, oauth_client.HubKeyChanged)
    c._get = lambda url, timeout=1: (404, {})
    with pytest.raises(oauth_client.HubKeyChanged, match="could not be verified"):
        c.access_token()


def test_repin_needs_the_typed_phrase_not_a_bare_yes(local, pairer, fake_hub, tmp_path, keyfile):
    from hub import hub_key
    t = mint(local)
    pairer.pair(_qr(t), hub_url=None)
    old_key = json.loads(pairer.cfg.read_text())["hub_key"]
    hub_key.rotate()
    t2 = mint(local)
    assert t2["hub_key"] != old_key
    msgs = []

    def repair(answer, payload=None):
        cfg = {"hub_url": URL, "hub_key": old_key}
        return oauth_client.pair_interactive(cfg, "client", config_path=pairer.cfg, ask=lambda q: answer, prompt=msgs.append,
                                             store=pairer.st, post=fake_hub, get=fake_hub.get, hub_url=URL, code=payload or t2["code"]), cfg
    for bad in ("y", "yes", "re-pin ", "", "RE PIN"):
        with pytest.raises(oauth_client.HubKeyChanged, match="re-pin was not confirmed"):
            repair(bad)
    assert any("HUB KEY CHANGED" in m and "rotation" in m for m in msgs)
    assert status(local, t2["id"]) == "waiting"  # the code was never sent
    assert json.loads(pairer.cfg.read_text())["hub_key"] == old_key  # old pin kept
    # even a QR that carries the NEW key does not skip the typed confirmation
    with pytest.raises(oauth_client.HubKeyChanged):
        repair("y", _qr(t2))
    mgr, cfg = repair("RE-PIN")
    assert cfg["hub_key"] == t2["hub_key"] and json.loads(pairer.cfg.read_text())["hub_key"] == t2["hub_key"]
    assert mgr.access_token().startswith("iat1.")  # and the new pin verifies at runtime


def test_unchanged_key_needs_no_extra_confirmation_when_repairing(local, pairer, fake_hub, keyfile):
    t = mint(local)
    pairer.pair(_qr(t), hub_url=None)
    t2 = mint(local)
    cfg = {"hub_url": URL, "hub_key": t["hub_key"]}
    oauth_client.pair_interactive(cfg, "client", config_path=pairer.cfg, ask=lambda q: pytest.fail("must not ask"),
                                  prompt=lambda m: None, store=pairer.st, post=fake_hub, get=fake_hub.get, hub_url=URL, code=t2["code"])


def test_hub_keys_rotate_command_explains_and_rotates(keyfile, capsys, monkeypatch):
    from hub import hub_key, keys_cli
    before = hub_key.fingerprint(hub_key.public_b64())
    monkeypatch.setattr("builtins.input", lambda p="": "nope")
    assert keys_cli.main(["rotate"]) == 1  # not confirmed: nothing changes
    assert hub_key.fingerprint(hub_key.public_b64()) == before
    out = capsys.readouterr().out
    for needle in ("RESTART the hub", "HUB KEY CHANGED", "re-pair", "RE-PIN", "auth revoke all", before):
        assert needle in out, needle
    assert keys_cli.main(["rotate", "--yes"]) == 0
    after = hub_key.fingerprint(hub_key.public_b64())
    assert after != before and f"{before} -> {after}" in capsys.readouterr().out
    assert list(keyfile.parent.glob("hub_signing.key.bak-*"))  # the old key is kept, owner-only
    assert keys_cli.main(["show"]) == 0 and after in capsys.readouterr().out
    assert hub_key.key_file().read_text().strip() not in capsys.readouterr().out  # never prints the private key


def test_rotate_command_can_revoke_every_grant(keyfile, local, remote, capsys):
    from hub.oauth import service
    t = mint(local)
    assert redeem(remote, t["code"]).status_code == 200
    assert len(local.get("/api/oauth/grants").json()["grants"]) == 1
    from hub import keys_cli
    assert keys_cli.main(["rotate", "--yes", "--revoke-all"]) == 0
    assert local.get("/api/oauth/grants").json()["grants"] == []
    assert "revoked 1 grant" in capsys.readouterr().out
    assert service.count_active_grants() == 0


def test_hub_main_dispatches_keys():
    import subprocess
    import sys
    import tempfile
    import pathlib
    root = pathlib.Path(__file__).resolve().parent.parent
    with tempfile.TemporaryDirectory() as d:
        env = {**__import__("os").environ, "IRIS_HUB_KEY_FILE": str(pathlib.Path(d) / "k.key"), "PYTHONPATH": str(root)}
        env.pop("PYTEST_CURRENT_TEST", None)
        r = subprocess.run([sys.executable, "-m", "hub", "keys", "show"], cwd=root, env=env, capture_output=True, text=True, timeout=60)
        assert r.returncode == 0 and len(r.stdout.strip()) == 14, r.stderr


def test_closed_stdin_is_a_clean_cancel_not_a_traceback(local, pairer):
    def eof(_q):
        raise EOFError
    with pytest.raises(oauth_client.OAuthFlowError, match="cancelled"):
        pairer.pair(None, hub_url=None, ask=eof)
    t = mint(local)
    with pytest.raises(oauth_client.OAuthFlowError, match="cancelled"):
        pairer.pair(t["code"], ask=eof)  # the fingerprint confirmation hits EOF
    assert not pairer.st.load() and status(local, t["id"]) == "waiting"


# ---- sig2 (client side of review-v1-hub-c F1): sas comes ONLY from a verified sig2; no v1 fallback ----

def _rewrite(pairer, fn):
    real = pairer.hub.get

    def get(url, timeout=1):
        status, body = real(url, timeout)
        return status, fn(url, dict(body))
    pairer.hub.get = get


def _refused(local, pairer, t, match):
    with pytest.raises(oauth_client.OAuthFlowError, match=match):
        pairer.pair(_qr(t), hub_url=None)
    assert status(local, t["id"]) == "waiting"  # the code was never sent
    assert not pairer.st.load()


def test_honest_hub_identity_verifies_and_reports_six_words(local, pairer):
    t = mint(local)
    asked = []
    pairer.pair(t["code"], ask=lambda q: asked.append(q) or "y")
    assert "6 words" in " ".join(asked)


def test_stripped_sig2_is_refused_not_downgraded(local, pairer):
    t = mint(local)
    _rewrite(pairer, lambda u, b: {k: v for k, v in b.items() if k not in ("sig2", "sas")})
    _refused(local, pairer, t, "sig2")


def test_stripped_sig2_with_valid_v1_sig_is_refused(local, pairer):
    t = mint(local)
    _rewrite(pairer, lambda u, b: {k: v for k, v in b.items() if k != "sig2"})  # v1 sig + sas=1 body remain
    _refused(local, pairer, t, "sig2")


def test_flipped_sas_flag_is_refused_not_downgraded(local, pairer):
    # SA-AUTH-04: a hub answering sas=0 (or omitting sas) is REFUSED; it never gets the four public words
    t = mint(local)
    _rewrite(pairer, lambda u, b: {**b, "sas": 0})
    asked = []
    with pytest.raises(oauth_client.OAuthFlowError, match="six-word"):
        pairer.pair(t["code"], ask=lambda q: asked.append(q) or "y")
    assert not asked, "nothing may be offered for comparison"


def test_v1_signature_presented_as_sig2_is_refused(local, pairer):
    t = mint(local)
    _rewrite(pairer, lambda u, b: {**b, "sig2": b["sig"]})
    _refused(local, pairer, t, "did not verify")


def test_sig2_over_sas_zero_is_refused(local, pairer):
    from hub import hub_key
    t = mint(local)

    def legacy(u, b):
        q = dict(p.split("=") for p in u.split("?", 1)[1].split("&"))
        return {**b, "sas": 0, "sig2": hub_key.sign_v2(q["nonce"], "100.64.0.1:7865", q["chan"], False)}
    _rewrite(pairer, legacy)
    _refused(local, pairer, t, "six-word")


def test_sig2_for_another_host_is_refused(local, pairer, app):
    from fastapi.testclient import TestClient
    t = mint(local)
    c = TestClient(app, client=("100.64.0.9", 1), base_url="http://100.64.0.1:7865")
    c.headers.pop("Authorization", None)

    def relayed(url, timeout=1):
        r = c.get(url.split("7865", 1)[1], headers={"host": "evil.example:7865"})
        body = r.json()
        return r.status_code, r.json()  # a genuine answer, but sig2 was signed for evil.example, not the host we dialed
    pairer.hub.get = relayed
    _refused(local, pairer, t, "did not verify")


def test_replayed_sig2_for_another_nonce_is_refused(local, pairer):
    t = mint(local)
    first = pairer.hub.get("http://100.64.0.1:7865/api/hub-identity?nonce=" + "cd" * 16 + "&chan=pair")
    pairer.hub.get = lambda url, timeout=1: first
    _refused(local, pairer, t, "did not verify")


def test_sig2_for_another_channel_is_refused(local, pairer):
    t = mint(local)
    first = pairer.hub.get("http://100.64.0.1:7865/api/hub-identity?nonce=" + "ef" * 16 + "&chan=probe")
    pairer.hub.get = lambda url, timeout=1: first
    _refused(local, pairer, t, "did not verify")


def test_garbage_sig2_values_are_refused(local, pairer):
    t = mint(local)
    for bad in ("", "!!!", "A" * 86, 7, None, ["x"]):
        _rewrite(pairer, lambda u, b, bad=bad: {**b, "sig2": bad})
        with pytest.raises(oauth_client.OAuthFlowError):
            pairer.pair(_qr(t), hub_url=None)
    assert status(local, t["id"]) == "waiting"
