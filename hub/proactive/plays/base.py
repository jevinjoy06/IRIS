"""The play contract.

A *play* is a small deterministic behaviour: trigger -> read data -> template -> surface. The model
never decides whether to speak; it may only polish the wording of a template (``compose.polish``).

Lifecycle, driven by ``PlayRunner``:
    when(state, now)      -> candidates that are due now (cheap; no network)
    next_due(state, now)  -> the next datetime something becomes due (lets the runner sleep precisely)
    gather(cand, state)   -> evidence dict (blocking reads are fine: runs in a thread, 10 s budget)
    compose(cand, ev)     -> ``Draft`` (template copy, no model)
    outcome_probe(...)    -> optional verdict from later events

Plays are read-only. They never call a tool; they hand a ``Draft`` to the router, which publishes a
card. Anything that would *do* something goes through the risk gate, not through a play.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

TIERS = ("digest", "card", "interrupt")  # ascending annoyance
LEVELS = ("info", "suggest", "warn")


@dataclass
class Candidate:
    """One thing a play wants to say. ``key`` identifies it for dedupe/cooldown."""

    key: str
    data: dict[str, Any] = field(default_factory=dict)


@dataclass
class Draft:
    title: str
    body: str = ""
    level: str = "info"
    tier: str = "card"               # the MOST annoying surface this may use; the router may lower it
    critical: bool = False           # exempt from budget, burst and quiet hours (still needs mode 'on')
    why: str = ""                    # "why am I seeing this": trigger + why now
    speech: str = ""                 # short spoken form, used only if the user enabled speech
    actions: list[dict] = field(default_factory=list)
    sticky: bool = True              # actionable cards stay until acknowledged
    digest_ids: list[int] = field(default_factory=list)  # deferred items folded into this draft
    fields: dict[str, Any] = field(default_factory=dict)


class Play:
    """Base class. Subclasses set the class attributes and override the hooks."""

    id: str = ""
    name: str = ""
    version: int = 1
    default: str = "on"              # 'on' | 'off' | 'shadow'
    shadow_days: int = 3             # days of log-only behaviour after first firing; 0 = live at once
    cooldown_s: float = 3600.0       # per (play, key)
    daily_cap: int = 2               # fires per day for this play (0 = unlimited)
    max_age_s: float = 3600.0        # a candidate older than this is stale and skipped
    absorbs: tuple[str, ...] = ()    # signal key globs this play replaces (e.g. 'briefing:*')
    subscribes: tuple[str, ...] = ()  # event topics observe() wants ('activity', 'devices', 'signals')

    def observe(self, topic: str, payload: dict, state: Any) -> bool:
        """Feed an event. Return True if the runner should run a tick right away."""
        return False

    def when(self, state: Any, now: datetime) -> list[Candidate]:
        return []

    def next_due(self, state: Any, now: datetime) -> datetime | None:
        return None

    def gather(self, cand: Candidate, state: Any) -> dict[str, Any]:
        return dict(cand.data)

    def compose(self, cand: Candidate, evidence: dict[str, Any]) -> Draft | None:
        raise NotImplementedError

    def outcome_probe(self, nudge: dict, events: list[dict]) -> str | None:
        return None
