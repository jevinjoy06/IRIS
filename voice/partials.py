"""R3-11a: streaming partial ASR for the voice client ("listen while thinking").

While the owner is speaking, a rolling ``window_s`` (1.5 s) of audio is transcribed every ``interval_s``
(500 ms) and sent to the hub as ``{"type": "partial", "text", "stable_prefix", "seq"}``. The hub only runs
deterministic work on stable partials (R3-11b, ``hub/speculate.py``); no LLM ever sees a partial.

* Everything time-related goes through the injected ``clock`` so tests drive it with fake time.
* Off on battery (Moonshine tiny costs ~60-120 ms per window): ``battery_fn() -> bool`` is re-read at most every
  ``power_check_s``. A machine with no battery (the desktop) is never "on battery". An unknown power state counts
  as plugged in, never as a reason to stay silent forever.
* Partials are never stored here, logged with text, or kept after the utterance: ``finish()`` clears the buffer.
* A transcriber or sender fault never reaches the recording loop.
"""
from __future__ import annotations

import time
from collections import deque
from typing import Callable

import numpy as np

SAMPLE_RATE = 16_000
INTERVAL_S = 0.5
WINDOW_S = 1.5
POWER_CHECK_S = 5.0


def on_battery() -> bool:
    """True only when the machine reports a battery that is discharging. No battery / unknown -> False."""
    try:
        import psutil  # type: ignore
        b = psutil.sensors_battery()
        return bool(b is not None and b.power_plugged is False)
    except Exception:  # noqa: BLE001 - psutil missing or unsupported
        pass
    try:  # Windows without psutil
        import ctypes

        class _Status(ctypes.Structure):
            _fields_ = [("ACLineStatus", ctypes.c_ubyte), ("BatteryFlag", ctypes.c_ubyte),
                        ("BatteryLifePercent", ctypes.c_ubyte), ("SystemStatusFlag", ctypes.c_ubyte),
                        ("BatteryLifeTime", ctypes.c_ulong), ("BatteryFullLifeTime", ctypes.c_ulong)]
        st = _Status()
        if ctypes.windll.kernel32.GetSystemPowerStatus(ctypes.byref(st)):  # type: ignore[attr-defined]
            return st.ACLineStatus == 0 and st.BatteryFlag not in (128, 255)  # 128 = no battery, 255 = unknown
    except Exception:  # noqa: BLE001
        pass
    return False


def stable_prefix(prev: list[str], cur: list[str]) -> str:
    """Longest common word prefix of two consecutive partials (what the recogniser stopped changing)."""
    out = []
    for a, b in zip(prev, cur):
        if a.lower().strip(".,!?") != b.lower().strip(".,!?"):
            break
        out.append(b)
    return " ".join(out)


class PartialEmitter:
    def __init__(self, transcribe: Callable[[np.ndarray], str], send: Callable[[dict], None], *,
                 clock: Callable[[], float] = time.monotonic, interval_s: float = INTERVAL_S,
                 window_s: float = WINDOW_S, battery_fn: Callable[[], bool] | None = None,
                 allow_on_battery: bool = False, power_check_s: float = POWER_CHECK_S) -> None:
        self.transcribe = transcribe
        self.send = send
        self.clock = clock
        self.interval_s = interval_s
        self.window_samples = int(window_s * SAMPLE_RATE)
        self.battery_fn = battery_fn or on_battery
        self.allow_on_battery = allow_on_battery
        self.power_check_s = power_check_s
        self._buf: deque = deque()
        self._buf_len = 0
        self._speech = False
        self._last_emit: float | None = None
        self._prev: list[str] = []
        self._seq = 0
        self._power_at: float | None = None
        self._enabled = True
        self.sent = 0

    # ------------------------------------------------------------------ gate
    def enabled(self) -> bool:
        now = self.clock()
        if self.allow_on_battery:
            return True
        if self._power_at is None or now - self._power_at >= self.power_check_s:
            self._power_at = now
            try:
                self._enabled = not self.battery_fn()
            except Exception:  # noqa: BLE001 - cannot tell: treat as plugged in
                self._enabled = True
        return self._enabled

    # -------------------------------------------------------------- utterance
    def start(self) -> None:
        self._buf.clear()
        self._buf_len = 0
        self._speech = False
        self._last_emit = None
        self._prev = []
        self._seq = 0

    def finish(self) -> None:
        """End of the utterance: drop every sample and word. Nothing is kept."""
        self.start()

    def feed(self, frame: np.ndarray, is_speech: bool) -> None:
        """Called for every VAD frame while recording. Cheap unless a tick is due."""
        if not self.enabled():
            return
        self._buf.append(frame)
        self._buf_len += len(frame)
        while self._buf_len - len(self._buf[0]) >= self.window_samples:
            self._buf_len -= len(self._buf.popleft())
        if is_speech and not self._speech:
            self._speech = True
            self._last_emit = self.clock()       # the first partial comes one interval after speech begins
        if not self._speech or self._last_emit is None:
            return
        now = self.clock()
        if now - self._last_emit < self.interval_s:
            return
        self._last_emit = now
        self._emit()

    def _emit(self) -> None:
        audio = np.concatenate(list(self._buf)).astype(np.float32)[-self.window_samples:] / 32_768.0
        try:
            text = (self.transcribe(audio) or "").strip()
        except Exception as exc:  # noqa: BLE001 - a partial is a nicety
            print(f"[partial] transcribe failed ({type(exc).__name__})")
            return
        if not text:
            return
        words = text.split()
        sp = stable_prefix(self._prev, words)
        self._prev = words
        self._seq += 1
        try:
            self.send({"type": "partial", "text": text[:500], "stable_prefix": sp[:500], "seq": self._seq})
            self.sent += 1
        except Exception as exc:  # noqa: BLE001
            print(f"[partial] send failed ({type(exc).__name__})")
