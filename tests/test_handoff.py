"""R2-01 H1: handoff offer model and tools. Temp DB, explicit clock, fake device resolver; no sockets."""
import hashlib
import json

import pytest

from hub import handoff
from hub.agent import risk
from hub.tools import handoff_tools

NOW = 1_800_000_000.0


@pytest.fixture(autouse=True)
def _env(temp_db, tmp_path):
    root = tmp_path / "docs"
    root.mkdir()
    handoff.ROOTS = [root]
    handoff_tools.RESOLVE = lambda ref: (ref, None) if ref in ("laptop", "desktop") else (None, "not connected")
    yield root
    handoff.ROOTS = None
    handoff_tools.RESOLVE = handoff_tools._resolve


def test_url_ok_and_bad_schemes_rejected():
    assert handoff.check_url("https://example.com/a?b=1")["value"] == "https://example.com/a?b=1"
    for bad in ("javascript:alert(1)", "file:///etc/passwd", "ftp://x", "https://user:pw@example.com/", "x" * 3000, ""):
        with pytest.raises(handoff.HandoffError):
            handoff.check_url(bad)


def test_file_under_root_is_hashed(_env):
    f = _env / "essay.txt"
    f.write_bytes(b"hello")
    a = handoff.check_file(str(f))
    assert a["sha256"] == hashlib.sha256(b"hello").hexdigest() and a["size"] == 5 and a["kind"] == "file"


def test_file_outside_roots_traversal_protected_and_big_rejected(_env, tmp_path):
    out = tmp_path / "secret.txt"
    out.write_text("x")
    with pytest.raises(handoff.HandoffError):
        handoff.check_file(str(out))
    with pytest.raises(handoff.HandoffError):
        handoff.check_file(str(_env / ".." / "secret.txt"))
    env = _env / ".env"
    env.write_text("K=1")
    with pytest.raises(handoff.HandoffError):
        handoff.check_file(str(env))
    big = _env / "big.bin"
    with big.open("wb") as fh:
        fh.truncate(handoff.MAX_FILE_BYTES + 1)
    with pytest.raises(handoff.HandoffError):
        handoff.check_file(str(big))
    with pytest.raises(handoff.HandoffError):
        handoff.check_file(str(_env / "missing.txt"))


def test_app_name_validated():
    assert handoff.check_app("Notepad")["value"] == "Notepad"
    for bad in ("calc && del x", "a/b", "", "x" * 80, "..\\evil"):
        with pytest.raises(handoff.HandoffError):
            handoff.check_app(bad)


def test_offer_lifecycle_expiry_and_ownership():
    o = handoff.create_offer("desktop", "laptop", [{"kind": "url", "value": "https://a.example/"}], now=NOW)
    assert o["status"] == "pending" and o["expires"] == NOW + handoff.EXPIRY_SECONDS == NOW + 600
    assert handoff.get(o["id"], now=NOW + 1)["status"] == "pending"
    with pytest.raises(handoff.HandoffError):          # only the target can accept
        handoff.accept(o["id"], "desktop", now=NOW + 5)
    assert handoff.accept(o["id"], "laptop", now=NOW + 5)["status"] == "accepted"
    with pytest.raises(handoff.HandoffError):          # one decision only
        handoff.decline(o["id"], "laptop", now=NOW + 6)


def test_expired_offer_cannot_be_accepted():
    o = handoff.create_offer("desktop", "laptop", [{"kind": "app", "value": "Notepad"}], now=NOW)
    assert handoff.get(o["id"], now=NOW + 601)["status"] == "expired"
    with pytest.raises(handoff.HandoffError):
        handoff.accept(o["id"], "laptop", now=NOW + 601)


def test_decline_and_empty_and_too_many():
    o = handoff.create_offer("desktop", "laptop", [{"kind": "app", "value": "Notepad"}], now=NOW)
    assert handoff.decline(o["id"], "laptop", now=NOW + 1)["status"] == "declined"
    with pytest.raises(handoff.HandoffError):
        handoff.create_offer("desktop", "laptop", [], now=NOW)
    with pytest.raises(handoff.HandoffError):
        handoff.create_offer("desktop", "laptop", [{"kind": "app", "value": "A"}] * 20, now=NOW)
    with pytest.raises(handoff.HandoffError):
        handoff.create_offer("desktop", "desktop", [{"kind": "app", "value": "A"}], now=NOW)


def test_tool_handoff_to_and_status(_env):
    f = _env / "n.txt"
    f.write_text("hi")
    r = handoff_tools.run("handoff_to", {"device": "laptop", "include": [
        "https://example.com/x", str(f), "app:Notepad"]}, "desktop")
    assert r["ok"] and r["status"] == "pending" and len(r["artifacts"]) == 3
    assert all("value" not in a for a in r["artifacts"] if a["kind"] == "file")
    s = handoff_tools.run("handoff_status", {"id": r["id"]}, "desktop")
    assert s["ok"] and s["offer"]["status"] == "pending" and s["offer"]["target"] == "laptop"
    assert handoff_tools.run("handoff_status", {}, "desktop")["offers"][0]["id"] == r["id"]


def test_tool_rejects_unknown_device_and_bad_artifact_and_no_origin():
    assert not handoff_tools.run("handoff_to", {"device": "toaster", "include": ["https://a.example"]}, "desktop")["ok"]
    assert not handoff_tools.run("handoff_to", {"device": "laptop", "include": ["file:///etc/passwd"]}, "desktop")["ok"]
    assert not handoff_tools.run("handoff_to", {"device": "laptop", "include": ["https://a.example"]}, None)["ok"]
    assert not handoff_tools.run("handoff_to", {"device": "laptop", "include": "nope"}, "desktop")["ok"]


def test_offer_result_never_leaks_file_contents(_env):
    f = _env / "n.txt"
    f.write_text("TOPSECRET")
    r = handoff_tools.run("handoff_to", {"device": "laptop", "include": [str(f)]}, "desktop")
    assert r["ok"] and "TOPSECRET" not in json.dumps(r)


def test_risk_and_egress_classification():
    assert "handoff_status" in risk.READ_ONLY_TOOLS and "handoff_to" not in risk.READ_ONLY_TOOLS
    assert "handoff_to" in risk.GATED_BY_DESIGN
    from hub.connectors import egress
    assert egress.BUILTIN_EGRESS["handoff_to"] == "local"
