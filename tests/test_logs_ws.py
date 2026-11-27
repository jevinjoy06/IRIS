"""Regression: structured log events on the websocket path must never break it
(live e2e found `logs.event(..., name=...)` colliding with the event-name parameter)."""
import time

from hub import logs


def test_event_accepts_name_keyword():
    logs.event("conn.register", device="d1", name="my laptop")  # must not raise TypeError


def test_register_device_with_a_name_keeps_the_socket_alive(client):
    with client.websocket_connect("/ws") as ws:
        ws.send_json({"type": "register_device", "device_id": "dev-ws-1", "device_name": "my laptop"})
        deadline = time.time() + 5
        seen = False
        while time.time() < deadline and not seen:
            seen = any(d.get("device_id") == "dev-ws-1" for d in client.get("/api/devices").json())
            time.sleep(0.05)
        assert seen
        ws.send_json({"type": "register_device", "device_id": "dev-ws-1", "device_name": "renamed"})
        assert any(d.get("device_id") == "dev-ws-1" for d in client.get("/api/devices").json())
