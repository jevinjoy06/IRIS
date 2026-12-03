"""Voice must not quietly gain a wider credential: once it has had its own, losing it does not fall back to the app
sign-in or the shared hub token, and the wake-claim socket says it is voice. Temp folders and fake sockets only."""
import asyncio
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from voice import hub_auth  # noqa: E402
from voice.pipeline import claim_wake  # noqa: E402

URL = "ws://localhost:7865/ws"
LEGACY = "shared-legacy-token-not-real"


class _ClaimWs:
    def __init__(self):
        self.sent: list = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def send(self, raw):
        self.sent.append(json.loads(raw))

    async def __aiter__(self):
        yield json.dumps({"type": "hello_ack", "role": "voice_idle"})
        yield json.dumps({"type": "wake_grant", "granted": False})


@pytest.mark.parametrize("token", ["tok", None])
def test_the_wake_claim_socket_declares_itself_voice_before_anything_else(token):
    ws = _ClaimWs()
    assert asyncio.run(claim_wake("ws://x", token, {"device": "d"}, connect=lambda url, **kw: ws)) is False
    sent = ws.sent[1:] if token else ws.sent
    assert sent == [{"type": "hello", "role": "voice_idle"}, {"type": "wake_claim", "device": "d"}]


class _Grant:
    async def aaccess_token(self):
        return "iat1.fresh"

    def access_token(self):
        return "iat1.fresh"


def _store(tmp_path, kind="voice"):
    return hub_auth._oauth_client().CredentialStore(URL, kind, directory=tmp_path, use_keyring=False)


def _resolve(tmp_path, **cfg):
    return hub_auth.resolve({"hub_url": URL, "hub_token": LEGACY, **cfg}, store=_store(tmp_path),
                            client=_Grant(), client_store=_store(tmp_path, "client"))


def _paired_then_lost(tmp_path):
    _store(tmp_path, "client").save({"refresh_token": "irt_APP", "grant_id": "a"})
    _store(tmp_path).save({"refresh_token": "irt_VOICE", "grant_id": "v"})
    assert _resolve(tmp_path).mode == "oauth"
    _store(tmp_path).clear()                     # what a revocation does


def test_a_voice_that_had_its_own_credential_never_widens_again(tmp_path):
    _paired_then_lost(tmp_path)
    auth = _resolve(tmp_path)
    assert auth.mode == "none" and auth.static == "" and auth.provider is None
    assert "voice_no_legacy_token" in auth.describe and "Pair this device again" in auth.describe
    assert LEGACY not in auth.describe


def test_the_owner_can_still_opt_out_of_that_default(tmp_path):
    _paired_then_lost(tmp_path)
    assert _resolve(tmp_path, voice_no_legacy_token=False).mode == "client_grant"
    _store(tmp_path, "client").clear()
    assert _resolve(tmp_path, voice_no_legacy_token=False).mode == "legacy"


def test_a_pc_that_never_paired_voice_is_not_locked_out(tmp_path):
    assert _resolve(tmp_path).mode == "legacy"
    _store(tmp_path, "client").save({"refresh_token": "irt_APP", "grant_id": "a"})
    assert _resolve(tmp_path).mode == "client_grant"


def test_pairing_again_brings_voice_back(tmp_path):
    _paired_then_lost(tmp_path)
    _store(tmp_path).save({"refresh_token": "irt_VOICE2", "grant_id": "v2"})
    assert _resolve(tmp_path).mode == "oauth"
