"""NF-17 earcons: five short procedurally synthesised cues (no licensed audio).

``synth(name)`` returns float32 mono samples at ``SAMPLE_RATE``; ``wav_bytes(name)`` is the cached
16-bit WAV (for the GUI client or a file); ``Earcons.play`` plays through an injectable player so
tests never touch a sound device.
"""
from __future__ import annotations

import io
import wave
from functools import lru_cache
from typing import Callable

import numpy as np

SAMPLE_RATE = 24_000
NAMES = ("wake", "end", "working", "done", "error")

# name -> list of (freq_hz, seconds); a tiny arpeggio each.
_NOTES: dict[str, list[tuple[float, float]]] = {
    "wake": [(660.0, 0.07), (880.0, 0.09)],
    "end": [(880.0, 0.06), (660.0, 0.08)],
    "working": [(520.0, 0.05), (520.0, 0.05)],
    "done": [(660.0, 0.06), (880.0, 0.06), (1100.0, 0.10)],
    "error": [(330.0, 0.12), (247.0, 0.18)],
}
_GAIN = 0.25


@lru_cache(maxsize=None)
def synth(name: str) -> np.ndarray:
    if name not in _NOTES:
        raise ValueError(f"unknown earcon {name!r}; expected one of {NAMES}")
    parts = []
    for freq, secs in _NOTES[name]:
        n = int(SAMPLE_RATE * secs)
        t = np.arange(n) / SAMPLE_RATE
        env = np.minimum(1.0, np.minimum(t / 0.005, (secs - t) / 0.02))  # click-free attack/release
        parts.append(np.sin(2 * np.pi * freq * t) * np.clip(env, 0.0, 1.0))
    out = (np.concatenate(parts) * _GAIN).astype(np.float32)
    out.setflags(write=False)
    return out


@lru_cache(maxsize=None)
def wav_bytes(name: str) -> bytes:
    pcm = (synth(name) * 32767).astype("<i2")
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(SAMPLE_RATE)
        w.writeframes(pcm.tobytes())
    return buf.getvalue()


class Earcons:
    """Play earcons through ``player(samples, sample_rate)``; with no player every call is a no-op."""

    def __init__(self, player: Callable[[np.ndarray, int], None] | None = None, enabled: bool = True) -> None:
        self.player = player
        self.enabled = enabled

    def play(self, name: str) -> bool:
        if not self.enabled or self.player is None:
            return False
        try:
            self.player(synth(name), SAMPLE_RATE)
        except Exception as exc:  # noqa: BLE001 - a missing speaker must never break the voice turn
            print(f"[earcon] {name} not played: {exc}")
            return False
        return True


def sounddevice_player(samples: np.ndarray, rate: int) -> None:
    import sounddevice as sd  # type: ignore
    sd.play(samples, rate)
