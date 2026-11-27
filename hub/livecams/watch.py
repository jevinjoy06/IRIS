"""Standing watches on public live feeds (design section 6): scheduled sampling, alerts only.

* In memory only. A hub restart ends every watch (nothing is persisted but ``stream_events`` metadata).
* One asyncio task per watch; at most ``MAX_WATCHES`` live. ``stop_all`` cancels the tasks synchronously, so the kill
  switch (``killswitch.on_pause``), local-only mode and ``live_ingest_enabled=false`` stop sampling within the 2 s bound
  (the loop also re-checks ``ingest_policy.enabled()`` every <=1 s slice).
* A watch has no path to tools: a match only publishes a templated alert card + a ``live_ingest`` event.
* GPU arbiter (never evicts the agent model): vision runs only on a model that is ALREADY resident and only while no
  foreground turn is running; otherwise ``vision_lite`` on the CPU (``num_gpu=0``) if the owner configured one, else
  the check is deferred (newest frame kept). Courtesy light mode defers everything.
* Budgets: per-watch ``max_checks`` / ``max_checks_per_hour`` and the global ``bg_gpu_s_per_day`` ledger. Exhaustion
  pauses the watch with a card (never a silent stop). Breaker: 2 vision failures in 10 min pause every watch 10 min.
"""
from __future__ import annotations

import asyncio
import logging
import re
import time
from dataclasses import dataclass, field
from typing import Awaitable, Callable

from hub import events, models
from hub.livecams import analyze, decode, fetch, frames, ingest_policy, service, watch_compile

log = logging.getLogger("iris.livecams.watch")

MAX_WATCHES = 3
MAX_FINISHED = 20
DEFAULT_DURATION_MIN, MAX_DURATION_MIN = 30, 240
DEFAULT_INTERVAL_S, MAX_INTERVAL_S = 30, 600
DEFAULT_MAX_CHECKS, DEFAULT_MAX_PER_HOUR = 60, 20
HEARTBEAT_S = 600.0
CONFIDENCE = 0.7
COOLDOWN_S = 600.0
BREAKER_FAILS, BREAKER_WINDOW_S, BREAKER_PAUSE_S = 2, 600.0, 600.0
SLICE_S = 1.0
LITE_TIMEOUT_S = 45.0
EVIDENCE_MAX = 120

NOW: Callable[[], float] = time.time
SLEEP: Callable[[float], Awaitable] = asyncio.sleep


class WatchError(ValueError):
    """A watch could not be started or changed (message is safe to show the owner)."""


@dataclass(eq=False)
class Watch:
    id: str
    feed_id: str
    feed_name: str
    condition: str
    question: str
    text_match: str | None
    interval_s: int
    until: float
    max_alerts: int
    max_checks: int
    device: str
    created: float
    status: str = "active"            # active | paused | done | stopped
    paused_reason: str = ""
    checks: int = 0
    alerts: int = 0
    last_check: float | None = None
    streak: int = 0
    last_alert: float = 0.0
    deferred: int = 0
    check_times: list = field(default_factory=list)
    last_analysed: bytes | None = field(default=None, repr=False)
    last_analysed_at: float = 0.0
    task: asyncio.Task | None = field(default=None, repr=False)
    spec: object = field(default=None, repr=False)

    def describe(self) -> dict:
        return {"id": self.id, "feed_id": self.feed_id, "feed": self.feed_name, "condition": self.condition,
                "question": self.question, "interval_s": self.interval_s, "until": self.until,
                "max_alerts": self.max_alerts, "max_checks": self.max_checks, "status": self.status,
                "paused_reason": self.paused_reason, "checks": self.checks, "alerts": self.alerts,
                "last_check": self.last_check, "device": self.device}


async def arbitrate() -> str:
    """'gpu' (a vision model is already resident and no turn is running), 'lite' (CPU vision_lite) or 'defer'."""
    if models.courtesy_light():
        return "defer"
    from hub.autonomy import lane
    try:
        busy = bool(lane.should_yield())
    except Exception as e:  # noqa: BLE001 - cannot tell: behave as busy
        log.warning("lane state unreadable, treating as busy: %s", type(e).__name__)
        busy = True
    lite = "lite" if models.has("vision_lite") else "defer"
    if busy:
        return lite
    vision = models.get("vision")
    try:
        resident = await models.resident_models()
    except Exception:  # noqa: BLE001
        resident = {}
    if vision and vision in resident:
        return "gpu"
    return lite


