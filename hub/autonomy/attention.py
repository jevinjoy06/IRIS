"""Attention router (R09, design 6.3): may this nudge interrupt the owner now, or wait for a digest?

Deterministic, no model. ``decide`` is a pure function of (nudge, presence, time, settings, budget ledger);
``Attention.submit`` adds recording and the held-for-digest queue.

Inputs, in order of authority:
  1. taint: content from mail/calendar/web/file/MCP never speaks, never toasts, is capped at ``warn`` and
     never counts as safety-critical (I8, T10)
  2. safety-critical (untainted only): card + toast + chime always, never budget-limited, speech unless
     the owner is in a meeting or fullscreen
  3. plain ``critical`` severity: card/interrupt regardless of budget and quiet hours (v1 rule); speech only
     while presence allows it
  4. expiry: an expired non-critical item is dropped *with a recorded reason*; an expired or soon-to-expire
     critical (or high value) item is never dropped or buried in a digest
  5. learned ceiling, quiet hours, presence thresholds (score = value x urgency x learned multiplier), then
     the daily budgets (interrupts/day, burst, cards/day, speech/day); overflow is demoted, never lost

With no presence information (``presence is None``) the presence step is skipped, which is exactly the
shipped v1 ``plays/deliver.py`` behaviour; that module is now a thin adapter over ``route_draft``.
"""
from __future__ import annotations

import logging
import time
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Callable, Protocol

log = logging.getLogger("iris.autonomy.attention")

TIERS = ("digest", "card", "interrupt")     # ascending annoyance (same order as plays.base.TIERS)
VALUE_W = {"low": 0.3, "med": 0.6, "high": 1.0}
SEVERITIES = ("info", "warn", "critical")
BURST_MAX = 2
BURST_WINDOW_S = 3600.0
EXPIRY_PROMOTE_S = 900.0                    # a high-value item this close to expiry is not parked in a digest
NO_SPEECH_STATES = ("in_meeting", "fullscreen")
HELD_STATES = ("asleep", "away", "in_meeting", "fullscreen")
# state -> (speak if score >=, card if score >=); None = never
THRESHOLDS: dict[str, tuple[float | None, float | None]] = {
    "conversing": (0.55, 0.30), "available": (0.55, 0.30), "focused": (0.80, 0.50),
    "in_meeting": (None, 0.90), "fullscreen": (None, 0.95), "away": (None, None), "asleep": (None, None),
}


@dataclass
class Nudge:
    title: str
    body: str = ""
    kind: str = "nudge"
    key: str = ""
    value: str | None = None            # low | med | high; default derived from ``tier``
    severity: str = "info"              # info | warn | critical
    tier: str = "card"                  # the MOST annoying surface wanted; the router may only lower it
    ceiling: str = "interrupt"          # learned ceiling (plays/learning.py)
    multiplier: float = 1.0             # learned multiplier (suppression learning)
    critical: bool = False
    safety_critical: bool = False       # door/alarm/leak/smoke class; honoured only when untainted
    tainted: bool = False
    speech: str = ""
    expires_at: float | None = None     # epoch seconds
    why: str = ""
    source: str = ""


@dataclass
class Route:
    surface: str                        # speak | card | digest | drop
    speak: bool = False
    toast: bool = False
    chime: bool = False
    interrupt: bool = False             # counts against the interrupt budget
    fenced: bool = False
    downgraded: bool = False
    reason: str = ""
    why: dict = field(default_factory=dict)


class Ledger(Protocol):
    def interrupts_today(self, day: str) -> int: ...
    def cards_today(self, day: str) -> int: ...          # cards + interrupts
    def speech_today(self, day: str) -> int: ...
    def interrupts_since(self, ts: float) -> int: ...
    def record(self, ts: float, route: Route) -> None: ...


