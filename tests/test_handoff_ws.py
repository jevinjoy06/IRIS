"""R2-01 H2: handoff WebSocket protocol, driven with fake sockets (no network, temp DB, temp files)."""
import asyncio
import base64
import hashlib

import pytest

from hub import conversation, devices, handoff, handoff_ws
from hub.conversation import Conversation
from hub.tools import handoff_tools


class FakeWS:
    def __init__(self):
        self.sent = []
        self.dead = False

    async def send_json(self, msg):
        if self.dead:
            raise RuntimeError("closed")
        self.sent.append(msg)

    def types(self):
        return [m["type"] for m in self.sent]


def run(coro):
    return asyncio.run(coro)


@pytest.fixture(autouse=True)
def _env(temp_db, tmp_path):
    root = tmp_path / "docs"
    root.mkdir()
    handoff.ROOTS = [root]
    devices.reset_for_tests()
    conversation._live.clear()
    conversation._by_ws.clear()
    desk, lap = FakeWS(), FakeWS()
    devices.register_chat("desktop", "Desktop", desk, is_local=False)
    devices.register_chat("laptop", "Laptop", lap, is_local=False)
    yield root, desk, lap
    handoff.ROOTS = None
    devices.reset_for_tests()
    conversation._live.clear()
    conversation._by_ws.clear()


def _offer(items):
    return handoff.create_offer("desktop", "laptop", items)


def test_offer_frame_hides_file_path(_env):
    root, desk, lap = _env
    f = root / "a.txt"
    f.write_text("hello")
    o = _offer([str(f), "https://example.com", "app:Notepad"])
    assert run(handoff_ws.deliver_offer(o)) is True
    fr = lap.sent[0]
    assert fr["type"] == "handoff_offer" and fr["id"] == o["id"] and fr["from"] == "desktop"
    file_art = next(a for a in fr["artifacts"] if a["kind"] == "file")
    assert "value" not in file_art and file_art["name"] == "a.txt" and file_art["size"] == 5
    assert str(root) not in repr(fr)


def test_offer_to_disconnected_device_is_false(_env):
    o = _offer(["https://example.com"])
    devices.unregister_chat(_env[2])
    assert run(handoff_ws.deliver_offer(o)) is False


def test_schedule_offer_without_loop_is_noop(_env):
    handoff_ws.schedule_offer(_offer(["https://example.com"]))   # must not raise


def test_tool_pushes_offer_inside_loop(_env):
    root, desk, lap = _env
    handoff_tools.RESOLVE = lambda ref: (ref, None)

    async def go():
        out = handoff_tools.run("handoff_to", {"device": "laptop", "include": ["https://example.com"]}, "desktop")
        await asyncio.sleep(0.05)
        return out
    try:
        out = run(go())
    finally:
        handoff_tools.RESOLVE = handoff_tools._resolve
    assert out["ok"] and lap.types() == ["handoff_offer"]


def test_accept_sends_items_and_file_chunks_with_matching_hash(_env):
    root, desk, lap = _env
    data = bytes(range(256)) * 1200          # 307200 bytes -> 4 chunks of 96 KiB
    f = root / "big.bin"
    f.write_bytes(data)
    o = _offer([str(f), "https://example.com", "app:Notepad"])
    run(handoff_ws.dispatch(lap, {"type": "handoff_accept", "id": o["id"]}, {}))
    kinds = lap.types()
    assert kinds[0] == "handoff_result" and lap.sent[0]["status"] == "accepted"
    items = next(m for m in lap.sent if m["type"] == "handoff_items")["items"]
    assert {"kind": "url", "value": "https://example.com"} in items and {"kind": "app", "value": "Notepad"} in items
    start = next(m for m in lap.sent if m["type"] == "handoff_file_start")
    chunks = [m for m in lap.sent if m["type"] == "handoff_file_chunk"]
    assert start["chunks"] == len(chunks) == 4 and "handoff_file_end" in kinds
    body = b"".join(base64.b64decode(c["data"]) for c in sorted(chunks, key=lambda c: c["seq"]))
    assert body == data and hashlib.sha256(body).hexdigest() == start["sha256"]
    assert all(len(c["data"]) < handoff_ws.CHUNK_BYTES * 2 for c in chunks)
    assert desk.sent[-1] == {"type": "handoff_result", "id": o["id"], "status": "accepted"}
    assert handoff.get(o["id"])["status"] == "accepted"


def test_decline_sends_nothing_else(_env):
    root, desk, lap = _env
    o = _offer(["https://example.com"])
    run(handoff_ws.dispatch(lap, {"type": "handoff_decline", "id": o["id"]}, {}))
    assert lap.types() == ["handoff_result"] and lap.sent[0]["status"] == "declined"
    assert handoff.get(o["id"])["status"] == "declined"


def test_wrong_device_cannot_answer(_env):
    root, desk, lap = _env
    o = _offer(["https://example.com"])
    run(handoff_ws.dispatch(desk, {"type": "handoff_accept", "id": o["id"]}, {}))
    assert desk.types() == ["error"] and handoff.get(o["id"])["status"] == "pending"
    assert "handoff_items" not in lap.types()


def test_double_accept_and_unknown_id_and_bad_frames(_env):
    root, desk, lap = _env
    o = _offer(["https://example.com"])
    run(handoff_ws.dispatch(lap, {"type": "handoff_accept", "id": o["id"]}, {}))
    n = len(lap.sent)
    run(handoff_ws.dispatch(lap, {"type": "handoff_accept", "id": o["id"]}, {}))
    assert lap.sent[n]["type"] == "error" and lap.types().count("handoff_items") == 1
    run(handoff_ws.dispatch(lap, {"type": "handoff_accept", "id": "nope"}, {}))
    run(handoff_ws.dispatch(lap, {"type": "handoff_accept", "id": 5}, {}))
    run(handoff_ws.dispatch(lap, {"type": "handoff_accept"}, {}))
    assert lap.types()[n:] == ["error"] * 4