class Manager:
    def __init__(self) -> None:
        self._watches: dict[str, Watch] = {}
        self._n = 0
        self._vision_fails: list[float] = []
        self._breaker_until = 0.0
        self._hooked = False

    # ---- introspection
    def active_count(self) -> int:
        return sum(1 for w in self._watches.values() if w.status in ("active", "paused"))

    def list(self) -> list[dict]:
        return [w.describe() for w in self._watches.values()]

    def get(self, wid: str) -> Watch | None:
        return self._watches.get(wid)

    # ---- kill switch hook
    def ensure_hooked(self) -> None:
        if self._hooked:
            return
        from hub.autonomy import killswitch
        killswitch.on_pause(self.on_kill)
        self._hooked = True

    def on_kill(self) -> None:
        self.stop_all("kill switch")

    # ---- lifecycle
    async def start(self, feed: str, condition: object, *, duration_min: object = None, interval_s: object = None,
                    device: str = "", max_alerts: int = 1) -> dict:
        if not ingest_policy.enabled():
            raise WatchError(ingest_policy.disabled_reason() or "live ingest is off")
        spec, why = service.resolve(feed)
        if spec is None:
            raise WatchError(why)
        if not service.permissions(spec.entry_id)["watch"]:
            raise WatchError("watching this feed is switched off in its settings")
        if self.active_count() >= MAX_WATCHES:
            raise WatchError(f"at most {MAX_WATCHES} watches at once; stop one first")
        try:
            compiled = await watch_compile.compile_condition(condition)
        except watch_compile.ConditionError as e:
            service.audit_op(spec.entry_id, "refused", outcome="watch_condition")
            raise WatchError(str(e)) from e
        if self.active_count() >= MAX_WATCHES:       # the compile awaited: re-check the cap
            raise WatchError(f"at most {MAX_WATCHES} watches at once; stop one first")
        dur = _num(duration_min, DEFAULT_DURATION_MIN, 1, MAX_DURATION_MIN)
        every = _num(interval_s, max(DEFAULT_INTERVAL_S, spec.min_interval_s), spec.min_interval_s, MAX_INTERVAL_S)
        self._prune_finished()
        self._n += 1
        now = NOW()
        w = Watch(id=f"w_{self._n}", feed_id=spec.entry_id, feed_name=spec.name, condition=compiled["condition"],
                  question=compiled["question"], text_match=compiled["text_match"], interval_s=every,
                  until=now + dur * 60, max_alerts=max(1, min(int(max_alerts), 5)), max_checks=DEFAULT_MAX_CHECKS,
                  device=device, created=now, spec=spec)
        self._watches[w.id] = w
        self.ensure_hooked()
        w.task = asyncio.get_running_loop().create_task(self._run(w))
        w.task.add_done_callback(_swallow)
        _audit("watch_start", w)
        service.notify_changed()
        return w.describe()

    def _prune_finished(self) -> None:
        """Bound memory: keep only the newest MAX_FINISHED done/stopped watches (create-stop loops cannot grow it)."""
        done = [k for k, w in self._watches.items() if w.status in ("done", "stopped")]
        for k in done[:-MAX_FINISHED] if MAX_FINISHED else done:
            self._watches.pop(k, None)

    def stop(self, wid: str, reason: str = "stopped by you") -> bool:
        w = self._watches.get(wid)
        if w is None or w.status in ("done", "stopped"):
            return False
        self._finish(w, "stopped", reason)
        return True

    def stop_all(self, reason: str = "stopped") -> int:
        n = 0
        for w in list(self._watches.values()):
            if w.status in ("active", "paused"):
                self._finish(w, "stopped", reason)
                n += 1
        service.clear_state()
        return n

    def pause(self, wid: str, reason: str = "paused by you") -> bool:
        w = self._watches.get(wid)
        if w is None or w.status != "active":
            return False
        w.status, w.paused_reason = "paused", reason
        _audit("watch_pause", w, reason)
        service.notify_changed()
        return True

    def resume(self, wid: str) -> bool:
        w = self._watches.get(wid)
        if w is None or w.status != "paused" or not ingest_policy.enabled():
            return False
        w.status, w.paused_reason = "active", ""
        _audit("watch_resume", w)
        service.notify_changed()
        return True

    def delete(self, wid: str) -> bool:
        w = self._watches.get(wid)
        if w is None:
            return False
        if w.status in ("active", "paused"):
            self._finish(w, "stopped", "deleted by you")
        self._watches.pop(wid, None)
        return True

    def reset(self) -> None:
        """Tests / hub shutdown: stop everything and forget it."""
        self.stop_all("shutdown")
        self._watches.clear()
        self._vision_fails.clear()
        self._breaker_until = 0.0

    def _finish(self, w: Watch, status: str, reason: str) -> None:
        w.status, w.paused_reason = status, reason
        if w.task is not None and not w.task.done():
            w.task.cancel()
        frames.BUFFER.clear(w.feed_id)
        w.last_analysed = None
        _audit("watch_done" if status == "done" else "watch_stop", w, reason)
        service.notify_changed()

    # ---- the loop
    async def _run(self, w: Watch) -> None:
        try:
            while w.status in ("active", "paused"):
                if not ingest_policy.enabled():
                    self.stop_all("live ingest was switched off")
                    return
                now = NOW()
                if now >= w.until:
                    self._finish(w, "done", "time is up")
                    return
                if w.status == "paused" or now < self._breaker_until:
                    await SLEEP(SLICE_S)
                    continue
                await self._tick(w)
                waited = 0.0
                while waited < w.interval_s and w.status == "active":
                    await SLEEP(min(SLICE_S, w.interval_s - waited))
                    waited += SLICE_S
                    if not ingest_policy.enabled():
                        break
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001 - a watch bug must end that watch loudly, not the hub
            log.exception("watch %s crashed", w.id)
            self._pause_card(w, f"stopped after an internal error ({type(e).__name__})", status="stopped")

    def _budget_problem(self, w: Watch, now: float) -> str | None:
        w.check_times[:] = [t for t in w.check_times if now - t < 3600]
        if w.checks >= w.max_checks:
            return "reached its check limit"
        if len(w.check_times) >= DEFAULT_MAX_PER_HOUR:
            return "reached its hourly check limit"
        try:
            from hub.autonomy import budgets
            if budgets.check_global()["remaining"]["gpu_s"] <= 0:
                return "the daily background model budget is used up"
        except Exception as e:  # noqa: BLE001 - unreadable budget must not buy extra spend
            log.warning("budget unreadable, pausing watch: %s", type(e).__name__)
            return "the background budget could not be read"
        return None

    async def _tick(self, w: Watch) -> None:
        now = NOW()
        problem = self._budget_problem(w, now)
        if problem:
            self._pause_card(w, problem)
            return
        gpu_s = 0.0
        try:
            with service.activity(w.feed_id, "watch_check"):
                fr, _fresh = await service.grab(w.spec, side=decode.WATCH_SIDE)
                heartbeat = now - w.last_analysed_at >= HEARTBEAT_S
                if not (heartbeat or frames.changed(w.last_analysed, fr.jpeg)):
                    return
                route = await arbitrate()
                if route == "defer":
                    w.deferred += 1
                    service.audit_op(w.feed_id, "watch_check", outcome="deferred")
                    return
                lite = route == "lite"
                t0 = time.monotonic()
                res = await analyze.analyze(
                    [fr.jpeg], feed_name=w.feed_name, question=w.question, watch_condition=w.condition, background=True,
                    role="vision_lite" if lite else "vision", options={"num_gpu": 0} if lite else None,
                    timeout=LITE_TIMEOUT_S if lite else 120.0)
                gpu_s = 0.0 if lite else time.monotonic() - t0
        except (fetch.FetchError, decode.DecodeError) as e:
            self._on_feed_error(w, e)
            return
        self._charge(gpu_s)
        if not res.get("ok"):
            if res.get("deferred"):
                w.deferred += 1
                return
            self._vision_failed(now)
            service.audit_op(w.feed_id, "watch_check", outcome="model_failed")
            return
        w.checks += 1
        w.check_times.append(now)
        w.last_check, w.last_analysed, w.last_analysed_at = now, fr.jpeg, now
        service.audit_op(w.feed_id, "watch_check", frames_n=1, model=res.get("model", ""), outcome="ok", gpu_s=gpu_s,
                         scrubbed=res.get("scrubbed", 0))
        self._evaluate(w, res, now)

    def _charge(self, gpu_s: float) -> None:
        if gpu_s <= 0:
            return
        try:
            from hub.autonomy import budgets
            budgets.charge(gpu_s=gpu_s)
        except Exception as e:  # noqa: BLE001
            log.warning("budget charge failed: %s", type(e).__name__)

    def _vision_failed(self, now: float) -> None:
        self._vision_fails = [t for t in self._vision_fails if now - t < BREAKER_WINDOW_S] + [now]
        if len(self._vision_fails) >= BREAKER_FAILS:
            self._breaker_until = now + BREAKER_PAUSE_S
            self._vision_fails.clear()
            _card("live-ingest-breaker", "Live watches paused",
                  "The vision model failed twice; watches are paused for 10 minutes.")

    def _on_feed_error(self, w: Watch, e: Exception) -> None:
        code = getattr(e, "code", "decode")
        service.audit_op(w.feed_id, "watch_check", outcome=f"feed_{code}")
        if code in ("cooling", "circuit_open", "disabled", "refused", "policy", "decode"):
            self._pause_card(w, "the feed is unavailable or asked IRIS to slow down")

    def _evaluate(self, w: Watch, res: dict, now: float) -> None:
        m = res.get("match") or {}
        met = bool(m.get("met")) and float(m.get("confidence", 0.0)) >= CONFIDENCE
        text_hit = False
        if w.text_match:
            try:
                rx = re.compile(w.text_match, re.I)
                text_hit = any(rx.search(t[:80]) for t in res.get("text_seen", []))
            except re.error:
                text_hit = False
        w.streak = w.streak + 1 if met else 0
        if (w.streak >= 2 or text_hit) and now - w.last_alert >= (COOLDOWN_S if w.alerts else 0):
            self._alert(w, m.get("evidence", ""), now)

    def _alert(self, w: Watch, evidence: str, now: float) -> None:
        w.alerts += 1
        w.last_alert, w.streak = now, 0
        ev = analyze._fence(evidence, EVIDENCE_MAX)
        hhmm = time.strftime("%H:%M", time.localtime(now))
        body = f"{w.feed_name}: {w.condition} (seen {hhmm})" + (f' - "{ev}"' if ev else "")
        service.audit_op(w.feed_id, "watch_alert", outcome="alert")
        _audit("watch_alert", w)
        _card(f"live-watch-{w.id}-{w.alerts}", "Live watch", body, watch_id=w.id, feed_id=w.feed_id)
        events.publish("live_ingest", {"type": "watch_alert", "watch_id": w.id, "feed_id": w.feed_id, "ts": now})
        if w.alerts >= w.max_alerts:
            self._finish(w, "done", "alert delivered")

    def _pause_card(self, w: Watch, why: str, status: str = "paused") -> None:
        if w.status in ("done", "stopped"):
            return
        w.status, w.paused_reason = status, why
        _card(f"live-watch-{w.id}-pause", "Live watch paused", f"{w.feed_name}: {w.condition} - {why}.", watch_id=w.id,
              feed_id=w.feed_id)
        _audit("watch_pause", w, why)
        service.notify_changed()


