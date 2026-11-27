"""R3-13 adaptive voice output: how loud, how fast and how long IRIS speaks right now.

Pure and local: callers pass the clock and a mic sample array; nothing is stored or sent
except the resulting word cap, which goes to the hub as ``speech_budget``.
"""
from __future__ import annotations

import math
import re
from dataclasses import dataclass
from datetime import datetime

import numpy as np

QUIET_GAIN_DB = -8.0
QUIET_RATE = 0.95
QUIET_WORD_CAP = 25
NOISE_FLOOR_DB, NOISE_CEIL_DB = -60.0, 0.0
NOISE_GAIN_MAX_DB = 6.0
CAP_MIN, CAP_MAX, CAP_DEFAULT = 15, 120, 60
EMA_ALPHA = 0.5
SHORTER_FACTOR, DETAIL_FACTOR = 0.6, 1.5

_QUIET = re.compile(r"^\s*(\d{1,2}):(\d{2})\s*-\s*(\d{1,2}):(\d{2})\s*$")


@dataclass(frozen=True)
class OutputProfile:
    gain_db: float = 0.0
    rate: float = 1.0
    word_cap: int | None = None


def in_quiet_hours(now: datetime, spec: str) -> bool:
    """``"23:00-07:30"`` style window (may wrap midnight). Bad or empty spec is never quiet."""
    m = _QUIET.match(spec or "")
    if not m:
        return False
    a, b = int(m.group(1)) * 60 + int(m.group(2)), int(m.group(3)) * 60 + int(m.group(4))
    if a == b or not (0 <= a < 1440 and 0 <= b <= 1440):
        return False
    cur = now.hour * 60 + now.minute
    return a <= cur < b if a < b else (cur >= a or cur < b)


def noise_gain_db(samples) -> float:
    """Map a non-speech mic window (float samples in -1..1) to a gain in [-6, +6] dB."""
    if samples is None or len(samples) == 0:
        return 0.0
    a = np.asarray(samples, dtype=np.float64)
    rms = float(np.sqrt(np.mean(a * a)))
    db = 20.0 * math.log10(rms) if rms > 0 else NOISE_FLOOR_DB
    db = min(max(db, NOISE_FLOOR_DB), NOISE_CEIL_DB)
    frac = (db - NOISE_FLOOR_DB) / (NOISE_CEIL_DB - NOISE_FLOOR_DB)
    return round(-NOISE_GAIN_MAX_DB + 2 * NOISE_GAIN_MAX_DB * frac, 3)


def time_bucket(now: datetime) -> str:
    h = now.hour
    if h < 6 or h >= 22:
        return "night"
    return "morning" if h < 12 else "afternoon" if h < 18 else "evening"


def _clamp(n: float) -> int:
    return int(min(max(round(n), CAP_MIN), CAP_MAX))


class BrevityLearner:
    """Per-(time bucket, intent class) word cap nudged by "shorter" / "more detail" repairs."""

    def __init__(self) -> None:
        self._caps: dict[tuple[str, str], int] = {}

    def cap(self, bucket: str, intent: str) -> int:
        return self._caps.get((bucket, intent), CAP_DEFAULT)

    def nudge(self, bucket: str, intent: str, kind: str) -> int:
        cur = self.cap(bucket, intent)
        if kind == "shorter":
            target = cur * SHORTER_FACTOR
        elif kind == "more_detail":
            target = cur * DETAIL_FACTOR
        else:
            return cur
        self._caps[(bucket, intent)] = _clamp((1 - EMA_ALPHA) * cur + EMA_ALPHA * target)
        return self._caps[(bucket, intent)]

    def reset(self) -> None:
        self._caps.clear()


def compute_profile(now: datetime, quiet_hours: str = "", noise_samples=None,
                    learned_cap: int | None = None) -> OutputProfile:
    gain, rate, cap = noise_gain_db(noise_samples), 1.0, learned_cap
    if in_quiet_hours(now, quiet_hours):
        gain += QUIET_GAIN_DB
        rate = QUIET_RATE
        cap = QUIET_WORD_CAP if cap is None else min(cap, QUIET_WORD_CAP)
    return OutputProfile(gain_db=round(gain, 3), rate=rate, word_cap=cap)
