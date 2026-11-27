"""NF-16 W1: the hub grants exactly one of two simultaneous wake claims (fake sockets, no model)."""
from hub import server, voice_arbiter


def test_two_claims_one_grant(client, monkeypatch):
    monkeypatch.setattr(server, "_wake_arbiter", voice_arbiter.Arbiter(window_s=0.1, grace_s=0.5))
    with client.websocket_connect("/ws") as a, client.websocket_connect("/ws") as b:
        a.send_json({"type": "wake_claim", "device": "laptop", "score": 0.6})
        b.send_json({"type": "wake_claim", "device": "desktop", "score": 0.9})
        ga, gb = a.receive_json(), b.receive_json()
    assert ga["type"] == gb["type"] == "wake_grant"
    assert (ga["granted"], gb["granted"]) == (False, True)


def test_bad_claim_gets_error(client):
    with client.websocket_connect("/ws") as ws:
        ws.send_json({"type": "wake_claim", "device": "x", "score": "loud"})
        assert ws.receive_json()["type"] == "error"
