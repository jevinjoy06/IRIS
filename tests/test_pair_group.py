"""R4-03a: one pairing code sets up the app, the device agent and the voice pipeline as ONE device group.

Redeem with an `also` list returns one credential per component and one group id; removing the device revokes all of
them; the voice grant is a plain client scope that can never reach an admin route. Refusals are explicit."""
import pytest

from hub import api_auth
from hub.oauth import live, pair, service, store, tokens, webpair
from hub.oauth.service import OAuthError


@pytest.fixture(autouse=True)
def env(temp_db, tmp_path, monkeypatch):
    monkeypatch.setenv("IRIS_TOKEN", "t" * 40)
    monkeypatch.setenv("IRIS_OAUTH_SECRET_FILE", str(tmp_path / "oauth_secret"))
    monkeypatch.setenv("IRIS_DATA_DIR", str(tmp_path / "data"))
    for mod in (store, tokens):
        mod.reset_cache()
    service.reset_state()
    webpair.reset_state()
    pair.reset_state()
    live.reset()
    closed = []
    monkeypatch.setattr(live, "schedule_close", lambda ids: closed.extend(ids))
    monkeypatch.setattr(service, "_publish", lambda ev: None)
    yield closed
    live.reset()


def _code(client=None):
    t = webpair.mint_ticket(store.get_owner_id(), "sid", "127.0.0.1", client)
    return t["code"]


def _redeem(also=None, client_id="iris-client", name="LAPTOP"):
    return pair.redeem(_code(), name, "windows", client_id, "100.101.102.110", also)


def _grants():
    return {g["component"]: g for g in service.list_grants()}


def test_one_code_three_credentials_one_group():
    out = _redeem(["iris-agent", "iris-voice"])
    assert set(out["also"]) == {"iris-agent", "iris-voice"}
    assert out["device_group"] and out["access_token"]
    toks = [out["access_token"]] + [v["access_token"] for v in out["also"].values()]
    assert len(set(toks)) == 3
    g = _grants()
    assert set(g) == {"app", "agent", "voice"}
    assert len({x["device_group"] for x in g.values()}) == 1 and g["app"]["device_group"] == out["device_group"]
    assert (g["app"]["kind"], g["agent"]["kind"], g["voice"]["kind"]) == ("client", "agent", "client")


def test_single_string_also_still_works_and_a_lone_app_has_no_group():
    out = _redeem("iris-agent")
    assert set(out["also"]) == {"iris-agent"}
    assert _grants()["app"]["device_group"]
    service.revoke_all()
    lone = _redeem(None)
    assert "also" not in lone and "device_group" not in lone
    assert _grants()["app"]["device_group"] is None


def test_removing_one_grant_revokes_the_whole_machine_and_closes_all_sockets(env):
    out = _redeem(["iris-agent", "iris-voice"])
    g = _grants()
    other = _redeem(None, name="OTHER")  # an unrelated device stays
    assert service.revoke_grant(g["voice"]["id"]) is True
    assert [x["name"] for x in service.list_grants()] == ["OTHER"]
    assert set(env) == {g["app"]["id"], g["agent"]["id"], g["voice"]["id"]}
    assert other["access_token"]
    assert service.revoke_grant(g["voice"]["id"]) is False  # already gone: idempotent, no error
    del out


def test_voice_token_is_client_scope_only_and_a_revoked_group_member_stops_verifying():
    out = _redeem(["iris-agent", "iris-voice"])
    voice = out["also"]["iris-voice"]["access_token"]
    p = api_auth.verify_access(voice)
    assert p is not None and p.allows("client") and not p.allows("admin") and not p.allows("agent")
    assert "admin" not in service.CLIENTS["iris-voice"]["scopes"] and _grants()["voice"]["scope"] == "client"
    agent = api_auth.verify_access(out["also"]["iris-agent"]["access_token"])
    assert agent is not None and agent.allows("agent") and not agent.allows("admin")
    service.revoke_grant(_grants()["app"]["id"])
    assert api_auth.verify_access(voice) is None  # removing the machine ends the voice credential too


@pytest.mark.parametrize("bad", ["iris-edge", ["iris-agent", "iris-edge"], "nonsense", ["iris-agent", "x"], 5, {"a": 1},
                                 ["iris-agent", "iris-voice", "iris-client", "iris-agent"]])
def test_bad_also_is_refused_and_burns_no_code(bad):
    code = _code()
    with pytest.raises(OAuthError):
        pair.redeem(code, "LAPTOP", "windows", "iris-client", "100.101.102.110", bad)
    assert service.list_grants() == []
    pair.redeem(code, "LAPTOP", "windows", "iris-client", "100.101.102.110", None)  # the code still works afterwards


def test_also_equal_to_the_primary_is_ignored_and_duplicates_collapse():
    out = pair.redeem(_code(), "VOICE-PC", "windows", "iris-voice", "100.101.102.110", ["iris-voice", "iris-agent", "iris-agent"])
    assert set(out["also"]) == {"iris-agent"}
    assert set(_grants()) == {"voice", "agent"}


def test_edge_tickets_cannot_carry_extras_and_extras_cannot_use_edge_tickets():
    t = webpair.mint_ticket(store.get_owner_id(), "sid", "127.0.0.1", "iris-edge")
    with pytest.raises(OAuthError):
        pair.redeem(t["code"], "SENSOR", "linux", "iris-edge", "100.101.102.130", "iris-agent")
    with pytest.raises(OAuthError):
        pair.redeem(t["code"], "SENSOR", "linux", "iris-client", "100.101.102.130", None)


def test_public_grants_expose_group_and_component_but_no_secret():
    _redeem(["iris-agent", "iris-voice"])
    for g in service.list_grants():
        assert set(g) >= {"device_group", "component"}
        assert "token" not in " ".join(g).lower().replace("expires", "")
