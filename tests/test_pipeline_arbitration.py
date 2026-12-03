"""NF-16 W2 / NF-17 / NF-15 client side: fake WS and fake TTS only (no mic, no speaker, no hub)."""
import asyncio
import json
from unittest.mock import MagicMock

import numpy as np

from voice.pipeline import Pipeline, PipelineState, claim_wake


class FakeWS:
    def __init__(self, replies, hang=False):
        self.sent, self._replies, self._hang = [], list(replies), hang

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def send(self, raw):
        self.sent.append(json.loads(raw))

    def __aiter__(self):
        return self._gen()

    async def _gen(self):
        if self._hang:
            await asyncio.sleep(10)
        for r in self._replies:
            yield json.dumps(r)


def _connect(ws):
    return lambda url, **kw: ws


def run(c):
    return asyncio.run(c)


CLAIM = {"device": "laptop", "score": 0.9, "rms_dbfs": -30.0, "last_input_age_s": 5.0}


def test_claim_granted():
    ws = FakeWS([{"type": "wake_grant", "granted": True}])
    assert run(claim_wake("ws://x", "tok", CLAIM, connect=_connect(ws))) is True
    assert ws.sent[0] == {"type": "auth", "token": "tok"} and ws.sent[1] == {"type": "hello", "role": "voice_idle"}
    assert ws.sent[2]["type"] == "wake_claim" and ws.sent[2]["device"] == "laptop"


def test_claim_denied():
    ws = FakeWS([{"type": "wake_grant", "granted": False}])
    assert run(claim_wake("ws://x", None, CLAIM, connect=_connect(ws))) is False


def test_timeout_falls_through_and_answers():
    ws = FakeWS([], hang=True)
    assert run(claim_wake("ws://x", None, CLAIM, connect=_connect(ws), timeout=0.05)) is True


def test_unreachable_hub_answers_alone():
    def boom(url, **kw):
        raise OSError("no route")

    assert run(claim_wake("ws://x", None, CLAIM, connect=boom)) is True


def _sleeping(arbiter):
    p = Pipeline({"wake_arbiter": arbiter, "device_id": "laptop"})
    stream = MagicMock()
    stream.read.return_value = (np.zeros(1280, dtype=np.int16), None)
    oww = MagicMock()
    scores = iter([0.9, 0.9, 0.9])
    oww.predict.side_effect = lambda a: None
    oww.prediction_buffer = MagicMock()
    oww.prediction_buffer.__getitem__.side_effect = lambda k: [next(scores)]
    return p, stream, oww


def test_denied_wake_plays_nothing_and_keeps_sleeping_until_granted():
    answers = iter([False, True])
    seen = []

    def arbiter(claim):
        seen.append(claim)
        return next(answers)

    p, stream, oww = _sleeping(arbiter)
    tts = MagicMock()
    assert p._sleeping_loop(stream, oww, MagicMock(), MagicMock(), tts) == PipelineState.ACTIVE
    assert len(seen) == 2 and seen[0]["device"] == "laptop" and seen[0]["score"] > 0.5
    tts.speak.assert_called_once_with("Yes")  # only the granted wake produced a cue


def test_all_denied_never_speaks():
    p, stream, oww = _sleeping(lambda c: False)
    tts = MagicMock()
    stream.read.side_effect = [(np.zeros(1280, dtype=np.int16), None)] * 2 + [EOFError()]
    try:
        p._sleeping_loop(stream, oww, MagicMock(), MagicMock(), tts)
    except EOFError:
        pass
    tts.speak.assert_not_called()


def test_wake_phrase_unchanged():
    assert Pipeline({})._wake_word_key == "iris"


def _turn(frames, tts, **cfg):
    p = Pipeline(cfg)
    ws = MagicMock()

    async def send(raw):
        return None

    ws.send = send

    async def it():
        for f in frames:
            yield json.dumps(f)

    ws.__aiter__ = lambda self: it()
    return p, run(p._send_and_speak("hi", tts, ws))


def test_progress_frame_is_spoken_immediately_once():
    tts = MagicMock()
    _, ok = _turn([{"type": "progress", "text": "Checking your calendar."},
                   {"type": "token", "text": "Done."}, {"type": "done"}], tts)
    assert ok
    assert [c.args[0] for c in tts.speak.call_args_list] == ["Checking your calendar.", "Done."]


def test_repair_slower_sets_rate_and_stop_silences():
    tts = MagicMock()
    p, _ = _turn([{"type": "repair", "action": "slower", "rate_factor": 0.8},
                  {"type": "token", "text": "Okay, slower."}, {"type": "done"}], tts)
    tts.set_rate.assert_called_with(140)
    tts2 = MagicMock()
    _turn([{"type": "repair", "action": "stop"}, {"type": "done"}], tts2)
    tts2.stop.assert_called_once()
    tts2.speak.assert_not_called()


def test_error_is_spoken_and_plays_error_earcon():
    played = []
    tts = MagicMock()
    p = Pipeline({"earcon_player": lambda s, r: played.append(len(s))})
    ws = MagicMock()

    async def send(raw):
        return None

    ws.send = send

    async def it():
        yield json.dumps({"type": "error", "text": "Google token expired; reconnect in Connections"})

    ws.__aiter__ = lambda self: it()
    assert run(p._send_and_speak("hi", tts, ws)) is False
    assert played and "token expired" in tts.speak.call_args.args[0]


def test_wake_earcon_replaces_yes_when_player_wired():
    played = []
    p = Pipeline({"earcon_player": lambda s, r: played.append(1)})
    tts = MagicMock()
    stream = MagicMock()
    p._wake_cue(tts, stream)
    assert played and not tts.speak.called
