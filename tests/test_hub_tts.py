"""hub/tts.py: speech cleanup, length cap, empty no-op, locked model load (fake Kokoro, no model files)."""
import threading
import time
import types

import numpy as np

from hub import tts


class FakeKokoro:
    calls: list = []

    def create(self, text, voice, speed, lang):
        FakeKokoro.calls.append(text)
        return np.zeros(240, dtype=np.float32), 24000


def _patch(monkeypatch):
    FakeKokoro.calls = []
    monkeypatch.setattr(tts, "_kokoro", FakeKokoro())


def test_markup_stripped_before_synthesis(monkeypatch):
    _patch(monkeypatch)
    out = tts.synthesize_wav("**Bold** see https://x.io/a \U0001F600 ok")
    assert out[:4] == b"RIFF"
    spoken = FakeKokoro.calls[0]
    assert "*" not in spoken and "http" not in spoken and "\U0001F600" not in spoken


def test_empty_or_unspeakable_is_noop(monkeypatch):
    _patch(monkeypatch)
    assert tts.synthesize_wav("") == b""
    assert tts.synthesize_wav("   ") == b""
    assert tts.synthesize_wav("\U0001F600 ...") == b""
    assert FakeKokoro.calls == []


def test_length_capped(monkeypatch):
    _patch(monkeypatch)
    tts.synthesize_wav("word " * 1000)
    assert len(FakeKokoro.calls[0]) <= tts.MAX_CHARS


def test_load_is_locked_single_instance(monkeypatch):
    monkeypatch.setattr(tts, "_kokoro", None)
    made = []

    class Slow(FakeKokoro):
        def __init__(self, *a):
            time.sleep(0.05)
            made.append(1)

    monkeypatch.setitem(__import__("sys").modules, "kokoro_onnx", types.SimpleNamespace(Kokoro=Slow))
    ts = [threading.Thread(target=tts._load) for _ in range(5)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert len(made) == 1