def _num(v: object, default: int, lo: int, hi: int) -> int:
    if v is None or isinstance(v, bool):
        return max(lo, min(hi, default))
    try:
        return max(lo, min(hi, int(v)))
    except (TypeError, ValueError):
        return max(lo, min(hi, default))


def _swallow(t: asyncio.Task) -> None:
    if not t.cancelled():
        t.exception()


def _card(card_id: str, title: str, body: str, **extra) -> None:
    try:
        events.publish("proactive", {"type": "proactive", "card": {
            "id": card_id, "kind": "info", "title": title, "body": body[:400],
            "actions": [{"id": "stop_watch", "label": "Stop watch"}, {"id": "open_feed", "label": "Open feed"}], **extra}})
    except Exception as e:  # noqa: BLE001
        log.warning("watch card publish failed: %s", type(e).__name__)


def _audit(action: str, w: Watch, reason: str = "") -> None:
    try:
        from hub.autonomy import audit
        audit.record("system", action, "live_watch", w.id, initiator="user", source="live_ingest",
                     detail={"feed": w.feed_id, "reason": reason[:80], "checks": w.checks, "alerts": w.alerts})
    except Exception as e:  # noqa: BLE001 - audit trouble is logged, never blocks stopping a watch
        log.warning("watch audit failed: %s", type(e).__name__)


MANAGER = Manager()
