"""NF-16 multi-device wake arbitration.

Each voice client that hears "hey iris" sends ``wake_claim``; the hub collects claims for a short
window and grants exactly one (``wake_grant``). Claims that arrive after the window closed, but
within a grace period, belong to the same wake event and are denied. In-memory only.
"""
from __future__ import annotations

import asyncio
import math
import time

WINDOW_S = 0.35
GRACE_S = 3.0
RECENT_INPUT_S = 30.0
RECENT_INPUT_BONUS = 0.15


def parse_claim(data: dict) -> dict | None:
    """Validate a wake_claim frame; None if unusable."""
    dev = data.get("device")
    if not isinstance(dev, str) or not dev.strip() or len(dev) > 128:
        return None

    def num(key, default):
        v = data.get(key, default)
        if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v):
            return None
        return float(v)

    score, rms, age = num("score", None), num("rms_dbfs", -90.0), num("last_input_age_s", 3600.0)
    if score is None or rms is None or age is None:
        return None
    return {"device": dev.strip(), "score": min(max(score, 0.0), 1.0),
            "rms_dbfs": min(max(rms, -120.0), 0.0), "last_input_age_s": max(age, 0.0)}


def _weight(c: dict) -> float:
    w = c["score"] + (c["rms_dbfs"] + 90.0) / 90.0 * 0.25
    if c["last_input_age_s"] <= RECENT_INPUT_S:
        w += RECENT_INPUT_BONUS
    return w


class Arbiter:
    def __init__(self, window_s: float = WINDOW_S, grace_s: float = GRACE_S) -> None:
        self.window_s = window_s
        self.grace_s = grace_s
        self._pending: dict[str, tuple[dict, asyncio.Future]] = {}
        self._closes_at = 0.0  # monotonic end of the last decided group's grace period
        self._task: asyncio.Task | None = None

    async def claim(self, claim: dict) -> bool:
        """Resolve True when this claim wins its group, False otherwise."""
        loop = asyncio.get_running_loop()
        if not self._pending and time.monotonic() < self._closes_at:
            return False  # same wake event, already decided
        dev = claim["device"]
        old = self._pending.get(dev)
        if old is not None and not old[1].done():
            old[1].set_result(False)
        fut: asyncio.Future = loop.create_future()
        self._pending[dev] = (claim, fut)
        if self._task is None or self._task.done():
            self._task = loop.create_task(self._decide())
        return await fut

    async def _decide(self) -> None:
        await asyncio.sleep(self.window_s)
        group, self._pending = self._pending, {}
        self._closes_at = time.monotonic() + self.grace_s
        if not group:
            return
        winner = max(group, key=lambda d: (_weight(group[d][0]), d))
        for dev, (_c, fut) in group.items():
            if not fut.done():
                fut.set_result(dev == winner)