class MemoryLedger:
    """In-process budget counters (policy engine path, tests)."""

    def __init__(self) -> None:
        self.rows: list[tuple[float, str, str, bool]] = []     # (ts, day, surface, spoken)

    def _n(self, day: str, pred: Callable[[str, bool], bool]) -> int:
        return sum(1 for _t, d, s, sp in self.rows if d == day and pred(s, sp))

    def interrupts_today(self, day: str) -> int:
        return self._n(day, lambda s, _sp: s == "interrupt")

    def cards_today(self, day: str) -> int:
        return self._n(day, lambda s, _sp: s in ("card", "interrupt"))

    def speech_today(self, day: str) -> int:
        return self._n(day, lambda _s, sp: sp)

    def interrupts_since(self, ts: float) -> int:
        return sum(1 for t, _d, s, _sp in self.rows if t >= ts and s == "interrupt")

    def record(self, ts: float, route: Route) -> None:
        if route.surface in ("speak", "card"):
            self.rows.append((ts, _day(ts), "interrupt" if route.interrupt else "card", route.speak))


class StoreLedger:
    """Budgets from the shipped ``play_fires`` table; the play runner records the fire itself."""

    def interrupts_today(self, day: str) -> int:
        from hub.proactive.plays import store
        return store.surface_count("interrupt", day)

    def cards_today(self, day: str) -> int:
        from hub.proactive.plays import store
        return store.surface_count("card", day) + store.surface_count("interrupt", day)

    def speech_today(self, day: str) -> int:
        from hub.proactive.plays import store
        return store.speech_count(day)

    def interrupts_since(self, ts: float) -> int:
        from hub.proactive.plays import store
        return store.interrupts_since(ts)

    def record(self, ts: float, route: Route) -> None:
        return None


def _day(ts: float) -> str:
    return datetime.fromtimestamp(ts).strftime("%Y-%m-%d")


def _rank(tier: str) -> int:
    return TIERS.index(tier) if tier in TIERS else 1


def _lower(tier: str, cap: str) -> str:
    return tier if _rank(tier) <= _rank(cap) else cap


def default_value(tier: str) -> str:
    return {"digest": "low", "card": "med", "interrupt": "high"}.get(tier, "med")


def urgency(expires_at: float | None, now_ts: float) -> float:
    if expires_at is None:
        return 0.7
    left = expires_at - now_ts
    if left <= 900:
        return 1.0
    if left <= 3600:
        return 0.9
    if left <= 14400:
        return 0.75
    return 0.6


def score(n: Nudge, now_ts: float) -> float:
    return round(VALUE_W.get(n.value or default_value(n.tier), 0.6) * urgency(n.expires_at, now_ts)
                 * max(0.0, n.multiplier), 4)


def _quiet(conf: dict, now: datetime) -> bool:
    from hub.proactive.clock import in_window, parse_window
    return in_window(parse_window(str(conf.get("quiet_hours") or "")), now)


