"""The taint of whoever is creating persisted work (a schedule, a goal). The runner sets it around every tool call, so a
tool that stores text for later (``schedule``, goal creation) can record that the text came from a tainted context and
the stored item starts tainted too. Monotonic: only an owner action ever clears a stored taint."""
from __future__ import annotations

import contextvars

ORDER = ("none", "low", "strict")
creator_level: contextvars.ContextVar[str] = contextvars.ContextVar("iris_creator_taint", default="none")


def worse(a: str, b: str) -> str:
    """The more tainted of two levels (unknown values count as strict)."""
    ia = ORDER.index(a) if a in ORDER else 2
    ib = ORDER.index(b) if b in ORDER else 2
    return ORDER[max(ia, ib)]
