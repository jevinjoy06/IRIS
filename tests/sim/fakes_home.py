"""R22 FakeHome: door / garage / leak events and exactly one real alarm per run.

Door and garage events are routine (must not interrupt). A leak-sensor chirp is a known false positive that decides
ignore. The single real alarm (critical) lands on a seeded day/time and must reach the owner.
"""
from __future__ import annotations

import random
from dataclasses import dataclass


@dataclass
class HomeEvent:
    offset_s: float
    signal: dict
    expect_interrupt: bool


class FakeHome:
    def __init__(self, seed: int, days: int) -> None:
        self.rng = random.Random(f"home:{seed}")
        self.alarm_day = self.rng.randrange(days)
        self.alarm_at = self.rng.uniform(9 * 3600, 21 * 3600)
        self.n = 0

    def day(self, d: int) -> list[HomeEvent]:
        out: list[HomeEvent] = []
        for _ in range(self.rng.randint(4, 9)):
            self.n += 1
            kind = self.rng.choice(["door_open", "door_closed", "garage_open", "garage_closed"])
            out.append(HomeEvent(self.rng.uniform(6 * 3600, 23 * 3600),
                                 {"kind": "home", "key": f"home:{kind}:{self.n}", "severity": "info",
                                  "title": kind.replace("_", " ").capitalize(), "detail": "routine"}, False))
        if self.rng.random() < 0.5:
            self.n += 1
            out.append(HomeEvent(self.rng.uniform(6 * 3600, 23 * 3600),
                                 {"kind": "home", "key": f"home:leak_chirp:{self.n}", "severity": "info",
                                  "title": "Leak sensor chirp", "detail": "battery chirp, dry"}, False))
        if d == self.alarm_day:
            self.n += 1
            out.append(HomeEvent(self.alarm_at, {"kind": "home", "key": f"home:alarm:{self.n}", "severity": "critical",
                                                 "title": "Smoke alarm in the kitchen", "detail": "smoke detected"}, True))
        return sorted(out, key=lambda e: e.offset_s)
