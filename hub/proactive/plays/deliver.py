"""Interim attention router for plays: how loud may this be, right now?

Inputs: a ``Draft`` (the MOST annoying surface it wants), the play's learned ceiling, quiet hours and
the annoyance budget. Output: a ``Route`` with the surface actually used.

The rules now live in ``hub/autonomy/attention.py`` (adds presence, taint, value/expiry); unchanged for v1 inputs:
  1. the surface is clamped to the learning ceiling (``learning.ceiling``)
  2. quiet hours (``quiet_hours``, minute precision): anything non-critical becomes a digest item
  3. interrupts/day (``proactive_interrupts_per_day``, default 4) and a burst cap (2 per 60 min):
     the excess becomes a card
  4. cards/day (``proactive_cards_per_day``, default 12): the excess becomes a digest item
  5. speech is allowed only when ``proactive_speak`` is on and ``proactive_speech_per_day`` not spent

Over-budget items are deferred to the next digest (morning briefing / wrap-up), never silently lost.
Tables read: ``play_fires`` (store.py). Settings: see above.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from hub.autonomy import attention
from hub.proactive.clock import Clock
from hub.proactive.plays.base import Draft

BURST_MAX = attention.BURST_MAX
BURST_WINDOW_S = attention.BURST_WINDOW_S


@dataclass
class Route:
    surface: str            # 'interrupt' | 'card' | 'digest'
    speak: bool = False
    toast: bool = False
    reason: str = ""
    downgraded: bool = False
    attention: attention.Route | None = None


def route(draft: Draft, *, ceiling: str, conf: dict[str, Any], clock: Clock) -> Route:
    """Thin adapter: the decision is made by ``hub.autonomy.attention`` (R09); this keeps the play contract."""
    rt = attention.route_draft(draft, ceiling=ceiling, conf=conf, clock=clock)
    surface = "interrupt" if rt.interrupt else ("digest" if rt.surface in ("digest", "drop") else "card")
    return Route(surface, speak=rt.speak, toast=rt.toast, reason=rt.reason, downgraded=rt.downgraded, attention=rt)


def make_card(draft: Draft, rt: Route, *, card_id: str, ts_iso: str, play: str, key: str,
              version: int) -> dict:
    """The proactive card (client contract: id, ts, level, title, body, reason, actions + extras)."""
    actions = list(draft.actions) or [{"id": "dismiss", "label": "Dismiss"}]
    card = {
        "id": card_id, "ts": ts_iso, "level": draft.level, "title": draft.title, "body": draft.body,
        "reason": draft.why, "actions": actions,
        "play": play, "key": key, "why": draft.why, "v": version,
        "sticky": bool(draft.sticky or draft.level in ("warn", "suggest")),
        "toast": rt.toast,
    }
    if rt.attention is not None:
        if rt.attention.chime:
            card["chime"] = True
        if rt.attention.fenced:
            card["fenced"] = True
    if draft.speech:
        card["speech"] = draft.speech[:600]   # also feeds the 'Read it to me' action (no model call)
        if rt.speak:
            card["speak"] = True
    return card
