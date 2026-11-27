"""Barge-in detection (P02a): decide, per 20 ms frame, whether the owner is talking over IRIS.

Pure and dependency-light (numpy only). No audio device, no model, no network, no hub
import: the caller supplies, for every frame, the microphone frame, the playback frame IRIS
is emitting at that moment (known exactly, because TTS produced it) and a VAD probability.

Echo floor
    ``floor = max(abs_floor, recent_playback_rms * coupling * 10**(margin_db/20))`` where
    ``recent_playback_rms`` is the mean over the last ``echo_window_ms`` of playback (speaker to
    mic latency and room smear mean the echo lags the reference). A frame is "speech over echo"
    when VAD >= ``vad_threshold`` AND mic RMS > floor.

Modes (chosen per output profile, owner decision D2)
    ``any_speech``  headphones: >= ``min_speech_ms`` of speech over the floor is a barge.
    ``stop_words``  speakers: speech alone never barges. A tiny spotter (injected, e.g. the
                    openWakeWord path for "hey iris" and Moonshine on a 1 s window for the
                    rest) is run on the last second of mic audio, rate limited, only while
                    speech over the floor is present. A barge needs a stop word in its text.

A barge only stops speech and opens the mic. It never confirms anything (see the P02 design).
The detector holds no audio beyond the 1 s spotter window and logs nothing.
"""
from __future__ import annotations

import logging
import math
import re
from collections import deque
from dataclasses import dataclass
from typing import Callable, Optional

import numpy as np

log = logging.getLogger("iris.voice.bargein")

SAMPLE_RATE = 16_000
FRAME_MS = 20
FRAME_SAMPLES = SAMPLE_RATE * FRAME_MS // 1000  # 320

MODES = ("any_speech", "stop_words")
STOP_WORDS = ("stop", "wait", "hey iris", "never mind")

# spotter(audio_float32_mono_16k) -> recognised text (may be empty)
Spotter = Callable[[np.ndarray], str]

_WORD = re.compile(r"[a-z']+")


def rms(frame) -> float:
    a = np.asarray(frame, dtype=np.float64)
    if a.size == 0:
        return 0.0
    return float(np.sqrt(np.mean(a * a)))


def to_db(x: float) -> float:
    return 20.0 * math.log10(x) if x > 0 else -120.0


def match_stop_word(text: str, words=STOP_WORDS) -> Optional[str]:
    """Whole-word / whole-phrase match of a stop word in recognised text, else None."""
    toks = _WORD.findall((text or "").lower())
    joined = " " + " ".join(toks) + " "
    for w in words:
        if f" {w} " in joined:
            return w
    return None


def estimate_coupling(mic, playback) -> float:
    """Calibration helper (P02d): mic RMS / playback RMS while IRIS plays a chime in a quiet room.

    Clamped to [0.01, 4.0] so a failed measurement cannot disable or saturate the floor.
    """
    p = rms(playback)
    if p <= 0:
        return 1.0
    return float(min(max(rms(mic) / p, 0.01), 4.0))


@dataclass(frozen=True)
class BargeEvent:
    reason: str            # "speech" | "stop_word"
    at_ms: int             # detector clock when the barge fired
    onset_ms: int          # detector clock of the first frame of the qualifying speech run
    word: Optional[str] = None


class BargeDetector:
    def __init__(self, mode: str = "any_speech", coupling: float = 0.5, floor_db: float = -50.0,
                 *, margin_db: float = 4.0, min_speech_ms: int = 350, vad_threshold: float = 0.5,
                 echo_window_ms: int = 200, gap_tolerance_ms: int = 40,
                 spotter: Optional[Spotter] = None, spot_interval_ms: int = 200,
                 spot_min_speech_ms: int = 200, stop_words=STOP_WORDS):
        if mode not in MODES:
            raise ValueError(f"mode must be one of {MODES}")
        if mode == "stop_words" and spotter is None:
            raise ValueError("stop_words mode needs a spotter")
        if not (0.0 < coupling <= 8.0):
            raise ValueError("coupling out of range")
        self.mode = mode
        self.coupling = float(coupling)
        self.abs_floor = 10 ** (floor_db / 20.0)
        self._margin = 10 ** (margin_db / 20.0)
        self.min_speech_ms = int(min_speech_ms)
        self.vad_threshold = float(vad_threshold)
        self._echo_frames = max(1, echo_window_ms // FRAME_MS)
        self._gap_frames = gap_tolerance_ms // FRAME_MS
        self._spotter = spotter
        self._spot_interval = int(spot_interval_ms)
        self._spot_min = int(spot_min_speech_ms)
        self._stop_words = tuple(stop_words)
        self.reset()

    def reset(self) -> None:
        """Call at the start of every TTS reply."""
        self._t = 0
        self._pb: deque = deque(maxlen=self._echo_frames)
        self._run_ms = 0
        self._gap = 0
        self._onset = 0
        self._mic_buf: deque = deque(maxlen=1000 // FRAME_MS)
        self._since_spot = 0
        self.fired: Optional[BargeEvent] = None

    def echo_floor(self) -> float:
        level = (sum(self._pb) / len(self._pb)) if self._pb else 0.0
        return max(self.abs_floor, level * self.coupling * self._margin)

    def feed(self, mic_frame, playback_frame, vad_prob: float) -> Optional[BargeEvent]:
        """Process one 20 ms frame. Returns a BargeEvent once (then None until reset())."""
        if self.fired is not None:
            return None
        mic = np.asarray(mic_frame, dtype=np.float32)
        self._pb.append(rms(playback_frame))
        self._mic_buf.append(mic)
        self._t += FRAME_MS
        # Level is smoothed over the last 3 frames so a syllable dip does not break a run.
        recent = np.concatenate(list(self._mic_buf)[-3:])
        over = vad_prob >= self.vad_threshold and rms(recent) > self.echo_floor()
        if over:
            if self._run_ms == 0:
                self._onset = self._t - FRAME_MS
            self._run_ms += FRAME_MS
            self._gap = 0
        elif self._run_ms:
            self._gap += 1
            if self._gap > self._gap_frames:
                self._run_ms = 0
                self._gap = 0
        self._since_spot += FRAME_MS

        if self.mode == "any_speech":
            if self._run_ms >= self.min_speech_ms:
                return self._fire("speech", None)
            return None

        # stop_words: speech alone never barges; ask the spotter on a short window.
        if self._run_ms >= self._spot_min and self._since_spot >= self._spot_interval:
            self._since_spot = 0
            audio = np.concatenate(list(self._mic_buf))
            try:
                text = self._spotter(audio) or ""
            except Exception as e:  # noqa: BLE001 - a broken spotter must fail quiet (no barge), not crash playback
                log.warning("barge spotter failed (%s)", type(e).__name__)
                text = ""
            word = match_stop_word(text, self._stop_words)
            if word:
                return self._fire("stop_word", word)
        return None

    def _fire(self, reason: str, word: Optional[str]) -> BargeEvent:
        self.fired = BargeEvent(reason=reason, at_ms=self._t, onset_ms=self._onset, word=word)
        return self.fired
