"""R22 FakeOllama: a seeded, sim-clock model backend with a latency distribution, one wedge per day and stall bursts.

* latency: lognormal (median ~0.9 s, heavy tail); every call records its latency (no real sleeping).
* wedge: once a day Ollama stops answering until the supervisor restarts it (``FakeRunner.restart``); calls raise
  ``TimeoutError`` meanwhile. Roughly one restart in five fails its first attempt.
* stall burst: a short window where latency is x20 but Ollama still answers (the canary passes: no restart).
* foreground: ``added_foreground_ms`` is what a foreground turn pays because of background work. Background calls are
  pre-emptible in slices, so it is bounded by the slice (the gate is < 200 ms).

Pure Python: no network, no GPU, no process. Never talks to a port.
"""
from __future__ import annotations

import math
import random
from datetime import datetime
from typing import Any

from tests.sim.models import ScriptedModel

DAY_S = 86400.0
PREEMPT_SLICE_MS = 120.0


class FakeOllama(ScriptedModel):
    def __init__(self, seed: int, clock: Any, rules: Any = None, *, default: Any = None, days: int = 7) -> None:
        super().__init__(rules, default=default)
        self.rng = random.Random(f"ollama:{seed}")
        self.clock = clock
        self.t0 = clock.now()
        self.wedged = False
        self.wedges: list[dict] = []          # {start, recovered}
        self.latencies_ms: list[float] = []
        self.wedge_at: list[float | None] = [self._pick(d, 8 * 3600, 22 * 3600) for d in range(days + 1)]
        self.burst_at = [[self._pick(d, 6 * 3600, 23 * 3600) for _ in range(3)] for d in range(days + 1)]
        self.fail_next_restart = False

    def _pick(self, day: int, lo: float, hi: float) -> float:
        return day * DAY_S + self.rng.uniform(lo, hi)

    def _t(self) -> float:
        return (self.clock.now() - self.t0).total_seconds()

    def in_burst(self) -> bool:
        t = self._t()
        return any(s <= t < s + 60 for day in self.burst_at for s in day)

    def poll_wedge(self) -> bool:
        """Advance the wedge schedule to now; True when Ollama is wedged."""
        t = self._t()
        for i, s in enumerate(self.wedge_at):
            if s is not None and s <= t:
                self.wedge_at[i] = None
                if not self.wedged:
                    self.wedged = True
                    self.wedges.append({"start": self.clock.now(), "recovered": None})
                    self.fail_next_restart = self.rng.random() < 0.2
        return self.wedged

    def latency_ms(self) -> float:
        base = math.exp(self.rng.gauss(math.log(900), 0.6))
        return base * (20 if self.in_burst() else 1)

    def added_foreground_ms(self) -> float:
        """Latency a foreground turn pays because background work is running (pre-emption slice, jittered)."""
        return self.rng.uniform(0, PREEMPT_SLICE_MS) * (0.5 if self.wedged else 1.0)

    def _serve(self) -> None:
        if self.poll_wedge():
            raise TimeoutError("fake ollama is wedged")
        self.latencies_ms.append(self.latency_ms())

    async def chat_json(self, *a: Any, **kw: Any) -> Any:
        self._serve()
        return await super().chat_json(*a, **kw)

    async def chat(self, *a: Any, **kw: Any) -> Any:
        self._serve()
        return await super().chat(*a, **kw)

    def recover(self) -> None:
        self.wedged = False
        for w in self.wedges:
            if w["recovered"] is None:
                w["recovered"] = self.clock.now()

    # supervisor probes
    async def canary(self) -> bool:
        return not self.poll_wedge()

    async def version_probe(self) -> bool:
        return not self.wedged


class FakeRunner:
    """The supervisor ProcessRunner: restarting clears the wedge unless this attempt is scripted to fail."""

    def __init__(self, ollama: FakeOllama, clock: Any) -> None:
        self.ollama, self.clock = ollama, clock
        self.restarts: list[datetime] = []

    async def restart(self) -> str:
        self.restarts.append(self.clock.now())
        await self.clock.sleep(8)
        if self.ollama.fail_next_restart:
            self.ollama.fail_next_restart = False
            raise RuntimeError("fake ollama failed to start")
        self.ollama.recover()
        return "restarted"
