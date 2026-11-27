"""Privacy P3 client side: one mic event per wake, no audio or text. Fake WS / fake opener only."""
import asyncio
import json
from unittest.mock import MagicMock

import numpy as np

from tests.test_pipeline_arbitration import FakeWS
from voice import mic_events
from voice.pipeline import Pipeline, PipelineState


def test_url_and_payload_shape():
    assert mic_events.mic_event_url("ws://h:7865/ws") == "http://h:7865/api/privacy/mic_event"
    assert mic_events.mic_event_url("wss://h/ws").startswith("https://h/")
    ev = mic_events.build_event("laptop", 12, True, False)
    assert set(ev) == set(mic_events.FIELDS)


def test_post_sends_only_allowed_fields_with_bearer():
    seen = {}

    class Resp:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def opener(req, timeout):
        seen["req"], seen["timeout"] = req, timeout
        return Resp()

    ev = {**mic_events.build_event("laptop", 5, True, False), "text": "secret words", "audio": b"x"}
    assert mic_events.post_mic_event("ws://h:1/ws", "tok", ev, opener=opener) is True
    body = json.loads(seen["req"].data)
    assert set(body) == set(mic_events.FIELDS)
    assert "secret" not in seen["req"].data.decode()
    assert seen["req"].get_header("Authorization") == "Bearer tok"


def test_post_failure_is_swallowed():
    def boom(req, timeout):
        raise OSError("down")
    assert mic_events.post_mic_event("ws://h/ws", None, {"device": "x"}, opener=boom) is False


def _session(events, ws, transcript="what time is it"):
    p = Pipeline({"device_id": "laptop", "mic_event_sink": events.append})
    p._record_utterance = MagicMock(side_effect=[np.zeros(1600, dtype=np.float32), None])
    t = MagicMock()
    t.transcribe.side_effect = [transcript]
    clock = iter([0.0, 1.0, 1.0, 2.0, 2.0, 100.0, 100.0, 100.0])
    p.clock = lambda: next(clock, 1000.0)
    p._speak_and_wait = MagicMock()
    p._wait_and_flush = MagicMock()
    import websockets
    orig = websockets.connect
    websockets.connect = lambda url, **kw: ws
    try:
        res = asyncio.run(p._active_loop(MagicMock(), MagicMock(), t, MagicMock()))
    finally:
        websockets.connect = orig
    return res


def test_turn_emits_one_event_with_length_only():
    events = []
    ws = FakeWS([{"type": "token", "text": "ok"}, {"type": "done"}])
    assert _session(events, ws) == PipelineState.SLEEPING
    assert events == [{"device": "laptop", "transcript_len": len("what time is it"),
                       "turn_ran": True, "off_record": False}]


def test_wake_without_turn_and_off_record_flag():
    events = []
    ws = FakeWS([{"type": "off_record", "enabled": True}, {"type": "token", "text": "ok"}, {"type": "done"}])
    _session(events, ws, transcript="go off the record")
    assert events[0]["off_record"] is True and events[0]["turn_ran"] is True

    events2 = []
    _session(events2, FakeWS([]), transcript="")
    assert events2 == [{"device": "laptop", "transcript_len": 0, "turn_ran": False, "off_record": False}]


def test_sink_error_does_not_break_session():
    def bad(ev):
        raise RuntimeError("x")
    p = Pipeline({"device_id": "laptop", "mic_event_sink": bad})
    p._emit_mic_event()  # must not raise
