"""Proactive decision layer: signals in, (rate-limited, deduped) cards out.

Model-agnostic. The LLM call is injected as `decide_fn(signals, context)` and
returns {"action": "ignore|remember|notify|suggest|act", "title", "body",
"reason", "goal"?}. Anything malformed, or any exception, degrades to the
deterministic `fallback_decide`.

Guard rails enforced here regardless of what the model says:
  * quiet mode drops everything; quiet hours let only critical signals through
  * per-(kind, severity) cooldown, a global cards-per-hour cap, dedupe of
    identical cards, and an hourly cap on autonomous tasks
  * `act` is only ever executed through `run_task`, which owns the risk gate;
    in addition any act whose goal/risk looks outbound/spend/destructive is
    downgraded to a `suggest` card so the user is asked first
  * every decision (including suppressed ones) is logged with its reason

Card shape (contract): {"id","ts","level":"info|suggest|warn","title","body",
"reason","actions":[{"id","label"}]}
"""
from __future__ import annotations

import asyncio
import inspect
import logging
import re
import time
import uuid
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable

log = logging.getLogger("iris.proactive.policy")

ACTIONS = {"ignore", "remember", "notify", "suggest", "act"}
SEVERITY_RANK = {"info": 0, "warn": 1, "critical": 2}
# Pollers (Google, connectors) speak urgency, the policy speaks severity.
SEVERITY_ALIASES = {"high": "warn", "medium": "info", "low": "info"}


def normalize_severity(value: Any) -> str:
    """Map any severity label onto info|warn|critical (unknown -> info)."""
    sev = str(value or "info").strip().lower()
    sev = SEVERITY_ALIASES.get(sev, sev)
    return sev if sev in SEVERITY_RANK else "info"

DISMISS = {"id": "dismiss", "label": "Dismiss"}
ACCEPT = {"id": "accept", "label": "Do it"}

# Goals matching these are never auto-run; they become a suggestion instead.
_RISKY_GOAL = re.compile(
    r"\b(send|email|e-mail|mail|message|text|dm|post|tweet|publish|reply|forward|"
    r"pay|buy|purchase|order|subscribe|transfer|donate|checkout|"
    r"delete|remove|erase|wipe|format|uninstall|drop|overwrite|kill|shutdown)\b",
    re.IGNORECASE,
)
_SAFE_RISK = {None, "", "none"}

# Signals whose text is authored by third parties (email senders, calendar
# invite organizers). A goal derived while such content is in the batch may
# have been steered by an attacker, so it can NEVER auto-run: it is downgraded
# to a suggestion the user must accept. The keyword denylist above is only a
# secondary layer — denylists are incomplete, so the gate fails closed on
# provenance, not on wording.
UNTRUSTED_KINDS = frozenset({"email", "calendar"})


def _has_untrusted(batch: list[dict]) -> bool:
    for sig in batch:
        if sig.get("kind") in UNTRUSTED_KINDS:
            return True
        data = sig.get("data")
        if isinstance(data, dict) and data.get("untrusted"):
            return True
    return False


def _batch_why(batch: list[dict]) -> str:
    """"Why am I seeing this": the top signal's own explanation, when its source gave one."""
    for sig in sorted(batch, key=_rank, reverse=True):
        data = sig.get("data")
        if isinstance(data, dict) and data.get("why"):
            return _trim(data["why"], 400)
    return ""


@dataclass
class PolicySettings:
    quiet: bool = False
    quiet_hours: tuple[int, int] | None = None  # local (start_hour, end_hour), may wrap midnight
    max_cards_per_hour: int = 6
    max_acts_per_hour: int = 3
    kind_cooldown_s: float = 300.0
    dedupe_window_s: float = 3600.0
    debounce_s: float = 5.0
    decide_timeout_s: float = 20.0

    @classmethod
    def from_dict(cls, d: dict) -> "PolicySettings":
        known = {k: v for k, v in (d or {}).items() if k in cls.__dataclass_fields__}
        if isinstance(known.get("quiet_hours"), list):
            known["quiet_hours"] = tuple(known["quiet_hours"])
        return cls(**known)


def _study_focus_until() -> float | None:
    from hub.study import sessions
    return sessions.focus_until()


