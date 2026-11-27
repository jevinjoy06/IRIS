"""NF-15 R2: repair intents bypass the brain; normal text still reaches it. Fake brain, no model."""
from hub import brain, memory
from hub.agent import triage


def _drain(ws):
    out = []
    while True:
        fr = ws.receive_json()
        out.append(fr)
        if fr.get("type") == "done":
            return out


def test_repair_check_unit():
    hist = [{"role": "user", "content": "hi"}, {"role": "assistant", "content": "It is nine. Sunny later."}]
    r = triage.repair_check("what?", hist)
    assert r["repair"]["action"] == "repeat" and r["text"] == "It is nine. Sunny later."
    assert triage.repair_check("shorter", hist)["text"] == "It is nine."
    assert triage.repair_check("slower", hist)["repair"]["rate_factor"] < 1
    s = triage.repair_check("put that on screen", hist)
    assert s["repair"]["text"].startswith("It is nine")
    assert triage.repair_check("what?", []) is None
    assert triage.repair_check("stop the timer", hist) is None
    assert triage.repair_check("undo that", hist)["text"] == "Nothing to undo."


def test_ws_repeat_skips_brain(client, monkeypatch):
    calls = []

    async def fake_turn(text, ws, **kw):
        calls.append(text)
        await ws.send_json({"type": "token", "text": "Ten o'clock."})
        await ws.send_json({"type": "done"})
        memory.save_turn(kw["session_id"], "user", text)
        memory.save_turn(kw["session_id"], "assistant", "Ten o'clock.")
        return False

    monkeypatch.setattr(brain, "process_turn", fake_turn)
    with client.websocket_connect("/ws") as ws:
        ws.send_json({"type": "hello", "resume": "new", "isolated": True, "label": "repair-test"})
        ws.receive_json()
        ws.send_json({"type": "message", "text": "what is the weather like"})
        _drain(ws)
        ws.send_json({"type": "message", "text": "what?", "origin": "voice"})
        frames = _drain(ws)
    assert calls == ["what is the weather like"]  # the repair never reached the brain
    # a voice-origin turn is acked first (R3-01b), then the repair is answered locally
    assert frames[0]["type"] == "voice_ack"
    assert frames[1] == {"type": "repair", "action": "repeat"}
    assert "".join(f.get("text", "") for f in frames if f["type"] == "token") == "Ten o'clock."


def test_ws_stop_with_no_history_acks_silently(client, monkeypatch):
    async def boom(*a, **k):
        raise AssertionError("brain must not run for a repair")

    monkeypatch.setattr(brain, "process_turn", boom)
    with client.websocket_connect("/ws") as ws:
        ws.send_json({"type": "hello", "resume": "new", "isolated": True, "label": "repair-test2"})
        ws.receive_json()
        ws.send_json({"type": "message", "text": "stop"})
        frames = _drain(ws)
    assert [f["type"] for f in frames] == ["repair", "done"]
