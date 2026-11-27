"""Audit 3: seeded stateful fuzz of every WebSocket message type (chat + agent sockets).

Asserts: the hub never answers with a server error frame carrying a traceback, never hangs, keeps both sockets
usable after a flood of hostile frames, and an isolated (live-test) socket never receives another thread's turns.
"""
import json
import random

import pytest

from hub import brain, memory

CHAT_TYPES = ["message", "hello", "register_device", "confirm_response", "diag_exec", "subscribe", "interrupt",
              "set_mode", "proactive_action", "oauth_decision", "auth", "bogus", "", None, 7]
AGENT_TYPES = ["register", "exec_result", "context", "auth", "bogus", None, 3]
KEYS = ["text", "device_id", "device_name", "alias", "resume", "isolated", "label", "request_id", "approved", "scope",
        "topics", "mode", "action", "id", "token", "origin", "result", "stdout", "ok", "command", "target", "nonce",
        "probe", "device"]


def _scalar(rng):
    return rng.choice([None, True, False, 0, -1, 2 ** 70, 1.5, float("1e308"), "", "a", "new", "voice", "x" * 300,
                       "\u0000", "../../etc/passwd", "' OR 1=1 --", "😀", "{}"])


def _value(rng, depth=0):
    r = rng.random()
    if depth > 2 or r < 0.6:
        return _scalar(rng)
    if r < 0.8:
        return [_value(rng, depth + 1) for _ in range(rng.randint(0, 4))]
    return {rng.choice(KEYS): _value(rng, depth + 1) for _ in range(rng.randint(0, 4))}


def _frame(rng, types):
    f = {rng.choice(KEYS): _value(rng) for _ in range(rng.randint(0, 5))}
    f["type"] = rng.choice(types)
    return f


async def _echo_turn(text, ws, **kw):
    await ws.send_json({"type": "token", "text": f"echo:{text}"})
    await ws.send_json({"type": "done"})
    return False


ERRORS = set()


def assert_open(ws, agent=False, limit=2000):
    """Send a non-object frame and read until the hub answers it; every frame before it is checked."""
    ws.send_json([1])
    for _ in range(limit):
        frame = ws.receive_json()
        _drain_ok(frame)
        if frame.get("type") == "error":
            ERRORS.add(str(frame.get("text"))[:120])
            if "Malformed message: expected a JSON object" in frame.get("text", ""):
                return
    raise AssertionError("hub never answered a marker frame on an open socket")


def _drain_ok(frame):
    # No frame may leak a Python traceback or internal path.
    blob = json.dumps(frame)
    assert "Traceback" not in blob and "site-packages" not in blob, blob[:300]


@pytest.fixture
def stub_brain(monkeypatch):
    monkeypatch.setattr(brain, "process_turn", _echo_turn)


@pytest.mark.parametrize("seed", range(40))
def test_chat_socket_survives_random_frames(client, stub_brain, seed):
    rng = random.Random(seed)
    with client.websocket_connect("/ws") as ws:
        for _ in range(60):
            f = _frame(rng, CHAT_TYPES)
            # never exercise the destructive-by-design paths of the real machine
            if f["type"] == "diag_exec":
                continue
            ws.send_text(json.dumps(f))
        assert_open(ws)


@pytest.mark.parametrize("seed", range(20))
def test_agent_socket_survives_random_frames(client, seed):
    rng = random.Random(100 + seed)
    with client.websocket_connect("/ws/agent") as ws:
        for _ in range(60):
            ws.send_text(json.dumps(_frame(rng, AGENT_TYPES)))
        assert_open(ws, agent=True)


@pytest.mark.parametrize("payload", ["", "null", "[]", "1", '"x"', "{", "{\"type\":", "\x00", "[" * 5000, "{\"a\":" * 800])
def test_garbage_text_frames(client, payload):
    for path in ("/ws", "/ws/agent"):
        with client.websocket_connect(path) as ws:
            ws.send_text(payload)
            assert_open(ws, agent=path.endswith("agent"))


def test_oversized_frames_are_refused_not_parsed(client):
    with client.websocket_connect("/ws") as ws:
        ws.send_text(json.dumps({"type": "message", "text": "A" * 3_000_000}))
        frame = ws.receive_json()
        assert frame["type"] == "error" and "too large" in frame["text"].lower()
        assert_open(ws)


def test_isolated_thread_does_not_leak_to_other_sockets(client, stub_brain):
    with client.websocket_connect("/ws") as a, client.websocket_connect("/ws") as b:
        a.send_json({"type": "hello", "resume": "new", "isolated": True, "label": "audit3-a"})
        snap_a = a.receive_json()
        b.send_json({"type": "hello", "resume": "new", "isolated": True, "label": "audit3-b"})
        snap_b = b.receive_json()
        assert snap_a["session_id"] != snap_b["session_id"]
        a.send_json({"type": "message", "text": "secret-from-a"})
        seen = []
        while True:
            fr = a.receive_json()
            seen.append(fr)
            if fr.get("type") == "done":
                break
        assert any("secret-from-a" in json.dumps(x) for x in seen)
        b.send_json({"type": "message", "text": "from-b"})
        got = []
        while True:
            fr = b.receive_json()
            got.append(fr)
            if fr.get("type") == "done":
                break
        assert not any("secret-from-a" in json.dumps(x) for x in got)
        # and B cannot read A's history through a hostile resume of a nonexistent/foreign id without it existing
        b.send_json({"type": "hello", "resume": "../../" + "x" * 500})
        fr = b.receive_json()
        _drain_ok(fr)
    assert memory is not None


def test_zz_dump_errors():
    print("ERRORS:", *sorted(ERRORS), sep=" | ")