def decide(n: Nudge, *, now: datetime, conf: dict[str, Any], ledger: Ledger,
           presence: dict | None = None) -> Route:
    """Pure routing decision. ``presence`` is ``{state, confident}`` or None (unknown: v1 rules only)."""
    ts = now.timestamp()
    day = _day(ts)
    state = (presence or {}).get("state")
    confident = bool((presence or {}).get("confident", True))
    sev = n.severity if n.severity in SEVERITIES else "info"
    if n.tainted and sev == "critical":
        sev = "warn"
    safety = bool(n.safety_critical and not n.tainted)
    crit = safety or (not n.tainted and (n.critical or sev == "critical"))
    sc = score(n, ts)
    speak_ok = bool(n.speech and conf.get("proactive_speak")) and not n.tainted
    why: dict[str, Any] = {"presence_state": state, "score": sc, "severity": sev, "tainted": n.tainted,
                           "learned_multiplier": n.multiplier, "limits_hit": []}
    limits: list[str] = why["limits_hit"]
    expired = n.expires_at is not None and n.expires_at <= ts
    if expired:
        why["expired"] = True

    if crit:
        # Never dropped, never demoted, never budget-limited. Speech only while the owner can be spoken to.
        if state in NO_SPEECH_STATES:
            speak_ok = False
            limits.append(f"no speech while {state}")
        elif not safety and state in ("asleep", "away"):
            speak_ok = False
            limits.append(f"no speech while {state} (not safety-critical)")
        reason = "safety-critical" if safety else "critical: exempt from budget"
        if expired:
            reason += " (expired, delivered anyway)"
        return Route("speak" if speak_ok else "card", speak=speak_ok, toast=True, chime=True, interrupt=True,
                     reason=reason, why=why)

    if expired:
        return Route("drop", reason="expired before it could be shown", why=why, downgraded=True)

    want = n.tier if n.tier in TIERS else "card"
    surface = _lower(want, n.ceiling if n.ceiling in TIERS else "interrupt")
    reasons: list[str] = []
    if surface != want:
        reasons.append(f"learned ceiling {n.ceiling}")

    def finish(surf: str) -> Route:
        sp = surf == "interrupt" and speak_ok and speech_free()
        fenced = n.tainted
        return Route("speak" if sp else ("card" if surf != "digest" else "digest"), speak=sp,
                     toast=surf == "interrupt" and not n.tainted, interrupt=surf == "interrupt",
                     fenced=fenced, downgraded=surf != want, reason="; ".join(reasons), why=why)

    def speech_free() -> bool:
        used = ledger.speech_today(day)
        limit = int(conf.get("proactive_speech_per_day", 3))
        if used >= limit:
            limits.append(f"speech budget {used}/{limit} spent")
            return False
        return True

    if _quiet(conf, now) or state == "asleep":
        return _park(n, why, "quiet hours" if state != "asleep" else "asleep", ts, finish_surface="digest")

    if n.tainted and surface == "interrupt":
        surface = "card"
        reasons.append("tainted source: capped at a card, never spoken")

    if state is not None:
        speak_th, card_th = THRESHOLDS.get(state, (0.55, 0.30))
        why["threshold"] = {"speak": speak_th, "card": card_th}
        if state == "away":
            return _park(n, why, "away: held for welcome-back digest", ts)
        if surface == "interrupt" and (speak_th is None or sc < speak_th or not confident):
            surface = "card"
            reasons.append("presence " + state if confident else "presence unconfident: card, not speech")
        if surface == "card" and (card_th is None or sc < card_th):
            surface = "digest"
            reasons.append(f"presence {state}: score {sc} below card threshold {card_th}")

    if surface == "digest":
        return _park(n, why, "; ".join(reasons) or "digest tier", ts)

    if surface == "interrupt":
        limit = int(conf.get("proactive_interrupts_per_day", 4))
        used = ledger.interrupts_today(day)
        if used >= limit:
            surface = "card"
            reasons.append(f"interrupt budget {used}/{limit} spent")
            limits.append("interrupt budget")
        elif ledger.interrupts_since(ts - BURST_WINDOW_S) >= BURST_MAX:
            surface = "card"
            reasons.append("burst cap: 2 interrupts in the last hour")
            limits.append("burst cap")
    if surface == "card":
        limit = int(conf.get("proactive_cards_per_day", 12))
        used = ledger.cards_today(day)
        if used >= limit:
            limits.append("card budget")
            return _park(n, why, "; ".join(reasons + [f"card budget {used}/{limit} spent"]), ts)
    return finish(surface)


def _park(n: Nudge, why: dict, reason: str, ts: float, finish_surface: str = "digest") -> Route:
    """Digest, unless the item would expire unseen and matters: then a card (never a silent loss)."""
    soon = n.expires_at is not None and n.expires_at - ts <= EXPIRY_PROMOTE_S
    state = why.get("presence_state")
    if soon and (n.value == "high" or (n.value is None and n.tier == "interrupt")) \
            and state not in HELD_STATES and not n.tainted:
        why["promoted"] = "expiring"
        return Route("card", reason=reason + "; expires soon: shown instead of held", why=why, downgraded=True)
    return Route("digest", reason=reason, why=why, downgraded=True, fenced=n.tainted)


