"""Per-play acceptance and the tier ceiling it implies. Deterministic, no model.

Beta posterior per play (prior 2/2). Evidence from ``nudge_feedback`` verdicts:
  acted / useful  alpha += 1        dismiss  beta += 1       snooze  beta += 0.2
  less            beta += 3         expired  beta += 0.3     thumbs_down beta += 1
  never           mutes the play for 60 days (``play_config.muted_until``)

``ceiling(play)`` is the loudest tier the play may still use:
  mean < 0.25 (with >= 3 observations of evidence) -> 'digest'   (briefing only)
  mean < 0.40                                       -> 'card'     (no interrupts)
  otherwise                                         -> 'interrupt'
Tables: ``play_stats`` (see store.py). Called from ``ProactiveRuntime.handle_feedback``.
"""
from __future__ import annotations

from hub.proactive.plays import store

PRIOR_A = 2.0
PRIOR_B = 2.0
MUTE_S = 60 * 86400
MIN_EVIDENCE = 3.0

# verdict -> stats column
_COLUMN = {"acted": "acted", "useful": "acted", "dismiss": "dismissed", "thumbs_down": "dismissed",
           "snooze": "snoozed", "less": "less", "never": "never", "expired": "expired"}


def apply_feedback(play: str, verdict: str, now: float) -> None:
    col = _COLUMN.get(verdict)
    if not play or col is None:
        return
    store.bump_stat(play, col)
    if verdict == "never":
        store.set_config(play, muted_until=now + MUTE_S)


def posterior(play: str) -> tuple[float, float]:
    s = store.get_stats(play)
    alpha = PRIOR_A + s["acted"]
    beta = PRIOR_B + s["dismissed"] + 0.2 * s["snoozed"] + 3.0 * s["less"] + 0.3 * s["expired"]
    return alpha, beta


def acceptance(play: str) -> float:
    """Posterior mean P(useful). 0.5 with no evidence."""
    a, b = posterior(play)
    return a / (a + b)


def acceptance_rate(play: str) -> float | None:
    """Plain acted / (acted + dismissed + less + never) for dashboards; None with no outcomes."""
    s = store.get_stats(play)
    total = s["acted"] + s["dismissed"] + s["less"] + s["never"]
    return None if total == 0 else s["acted"] / total


def ceiling(play: str) -> str:
    a, b = posterior(play)
    evidence = (a + b) - (PRIOR_A + PRIOR_B)
    mean = a / (a + b)
    if evidence >= MIN_EVIDENCE and mean < 0.25:
        return "digest"
    if evidence >= MIN_EVIDENCE and mean < 0.40:
        return "card"
    return "interrupt"


def muted(play: str, now: float) -> bool:
    until = store.get_config(play).get("muted_until")
    return bool(until and until > now)