def _rank(sig: dict) -> int:
    return SEVERITY_RANK[normalize_severity(sig.get("severity"))]


def _top(signals: list[dict]) -> dict:
    return max(signals, key=_rank)


def _cooldown_scope(sig: dict) -> str:
    """Cooldown scope within a kind: the signal's own key (a class like 'disk_low'
    or an item like 'cal:<event>:...'), else its title. Never the severity."""
    return str(sig.get("key") or sig.get("title") or "")


def fallback_decide(signals: list[dict], context: dict | None = None) -> dict:
    """Deterministic, LLM-free mapping used when the model is unavailable."""
    top = _top(signals)
    sev = normalize_severity(top.get("severity"))
    kind = top.get("kind", "")
    title = str(top.get("title") or "Heads up")
    details = [str(s.get("detail")) for s in signals if s.get("detail")]
    body = " ".join(dict.fromkeys(details))[:400]
    if sev in ("warn", "critical"):
        return {"action": "notify", "title": title, "body": body,
                "reason": f"{sev} {kind} signal (rule-based fallback)"}
    if kind in ("routine", "calendar", "email", "time", "task", "github"):
        return {"action": "suggest", "title": title, "body": body,
                "reason": f"{kind} signal (rule-based fallback)"}
    return {"action": "remember", "title": title, "body": body,
            "reason": "low-severity info (rule-based fallback)"}


def _trim(value: Any, limit: int) -> str:
    return " ".join(str(value).split())[:limit] if value is not None else ""


def _validate(decision: Any) -> dict | None:
    if not isinstance(decision, dict) or decision.get("action") not in ACTIONS:
        return None
    action = decision["action"]
    out = {"action": action, "title": _trim(decision.get("title"), 120),
           "body": _trim(decision.get("body"), 500), "reason": _trim(decision.get("reason"), 300)}
    if decision.get("goal"):
        out["goal"] = _trim(decision["goal"], 500)
    if decision.get("risk") is not None:
        out["risk"] = decision["risk"]
    value = str(decision.get("value") or "").strip().lower()
    if value in ("low", "med", "high"):
        out["value"] = value
    exp = decision.get("expires_in_min")
    if isinstance(exp, (int, float)) and not isinstance(exp, bool) and 0 <= exp <= 7 * 24 * 60:
        out["expires_in_min"] = int(exp)
    if action in ("notify", "suggest", "act") and not out["title"]:
        return None
    if action == "act" and not out.get("goal"):
        return None
    return out