def route_draft(draft: Any, *, ceiling: str, conf: dict[str, Any], clock: Any, ledger: Ledger | None = None,
                presence: dict | None | str = "auto") -> Route:
    """Adapter for a ``plays.base.Draft`` (used by ``plays/deliver.py``)."""
    n = Nudge(title=draft.title, body=draft.body, tier=draft.tier, ceiling=ceiling, critical=bool(draft.critical),
              safety_critical=bool(getattr(draft, "safety_critical", False)),
              tainted=bool(getattr(draft, "tainted", False)), speech=draft.speech, why=draft.why,
              severity="critical" if draft.critical else ("warn" if draft.level == "warn" else "info"))
    if presence == "auto":
        presence = current_presence()
    return decide(n, now=clock.now(), conf=conf, ledger=ledger or StoreLedger(), presence=presence)


# ---------------------------------------------------------------------------------------------- presence hook
_presence_fn: Callable[[], dict] | None = None


def set_presence_fn(fn: Callable[[], dict] | None) -> None:
    global _presence_fn
    _presence_fn = fn


def current_presence() -> dict | None:
    if _presence_fn is None:
        return None
    try:
        return _presence_fn()
    except Exception:  # noqa: BLE001 - unknown presence means v1 rules, never a crash
        log.exception("presence lookup failed")
        return None


# ---------------------------------------------------------------------------------------------- the router
class Attention:
    """Stateful wrapper: budgets, the held-for-digest queue and the dropped log (visible, never silent)."""

    def __init__(self, *, ledger: Ledger | None = None, presence_fn: Callable[[], dict | None] | None = None,
                 conf_fn: Callable[[], dict] | None = None, clock: Callable[[], float] = time.time) -> None:
        self.ledger: Ledger = ledger or MemoryLedger()
        self._presence_fn = presence_fn
        self._conf_fn = conf_fn or (lambda: {})
        self._clock = clock
        self.held: deque[tuple[Nudge, Route]] = deque(maxlen=200)
        self.dropped: deque[tuple[Nudge, Route]] = deque(maxlen=200)

    def _presence(self) -> dict | None:
        if self._presence_fn is not None:
            try:
                return self._presence_fn()
            except Exception:  # noqa: BLE001
                log.exception("presence lookup failed")
                return None
        return current_presence()

    def _now(self) -> datetime:
        return datetime.fromtimestamp(self._clock()).astimezone()

    def submit(self, n: Nudge, *, conf: dict | None = None) -> Route:
        rt = decide(n, now=self._now(), conf=conf if conf is not None else self._conf_fn(),
                    ledger=self.ledger, presence=self._presence())
        if rt.surface == "digest":
            self.held.append((n, rt))
        elif rt.surface == "drop":
            self.dropped.append((n, rt))
            log.info("attention dropped %r: %s", n.title, rt.reason)
        else:
            self.ledger.record(self._clock(), rt)
        return rt

    def release(self) -> list[Nudge]:
        """Held items that may be shown now (presence no longer holds them back); expired ones are swept first."""
        self.sweep()
        state = (self._presence() or {}).get("state")
        if state in HELD_STATES:
            return []
        out = [n for n, _r in self.held]
        self.held.clear()
        return out

    def sweep(self) -> list[Route]:
        """Handle held items past expiry: critical / high-value ones become a card, the rest are logged as dropped."""
        ts = self._clock()
        keep: deque[tuple[Nudge, Route]] = deque(maxlen=200)
        out: list[Route] = []
        for n, r in self.held:
            if n.expires_at is not None and n.expires_at <= ts:
                important = n.value == "high" or n.critical or n.safety_critical
                if important and not n.tainted:
                    rt = Route("card", reason="expired while held: shown late rather than lost",
                               why=dict(r.why, expired=True), downgraded=True)
                    self.ledger.record(ts, rt)
                else:
                    rt = Route("drop", reason="expired while held", why=dict(r.why, expired=True), downgraded=True)
                    self.dropped.append((n, rt))
                out.append(rt)
            else:
                keep.append((n, r))
        self.held = keep
        return out


_default: Attention | None = None


def get() -> Attention:
    global _default
    if _default is None:
        _default = Attention(ledger=StoreLedger())
    return _default


def set_default(a: Attention | None) -> None:
    global _default
    _default = a


def submit(n: Nudge, *, conf: dict | None = None) -> Route:
    return get().submit(n, conf=conf)