def test_expired_offer_cannot_be_accepted(_env):
    root, desk, lap = _env
    o = handoff.create_offer("desktop", "laptop", ["https://example.com"], now=1.0)   # long expired
    run(handoff_ws.dispatch(lap, {"type": "handoff_accept", "id": o["id"]}, {}))
    assert lap.types() == ["error"] and "expired" in lap.sent[0]["text"]


def test_file_changed_after_offer_is_not_sent(_env):
    root, desk, lap = _env
    f = root / "a.txt"
    f.write_text("one")
    o = _offer([str(f)])
    f.write_text("two!")
    run(handoff_ws.dispatch(lap, {"type": "handoff_accept", "id": o["id"]}, {}))
    assert "handoff_file_chunk" not in lap.types() and lap.types()[-1] == "error"
    assert "changed" in lap.sent[-1]["text"]


def test_file_moved_outside_roots_is_not_sent(_env, tmp_path):
    root, desk, lap = _env
    f = root / "a.txt"
    f.write_text("one")
    o = _offer([str(f)])
    handoff.ROOTS = [tmp_path / "elsewhere"]          # allowlist shrinks between offer and accept
    run(handoff_ws.dispatch(lap, {"type": "handoff_accept", "id": o["id"]}, {}))
    assert "handoff_file_chunk" not in lap.types() and lap.types()[-1] == "error"


def test_accept_moves_audio_and_next_turn_elsewhere_resets(_env):
    root, desk, lap = _env
    conv = Conversation("s1", "owner")
    conv.sockets = {desk: "Desktop", lap: "Laptop"}
    conversation._by_ws.update({desk: conv, lap: conv})
    conv.fan.origin = desk
    o = _offer(["https://example.com"])
    run(handoff_ws.dispatch(lap, {"type": "handoff_accept", "id": o["id"]}, {}))
    assert conv.audio_ws is lap
    desk.sent.clear()
    lap.sent.clear()
    run(conv.fan.send_json({"type": "audio", "data": "x"}))
    assert [m["type"] for m in lap.sent] == ["audio"] and desk.sent == []
    assert conv.try_begin_turn(desk) is None and conv.audio_ws is None
    lap.sent.clear()
    run(conv.fan.send_json({"type": "audio", "data": "y"}))
    assert lap.sent == [] and desk.sent[-1]["type"] == "audio"


def test_dead_target_does_not_raise(_env):
    root, desk, lap = _env
    o = _offer(["https://example.com", "app:Notepad"])
    lap.dead = True
    run(handoff_ws.dispatch(lap, {"type": "handoff_accept", "id": o["id"]}, {}))   # must not raise


def test_items_and_files_go_to_the_device_agent_when_it_is_connected(_env):
    root, desk, lap = _env
    f = root / "a.txt"
    f.write_text("hello")
    agent = FakeWS()
    devices.register_agent("laptop", "Laptop", agent)
    o = _offer([str(f), "https://example.com"])
    run(handoff_ws.dispatch(lap, {"type": "handoff_accept", "id": o["id"]}, {}))
    assert lap.types() == ["handoff_result"]                      # the chat socket only sees the result
    assert agent.types()[0] == "handoff_items" and "handoff_file_start" in agent.types()
    assert agent.types()[-1] == "handoff_file_end"


@pytest.mark.parametrize("how", ["voice grant", "voice socket", "spoken frame"])
def test_a_voice_socket_cannot_accept_a_handoff_but_can_decline_it(_env, how):
    from types import SimpleNamespace

    from hub import pending_confirmations

    _root, _desk, lap = _env
    o = _offer(["https://example.com"])
    lap.state = SimpleNamespace(principal=SimpleNamespace(component="voice" if how == "voice grant" else "app"))
    if how == "voice socket":
        pending_confirmations.mark_voice_socket(lap)
    spoken = {"origin": "voice"} if how == "spoken frame" else {}
    run(handoff_ws.dispatch(lap, {"type": "handoff_accept", "id": o["id"], **spoken}, {}))
    assert lap.types() == ["error"] and "by voice" in lap.sent[0]["text"]
    run(handoff_ws.dispatch(lap, {"type": "handoff_decline", "id": o["id"], **spoken}, {}))
    assert lap.sent[-1] == {"type": "handoff_result", "id": o["id"], "status": "declined"}


@pytest.mark.parametrize("first", [{"type": "hello", "role": "voice"}, {"type": "hello", "role": "voice_idle"},
                                   {"type": "message", "text": "hi", "origin": "voice"}])
def test_the_hub_remembers_that_a_socket_said_it_is_voice(client, monkeypatch, first):
    from hub import brain, pending_confirmations, server

    async def fake_turn(text, ws, **_kw):
        await ws.send_json({"type": "done"})
        return False

    async def no_ack(ws):
        return None

    marked = []
    monkeypatch.setattr(brain, "process_turn", fake_turn)
    monkeypatch.setattr(server, "_send_voice_ack", no_ack)
    monkeypatch.setattr(pending_confirmations, "mark_voice_socket", lambda ws: marked.append(ws))
    with client.websocket_connect("/ws") as ws:
        ws.send_json({"type": "hello", "resume": "new"})
        ws.send_json(first)
        answer = "done" if first["type"] == "message" else "hello_ack"      # the hub has read the frame by then
        for _ in range(40):
            if ws.receive_json().get("type") == answer:
                break
    assert marked