class PolicyEngine:
    def __init__(
        self,
        decide_fn: Callable[[list[dict], dict], Any] | None,
        publish_card: Callable[[dict], Any],
        run_task: Callable[..., Any],
        settings: PolicySettings | None = None,
        *,
        context_fn: Callable[[], dict] | None = None,
        remember_fn: Callable[[dict], Any] | None = None,
        decision_log: Callable[[dict], Any] | None = None,
        clock: Callable[[], float] = time.time,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        id_fn: Callable[[], str] = lambda: uuid.uuid4().hex[:12],
        local_hour_fn: Callable[[], int] | None = None,
        focus_until_fn: Callable[[], float | None] | None = None,
        attention: Any = None,
    ):
        self._decide = decide_fn
        self._publish_card = publish_card
        self._run_task = run_task
        self.settings = settings or PolicySettings()
        self._context_fn = context_fn
        self._remember_fn = remember_fn
        self._decision_log = decision_log
        self._clock = clock
        self._sleep = sleep
        self._id = id_fn
        self._local_hour_fn = local_hour_fn
        self._focus_until_fn = focus_until_fn if focus_until_fn is not None else _study_focus_until
        if attention is None:
            from hub.autonomy.attention import Attention, MemoryLedger
            attention = Attention(ledger=MemoryLedger(), clock=clock)
        self.attention = attention  # R09: every card goes through the attention router
        self._pending: list[dict] = []
        self._timer: asyncio.Task | None = None
        self._lock = asyncio.Lock()
        self._card_times: deque[float] = deque()
        self._act_times: deque[float] = deque()
        self._kind_last: dict[tuple[str, str], float] = {}
        self._dedupe: dict[tuple, float] = {}
        self._cards: dict[str, dict] = {}  # card_id -> {"goal":..., "reason":...} for actions
        self.decisions: deque[dict] = deque(maxlen=200)

    # ------------------------------------------------------------ intake

    def submit(self, signal: dict) -> None:
        """Queue a signal; the batch is decided ~debounce_s after the first one."""
        if not isinstance(signal, dict):
            return
        self._pending.append(signal)
        if self._timer is None or self._timer.done():
            try:
                self._timer = asyncio.get_running_loop().create_task(self._debounced())
            except RuntimeError:
                self._timer = None  # no loop: caller must flush() explicitly

    async def _debounced(self) -> None:
        await self._sleep(self.settings.debounce_s)
        await self.flush()

    async def close(self) -> None:
        if self._timer and not self._timer.done():
            self._timer.cancel()
            try:
                await self._timer
            except asyncio.CancelledError:
                pass

    # ------------------------------------------------------------- core

    def _local_hour(self) -> int:
        if self._local_hour_fn is not None:
            return self._local_hour_fn()
        return datetime.fromtimestamp(self._clock()).hour

    def _in_focus(self) -> bool:
        """True while a study block is running (``sessions.focus_until``). Fails open: a read error never mutes."""
        try:
            until = self._focus_until_fn()
        except Exception:
            log.warning("focus_until read failed; not holding", exc_info=True)
            return False
        return bool(until and until > self._clock())

    def _in_quiet_hours(self) -> bool:
        qh = self.settings.quiet_hours
        if not qh:
            return False
        start, end = qh
        h = self._local_hour()
        return start <= h < end if start <= end else (h >= start or h < end)

    @staticmethod
    def _prune(dq: deque, now: float, window: float = 3600.0) -> None:
        while dq and now - dq[0] >= window:
            dq.popleft()

    def _record(self, action: str, outcome: str, signals: list[dict], decision: dict | None,
                reason: str) -> dict:
        entry = {
            "ts": datetime.fromtimestamp(self._clock(), timezone.utc).isoformat(timespec="seconds"),
            "action": action,
            "outcome": outcome,
            "reason": reason,
            "title": (decision or {}).get("title", ""),
            "signals": [s.get("key") or s.get("title") for s in signals],
        }
        self.decisions.append(entry)
        log.info("proactive decision: %s -> %s (%s)", action, outcome, reason)
        return entry

    async def _call(self, fn: Callable, *args: Any, **kw: Any) -> Any:
        res = fn(*args, **kw)
        return await res if inspect.isawaitable(res) else res

    async def flush(self) -> dict | None:
        """Decide on everything queued. Returns the decision log entry (or None)."""
        async with self._lock:
            batch, self._pending = self._pending, []
            if not batch:
                return None
            entry = await self._process(batch)
            if self._decision_log:
                try:
                    await self._call(self._decision_log, entry)
                except Exception:
                    log.exception("decision_log failed")
            return entry

    async def _process(self, batch: list[dict]) -> dict:
        s = self.settings
        now = self._clock()
        top = _top(batch)

        if s.quiet:
            return self._record("ignore", "suppressed", batch, None, "quiet mode is on")
        if self._in_quiet_hours() and normalize_severity(top.get("severity")) != "critical":
            return self._record("ignore", "suppressed", batch, None, "quiet hours (non-critical)")

        if normalize_severity(top.get("severity")) != "critical" and self._in_focus():
            return self._record("ignore", "suppressed", batch, None, "study focus block (non-critical)")

        decision = await self._decide_with_fallback(batch)
        action = decision["action"]

        if action == "ignore":
            return self._record("ignore", "ignored", batch, decision, decision["reason"] or "model: ignore")
        if action == "remember":
            # Honest outcome: "remembered" only when a remember_fn actually ran. With none wired (or one that failed)
            # nothing was stored, so the log says "not_applied" (sandbox finding 5: it used to claim "remembered").
            if not self._remember_fn:
                return self._record("remember", "not_applied", batch, decision,
                                    "remember is not wired here, so nothing was stored: " + decision["reason"])
            try:
                res = await self._call(self._remember_fn, {"signals": batch, "decision": decision})
            except Exception:
                log.exception("remember_fn failed")
                return self._record("remember", "not_applied", batch, decision,
                                    "remember failed, so nothing was stored: " + decision["reason"])
            outcome = res.get("outcome") if isinstance(res, dict) else None
            return self._record("remember", outcome if outcome in ("remembered", "quarantined", "not_applied")
                                else "remembered", batch, decision, decision["reason"])

        if action == "act":
            return await self._do_act(batch, decision, now)
        return await self._emit_card(batch, decision, now)

    async def _decide_with_fallback(self, batch: list[dict]) -> dict:
        ctx: dict = {}
        if self._context_fn:
            try:
                ctx = self._context_fn() or {}
            except Exception:
                log.exception("context_fn failed")
        if self._decide is not None:
            try:
                raw = await asyncio.wait_for(
                    self._call(self._decide, batch, ctx), timeout=self.settings.decide_timeout_s)
                valid = _validate(raw)
                if valid:
                    return valid
                log.warning("decide_fn returned an invalid decision: %r", raw)
            except asyncio.TimeoutError:
                # expected under a busy agent model (decide waits for it, then falls back): a warning, not an ERROR + traceback
                log.warning("decide_fn timed out after %ss; using fallback", self.settings.decide_timeout_s)
            except ValueError as e:
                # a model reply that is not JSON (json.JSONDecodeError is a ValueError) is an expected degradation, like a
                # timeout: a warning, not an ERROR + traceback (QA b9: the soak check flagged the traceback as a crash)
                log.warning("decide_fn returned non-JSON (%s); using fallback", type(e).__name__)
            except Exception:
                log.exception("decide_fn failed; using fallback")
        fb = _validate(fallback_decide(batch, ctx))
        assert fb is not None
        fb["reason"] = (fb["reason"] + " [fallback]") if "fallback" not in fb["reason"] else fb["reason"]
        return fb

    # ----------------------------------------------------------- outputs

    def _is_risky(self, decision: dict) -> bool:
        if decision.get("risk") not in _SAFE_RISK:
            return True
        return bool(_RISKY_GOAL.search(decision.get("goal", "")))

    async def _do_act(self, batch: list[dict], decision: dict, now: float) -> dict:
        if _has_untrusted(batch):
            decision = dict(decision, action="suggest")
            decision["reason"] = (decision["reason"] + " (downgraded: triggered by third-party email/calendar content; needs your OK)").strip()
            return await self._emit_card(batch, decision, now, untrusted=True)
        if self._is_risky(decision):
            decision = dict(decision, action="suggest")
            decision["reason"] = (decision["reason"] + " (downgraded: act looked outbound/spend/destructive)").strip()
            return await self._emit_card(batch, decision, now)
        self._prune(self._act_times, now)
        if len(self._act_times) >= self.settings.max_acts_per_hour:
            decision = dict(decision, action="suggest")
            decision["reason"] += " (act limit reached; asking instead)"
            return await self._emit_card(batch, decision, now)
        self._act_times.append(now)
        try:
            await self._call(self._run_task, decision["goal"], reason=decision["reason"], source="proactive",
                             autonomous=True, untrusted=False)
        except Exception as e:
            log.exception("run_task failed")
            return self._record("act", "failed", batch, decision, f"run_task error: {type(e).__name__}")
        # Transparency card: outside the per-hour limit, but it counts toward (and yields to) the daily card budget:
        # over it, the owner sees the work in the digest instead of one more card.
        reason = decision["reason"]
        if self._transparency_card_allowed():
            await self._publish(self._make_card("info", f"Working on it: {decision['title']}", decision["body"],
                                                decision["reason"], [DISMISS], None))
        else:
            reason = (reason + " (daily card budget spent: no 'working on it' card; it will be in the digest)").strip()
        return self._record("act", "started", batch, decision, reason)

    @staticmethod
    def _transparency_card_allowed() -> bool:
        try:
            from hub.autonomy import cardbudget
            if cardbudget.over_cap():
                return False
            cardbudget.note_card(cardbudget.KIND_NOTE)
        except Exception:  # noqa: BLE001 - cannot tell: show it (the owner is never left uninformed)
            log.debug("card budget unavailable for the transparency card", exc_info=True)
        return True

    def _make_card(self, level: str, title: str, body: str, reason: str, actions: list[dict],
                   goal: str | None, untrusted: bool = False, why: str = "") -> dict:
        card = {"id": self._id(), "ts": datetime.fromtimestamp(self._clock(), timezone.utc).isoformat(timespec="seconds"),
                "level": level, "title": title, "body": body, "reason": reason, "actions": actions}
        if why:
            card["why"] = why
        if goal:
            self._cards[card["id"]] = {"goal": goal, "reason": reason, "untrusted": untrusted}
            while len(self._cards) > 100:
                self._cards.pop(next(iter(self._cards)))
        return card

    async def _publish(self, card: dict) -> None:
        await self._call(self._publish_card, card)

    async def _emit_card(self, batch: list[dict], decision: dict, now: float, untrusted: bool = False) -> dict:
        s = self.settings
        top = _top(batch)
        sev = normalize_severity(top.get("severity"))
        action = decision["action"]
        level = "suggest" if action == "suggest" else ("warn" if SEVERITY_RANK[sev] >= 1 else "info")

        # Cooldown is per (kind, key): two different calendar items must not silence
        # each other (the old (kind, severity) key did exactly that).
        ckey = (top.get("kind", ""), _cooldown_scope(top))
        last = self._kind_last.get(ckey)
        if last is not None and now - last < s.kind_cooldown_s and sev != "critical":
            return self._record(action, "suppressed", batch, decision,
                                f"cooldown for {ckey[0]}/{ckey[1][:40]} ({int(s.kind_cooldown_s - (now - last))}s left)")

        dkey = (level, decision["title"].lower(), decision["body"].lower())
        self._dedupe = {k: t for k, t in self._dedupe.items() if now - t < s.dedupe_window_s}
        if dkey in self._dedupe:
            return self._record(action, "suppressed", batch, decision, "duplicate of a recent card")

        self._prune(self._card_times, now)
        if len(self._card_times) >= s.max_cards_per_hour:
            return self._record(action, "suppressed", batch, decision,
                                f"rate limit: {s.max_cards_per_hour} cards/hour reached")

        from hub.autonomy.attention import Nudge
        exp_min = decision.get("expires_in_min")
        nudge = Nudge(title=decision["title"], body=decision["body"], kind=str(top.get("kind", "")),
                      key=_cooldown_scope(top), severity=sev, tier="card", critical=sev == "critical",
                      safety_critical=any(x.get("safety_critical") is True for x in batch),
                      tainted=untrusted or _has_untrusted(batch),
                      value=decision.get("value") or ("high" if sev == "critical" else "med"),
                      expires_at=None if exp_min is None else now + exp_min * 60.0, why=_batch_why(batch))
        rt = self.attention.submit(nudge)
        if rt.surface == "drop":
            return self._record(action, "suppressed", batch, decision, f"attention: {rt.reason}")
        if rt.surface == "digest":
            return self._record(action, "deferred", batch, decision, f"attention: held for digest ({rt.reason})")

        goal = decision.get("goal") if action in ("suggest", "act") else None
        actions = [ACCEPT, DISMISS] if (action == "suggest" and goal) else [DISMISS]
        card = self._make_card(level, decision["title"], decision["body"], decision["reason"], actions, goal,
                               untrusted=untrusted or _has_untrusted(batch), why=_batch_why(batch))
        try:
            await self._publish(card)
        except Exception as e:
            log.exception("publish_card failed")
            return self._record(action, "failed", batch, decision, f"publish error: {type(e).__name__}")
        self._card_times.append(now)
        self._kind_last[ckey] = now
        self._dedupe[dkey] = now
        return self._record(action, "emitted", batch, decision, decision["reason"])

    # ------------------------------------------------------ card actions

    async def handle_action(self, card_id: str, action_id: str) -> bool:
        """Handle a client `proactive_action`. 'accept' runs the card's goal
        via run_task (the user just approved it; run_task still risk-gates)."""
        info = self._cards.get(card_id)
        if action_id != "accept" or not info:
            self._cards.pop(card_id, None)
            return False
        self._cards.pop(card_id, None)
        # The user approved the goal, but if third-party content shaped it, the
        # run is still flagged untrusted so run_task confirms exec/network/outbound.
        await self._call(self._run_task, info["goal"], reason=f"user accepted: {info['reason']}",
                         source="proactive", autonomous=False, untrusted=bool(info.get("untrusted")))
        return True
