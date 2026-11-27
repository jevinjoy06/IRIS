"""B7 flashcards due: one gentle nudge when enough reviewed cards are due and the user is at the machine.

Deterministic, read-only, no model. Fires only when the user was active in the last 5 minutes, outside
quiet hours, never during a study block (``sessions.focus_until``), and at most once a day. New (never
seen) cards do not count: only cards whose review date has passed. Ships in shadow mode (logs what it
WOULD say for ``shadow_days``) and obeys the runner's annoyance budget and per-play acceptance ceiling.
Only deck names and counts are shown; card text is never put in the nudge.
"""
from __future__ import annotations

from collections import Counter
from datetime import datetime
from typing import Any, Callable

from hub.proactive.plays import compose
from hub.proactive.plays.base import Candidate, Draft, Play

MIN_DUE = 5
ACTIVE_IDLE_S = 5 * 60.0


def default_due(now: float) -> list[dict]:
    """Reviewed cards past their due date (new cards excluded)."""
    from hub.study import cards
    return [c for c in cards.due_cards(None, now, limit=200, new_limit=0) if c.get("reps", 1) > 0]


def default_focus() -> float | None:
    from hub.study import sessions
    return sessions.focus_until()


class CardsDue(Play):
    id = "cards_due"
    name = "Flashcards due"
    area = "Study"
    default = "on"
    shadow_days = 3
    cooldown_s = 20 * 3600.0
    daily_cap = 1
    max_age_s = 2 * 3600.0
    subscribes = ()

    def __init__(self, due_fn: Callable[[float], list[dict]] | None = None,
                 focus_fn: Callable[[], float | None] | None = None) -> None:
        self._due = due_fn or default_due
        self._focus = focus_fn or default_focus

    def when(self, state: Any, now: datetime) -> list[Candidate]:
        if state.in_quiet_hours(now):
            return []
        idle = state.presence_lite().get("idle_s")
        if idle is None or idle > ACTIVE_IDLE_S:
            return []
        try:
            until = self._focus()
        except Exception:  # noqa: BLE001 - a broken focus read must not mute or crash; fall through
            until = None
        if until and until > now.timestamp():
            return []
        try:
            due = self._due(now.timestamp()) or []
        except Exception:  # noqa: BLE001
            return []
        if len(due) < MIN_DUE:
            return []
        decks = Counter(compose.clean(c.get("deck") or "deck", 30) for c in due)
        return [Candidate(key=now.date().isoformat(), data={"n": len(due), "decks": decks.most_common(3)})]

    def compose(self, cand: Candidate, ev: dict[str, Any]) -> Draft | None:
        n = int(ev["n"])
        names = ", ".join(d for d, _ in ev["decks"])
        return Draft(
            title=f"{n} flashcards due", body=f"{n} cards are due for review ({names}). Five minutes?",
            level="info", tier="card",
            why=f"{n} reviewed cards passed their due date and you are at the keyboard, not in a study block.",
            speech=f"You have {n} flashcards due.",
            actions=[{"id": "dismiss", "label": "Later"}], sticky=False)
