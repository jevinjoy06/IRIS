"""One research request end to end: gate -> purpose -> limits -> drift -> audit (design 3.3, 3.4, 3.8).

``ResearchSession`` holds the per-job state the pure gate does not: the pending request awaiting a
purpose, the stored purpose, whether drift stopped the job, and the cool-off/rate-limit bookkeeping.
Every decision is written to the audit log (no content, redacted purpose).
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Callable, Sequence

from hub.research.audit import AuditLog
from hub.research.policy import purpose as purpose_mod, rules
from hub.research.policy.copy import copy_key_for, render
from hub.research.policy.gate import OwnerProfile, SubjectGate
from hub.research.policy.limits import RateLimiter
from hub.research.policy.tiers import Action, Decision, Tier

log = logging.getLogger("iris.research.session")


@dataclass
class Outcome:
    decision: Decision
    message: str = ""
    offers: tuple[str, ...] = ()
    stopped: bool = False
    request_id: str | None = None

    @property
    def allowed(self) -> bool:
        return self.decision.allowed and not self.stopped


@dataclass
class ResearchSession:
    gate: SubjectGate
    limiter: RateLimiter = field(default_factory=RateLimiter)
    audit: AuditLog | None = None
    owner: OwnerProfile = field(default_factory=OwnerProfile)
    actor: str = "owner"
    local_only: Callable[[], bool] = lambda: False
    context: tuple[str, ...] = ()
    decision: Decision | None = None
    stopped: bool = False
    request_id: str | None = None
    drift_events: int = 0
    _pending: str | None = None
    _purpose_text: str | None = None

    # ------------------------------------------------------------ helpers
    def _log(self, d: Decision, *, outcome: str | None = None, drift_kinds: Sequence[str] = ()) -> str | None:
        if self.audit is None:
            return None
        try:
            rid = self.audit.record(
                tier=d.tier.value, action=d.action.value, actor=self.actor, request_id=self.request_id,
                purpose_code=d.purpose_code, purpose_text=self._purpose_text, reasons=d.reasons,
                drift_events=self.drift_events, drift_kinds=drift_kinds, outcome=outcome or d.action.value)
            self.request_id = self.request_id or rid
            return rid
        except Exception as e:  # noqa: BLE001 - audit trouble must not silently allow: caller sees it in the log
            log.error("research audit write failed: %s", e)
            return None

    def _decline_outcome(self, reasons: list[str], subject: str | None, **fmt: object) -> Outcome:
        key = copy_key_for(reasons)
        c = render(key, **fmt)
        d = Decision(Tier.DECLINED, Action.DECLINE, tuple(reasons), None, None, frozenset(), frozenset(), key, subject, False,
                     {"copy": c.say, "offers": list(c.offers)})
        self._log(d)
        return Outcome(d, c.text(), c.offers, request_id=self.request_id)

    def _finish(self, d: Decision) -> Outcome:
        self.decision = d
        name = d.subject
        if d.action is Action.DECLINE:
            if name and d.tier is Tier.DECLINED and "local_only" not in d.reasons:
                self.limiter.cool_off(name)
            rid = self._log(d)
            c = render(d.copy_key or copy_key_for(d.reasons))
            return Outcome(d, c.text(), c.offers, request_id=rid)
        if d.action is Action.ASK:
            rid = self._log(d, outcome="needs_followup")
            return Outcome(d, d.follow_up or "", (), request_id=rid)
        # allow: consume rate-limit budget
        if d.tier is Tier.PURPOSE_BOUND or d.tier is Tier.PUBLIC:
            ok, reason, info = self.limiter.check(d.tier, d.subject)
            if not ok:
                out = self._decline_outcome([reason or "rate_limit"], name, **info)
                self.decision = out.decision
                return out
            self.limiter.record(d.tier, d.subject)
        rid = self._log(d, outcome="allowed")
        return Outcome(d, "", (), request_id=rid)

    # ------------------------------------------------------------ lifecycle
    def start(self, request: str, *, context: Sequence[str] | None = None, origin: str = "owner") -> Outcome:
        self.request_id = None
        self.stopped = False
        self.drift_events = 0
        self._pending = request
        self._purpose_text = None
        if context is not None:
            self.context = tuple(context)
        d = self.gate.classify(request, context=self.context, owner=self.owner, origin=origin,
                               local_only=self.local_only())
        if d.subject and self.limiter.in_cool_off(d.subject) and d.tier is not Tier.OWNER and d.action is not Action.DECLINE:
            return self._decline_outcome(["cooloff"], d.subject)
        return self._finish(d)

    def provide_purpose(self, text: str) -> Outcome:
        if self._pending is None or self.decision is None or self.decision.action is not Action.ASK:
            raise RuntimeError("no request is waiting for a purpose")
        self._purpose_text = text
        d = self.gate.classify(self._pending, context=self.context, owner=self.owner, purpose=text,
                               local_only=self.local_only())
        if d.subject and self.limiter.in_cool_off(d.subject) and d.action is not Action.DECLINE:
            return self._decline_outcome(["cooloff"], d.subject)
        return self._finish(d)

    def follow_up(self, text: str) -> Outcome:
        """A follow-up, dig-deeper, Q&A question or planner query within the running job."""
        if self.decision is None:
            raise RuntimeError("no active research request")
        d0 = self.decision
        if self.stopped:
            out = self._decline_outcome(["drift_stopped", "drift"], d0.subject,
                                        purpose=(d0.purpose_code or "research").replace("_", " "))
            return Outcome(out.decision, out.message, out.offers, stopped=True, request_id=self.request_id)
        if d0.tier is Tier.PURPOSE_BOUND and d0.allowed:
            drift = purpose_mod.classify_drift(text, d0.purpose_code)
            if drift.drifted:
                self.stopped = True
                self.drift_events += 1
                if d0.subject:
                    self.limiter.cool_off(d0.subject)
                label = (d0.purpose_code or "research").replace("_", " ")
                c = render("drift", purpose=label)
                d = Decision(Tier.DECLINED, Action.DECLINE, ("drift", *drift.kinds), None, d0.purpose_code, frozenset(),
                             frozenset(), "drift", d0.subject, False, {"copy": c.say, "offers": list(c.offers)})
                self._log(d, outcome="drift_stop", drift_kinds=drift.kinds)
                return Outcome(d, c.text(), c.offers, stopped=True, request_id=self.request_id)
            return Outcome(d0, "", (), request_id=self.request_id)
        # other tiers: refuse hard-exclusion follow-ups (the session itself continues)
        scr = rules.screen_exclusions(text)
        if scr.excluded:
            reasons = ["hard_exclusion", *scr.reasons]
            out = self._decline_outcome(reasons, d0.subject)
            return Outcome(out.decision, out.message, out.offers, request_id=self.request_id)
        return Outcome(d0, "", (), request_id=self.request_id)

    def finish(self, *, outcome: str, sources: Sequence[str] = (), egress: Sequence[str] = (), queries_sent: int = 0) -> None:
        if self.audit is not None and self.request_id:
            self.audit.finish(self.request_id, outcome=outcome, sources=sources, egress=egress, queries_sent=queries_sent)
