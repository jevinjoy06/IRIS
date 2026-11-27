"""Shared websocket assertions."""


def assert_open(ws, agent=False):
    """The hub accepts a socket and only then closes it with 4401/4403, so merely connecting proves
    nothing. Send a frame the hub answers on every path and wait for that answer: a closed socket
    raises WebSocketDisconnect from receive_json."""
    ws.send_json([1])  # not a JSON object -> both /ws and /ws/agent reply "Malformed message"
    for _ in range(6):  # tolerate unsolicited frames (snapshots, state) sent first
        frame = ws.receive_json()
        if frame.get("type") == "error" and "Malformed message" in frame.get("text", ""):
            return
    raise AssertionError("hub never answered a malformed frame on an open socket")
