"""NF-17 E1: earcons are deterministic, bounded, cached, and silent without a player."""
import io
import wave

import numpy as np
import pytest

from voice import earcons


@pytest.mark.parametrize("name", earcons.NAMES)
def test_synth_shape_and_range(name):
    s = earcons.synth(name)
    assert s.dtype == np.float32 and s.ndim == 1
    assert 0.09 < len(s) / earcons.SAMPLE_RATE < 0.5
    assert 0.05 < float(np.max(np.abs(s))) <= 0.3
    assert abs(float(s[0])) < 1e-3 and abs(float(s[-1])) < 1e-2  # no clicks


def test_cached_and_read_only():
    assert earcons.synth("done") is earcons.synth("done")
    with pytest.raises(ValueError):
        earcons.synth("done")[0] = 1.0


def test_unknown_name():
    with pytest.raises(ValueError):
        earcons.synth("nope")


def test_wav_is_valid():
    with wave.open(io.BytesIO(earcons.wav_bytes("wake"))) as w:
        assert (w.getnchannels(), w.getsampwidth(), w.getframerate()) == (1, 2, earcons.SAMPLE_RATE)
        assert w.getnframes() == len(earcons.synth("wake"))


def test_play_uses_injected_player_and_swallows_errors():
    got = []
    e = earcons.Earcons(lambda s, r: got.append((len(s), r)))
    assert e.play("error") and got and got[0][1] == earcons.SAMPLE_RATE

    def boom(s, r):
        raise RuntimeError("no device")

    assert earcons.Earcons(boom).play("wake") is False


def test_no_player_or_disabled_is_noop():
    assert earcons.Earcons().play("wake") is False
    assert earcons.Earcons(lambda s, r: 1 / 0, enabled=False).play("wake") is False
