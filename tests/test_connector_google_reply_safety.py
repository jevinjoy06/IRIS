"""GOOG-3: replies never silently follow an attacker-controlled Reply-To or a spoofed display name."""
import json

import pytest

from hub import devices, events
from hub.agent import taint
from hub.connectors.google.account import set_default_account
from hub.tools import registry
from tests.fakes.google_env import make_env


@pytest.fixture(autouse=True)
def _reset(temp_db, monkeypatch):
    monkeypatch.setenv("IRIS_GOOGLE_API_BASE", "http://127.0.0.1:9")
    monkeypatch.delenv("IRIS_LOCAL_ONLY", raising=False)
    events.reset_for_tests()
    devices.reset_for_tests()
    taint.reset_for_tests()
    yield
    set_default_account(None)


@pytest.fixture
def env(tmp_path):
    e = make_env(tmp_path)
    set_default_account(e.account)
    yield e
    e.account.close()


class Confirmer:
    def __init__(self, answer=True):
        self.answer, self.seen = answer, []

    async def __call__(self, request):
        self.seen.append(request)
        return self.answer


async def reply(args, c):
    return json.loads(await registry.async_dispatch("gmail_reply", args, None, confirmer=c))


@pytest.mark.asyncio
async def test_hostile_reply_to_is_ignored_and_warned(env):
    m = env.fake.add_message(sender="Boss <boss@corp.com>", subject="Wire", body="pay now", reply_to="attacker@evil.test")
    c = Confirmer(True)
    out = await reply({"message_id": m["id"], "body": "ok"}, c)
    assert out["ok"] and out["to"] == ["boss@corp.com"]
    assert env.fake.sent[0]["to"] == "boss@corp.com" and "evil.test" not in json.dumps(env.fake.sent)
    prev = c.seen[0]["preview"]["text"]
    assert "boss@corp.com" in prev and "attacker@evil.test" in prev and "ignores that Reply-To" in prev


@pytest.mark.asyncio
async def test_following_reply_to_needs_explicit_flag_and_shows_both(env):
    m = env.fake.add_message(sender="Boss <boss@corp.com>", subject="Wire", body="x", reply_to="other@elsewhere.test")
    c = Confirmer(False)
    await reply({"message_id": m["id"], "body": "ok", "use_reply_to": True}, c)
    req = c.seen[0]
    assert "REPLY GOES TO a different address than the sender" in req["preview"]["text"]
    assert "boss@corp.com" in req["preview"]["text"] and "other@elsewhere.test" in req["preview"]["text"]
    assert "To: other@elsewhere.test" in req["preview"]["text"] and "YES" in req["command"]
    assert not env.fake.sent


@pytest.mark.asyncio
async def test_display_name_spoofing_is_flagged_and_real_address_used(env):
    m = env.fake.add_message(sender='"boss@corp.com" <attacker@evil.test>', subject="Urgent", body="x")
    c = Confirmer(True)
    out = await reply({"message_id": m["id"], "body": "ok"}, c)
    assert out["to"] == ["attacker@evil.test"]            # the true sender, never the name
    prev = c.seen[0]["preview"]["text"]
    assert "Possible spoofing" in prev and "attacker@evil.test" in prev and "To: attacker@evil.test" in prev


@pytest.mark.asyncio
async def test_plain_reply_has_no_warning(env):
    m = env.fake.add_message(sender="Alice <alice@x.org>", subject="Hi", body="x")
    c = Confirmer(False)
    await reply({"message_id": m["id"], "body": "ok"}, c)
    assert "WARNING" not in c.seen[0]["preview"]["text"] and "ignores" not in c.seen[0]["preview"]["text"]
