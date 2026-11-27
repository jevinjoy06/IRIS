"""PlayRunner: runs the registered plays, event-driven plus timed.

* Events (``observe``): device context frames, task activity and signals feed the plays; a play that
  says "something changed" wakes the loop immediately.
* Timed: the loop sleeps until the earliest ``next_due`` (at most ``MAX_SLEEP_S``), so "20 minutes
  before class" is as precise as the clock, not as slow as a poll.
* Per (play, key) cooldown and per-play daily cap come from the play; shadow mode logs what a play
  WOULD have said (``play_fires.shadow=1``) and publishes nothing; a crashing play is isolated.
* ``plays_enabled=false`` or ``plays_disabled=[id]`` stops a play; nothing runs.

Clock, sleep and settings are injected (``FakeClock``) so tests are deterministic.
Settings: ``plays_enabled``, ``plays_disabled``, ``plays_shadow_days``, ``plays_polish`` + the budgets
read by ``deliver``. Tables: see ``store.py``. Events published: cards via ``publish_card``.
"""
from __future__ import annotations

import asyncio
import fnmatch
import inspect
import json
import logging
import uuid
from datetime import datetime
from typing import Any, Awaitable, Callable

from hub.proactive import feedback
from hub.proactive.clock import Clock
from hub.proactive.plays import compose, deliver, learning, store
from hub.proactive.plays.base import Candidate, Draft, Play
from hub.proactive.plays.state import PlayState

log = logging.getLogger("iris.plays.runner")

MAX_SLEEP_S = 60.0
GATHER_TIMEOUT_S = 10.0
WHEN_TIMEOUT_S = 10.0


class PlayRunner:
    def __init__(
        self,
        plays: list[Play],
        state: PlayState,
        publish_card: Callable[[dict], Any],
        *,
        clock: Clock | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        polish_fn: Callable[[str], Awaitable[str]] | None = None,
        id_fn: Callable[[], str] = lambda: uuid.uuid4().hex[:12],
        gather_timeout: float = GATHER_TIMEOUT_S,
    ):
        self.plays = list(plays)
        self.state = state
        self._publish = publish_card
        self.clock = clock or state.clock
        self._sleep = sleep
        self._polish_fn = polish_fn
        self._id = id_fn
        self.gather_timeout = gather_timeout
        self._wake = asyncio.Event()
        self._task: asyncio.Task | None = None
        self._stop = False
        self.errors: list[tuple[str, str]] = []  # (play id, exception name), most recent last
        self.log: list[dict] = []                # recent tick outcomes, for tests and the debug view

    # ------------------------------------------------------------ lifecycle

    def start(self) -> None:
        if self._task is None or self._task.done():
            self._stop = False
            self._task = asyncio.get_running_loop().create_task(self.run(), name="plays-runner")

    async def stop(self) -> None:
        self._stop = True
        self._wake.set()
        if self._task is not None:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
            self._task = None

    async def run(self) -> None:
        while not self._stop:
            try:
                await self.tick()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                log.exception("plays tick failed")
            delay = self._sleep_for()
            self._wake.clear()
            try:
                await asyncio.wait_for(self._wake.wait(), timeout=delay)
            except asyncio.TimeoutError:
                pass

    def _sleep_for(self) -> float:
        now = self.clock.now()
        delay = MAX_SLEEP_S
        if not self.state.conf().get("plays_enabled", True):
            return MAX_SLEEP_S
        for play in self.plays:
            try:
                due = play.next_due(self.state, now)
            except Exception:  # noqa: BLE001
                continue
            if due is not None:
                delay = min(delay, max(0.5, (due - now).total_seconds()))
        return delay

    # --------------------------------------------------------------- events

    def observe(self, topic: str, payload: dict) -> None:
        """Feed an event (devices/activity/signals). Never raises."""
        if not isinstance(payload, dict):
            return
        if topic == "devices":
            try:
                from hub import devices as _devices
                hub_id = _devices.get_hub_device_id()
                self.state.note_devices([d for d in payload.get("devices") or []
                                         if isinstance(d, dict) and d.get("device_id") != hub_id])
            except Exception:  # noqa: BLE001
                log.exception("note_devices failed")
            for d in payload.get("devices") or []:
                ctx = (d or {}).get("context") if isinstance(d, dict) else None
                if isinstance(ctx, dict) and isinstance(ctx.get("idle_s"), (int, float)) and ctx["idle_s"] < 60:
                    self.state.note_activity()
                    break
        elif topic == "activity":
            ev = payload.get("event") or {}
            if ev.get("kind") == "task_started" and (ev.get("data") or {}).get("source", "user") == "user":
                self.state.note_activity()
        for play in self.plays:
            if topic in play.subscribes:
                try:
                    if play.observe(topic, payload, self.state):
                        self._wake.set()
                except Exception:  # noqa: BLE001
                    log.exception("play %s observe failed", play.id)
                    self.errors.append((play.id, "observe"))
        if topic in ("devices", "activity"):
            self._wake.set()  # activity may be what a play was waiting for

    def absorbs(self, signal: dict) -> bool:
        """True if a LIVE play replaces this signal (e.g. the poller's 07:00 'briefing:*')."""
        key = str(signal.get("key") or "")
        if not key:
            return False
        for play in self.plays:
            if self.mode(play) == "on" and any(fnmatch.fnmatchcase(key, g) for g in play.absorbs):
                return True
        return False

    # ----------------------------------------------------------------- modes

    def mode(self, play: Play) -> str:
        """'off' | 'shadow' | 'on'. Order: master switch, disabled list, mute, config override,
        play default, then the shadow window for a new play."""
        conf = self.state.conf()
        if not conf.get("plays_enabled", True):
            return "off"
        try:
            disabled = json.loads(conf.get("plays_disabled") or "[]")
        except ValueError:
            disabled = []
        if play.id in disabled:
            return "off"
        now_ts = self.clock.time()
        cfg = store.get_config(play.id)
        if cfg.get("muted_until") and cfg["muted_until"] > now_ts:
            return "off"
        mode = cfg.get("mode") or play.default
        if mode == "off":
            return "off"
        if mode == "shadow":
            return "shadow"
        # mode == 'on': a new play still has to earn live delivery unless the user graduated it
        days = play.shadow_days
        if not cfg.get("graduated") and days > 0:
            days = int(conf.get("plays_shadow_days", days)) if "plays_shadow_days" in conf else days
            first = cfg.get("first_fire")
            if days > 0 and (first is None or now_ts - first < days * 86400):
                return "shadow"
        return "on"

    def set_mode(self, play_id: str, mode: str) -> None:
        """User control: 'on' (graduates out of shadow), 'off', 'shadow'."""
        if mode not in ("on", "off", "shadow"):
            raise ValueError(mode)
        store.set_config(play_id, mode=mode, graduated=1 if mode == "on" else 0, muted_until=None)

    # ------------------------------------------------------------------ tick

    async def tick(self) -> list[dict]:
        """One pass over every play. Returns the card dicts it published."""
        published: list[dict] = []
        if not self.state.conf().get("plays_enabled", True):
            return published
        for play in self.plays:
            mode = self.mode(play)
            if mode == "off":
                continue
            try:
                published += await self._run_play(play, mode)
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001 - isolate: one bad play never stops the others
                log.exception("play %s crashed", play.id)
                self.errors.append((play.id, type(e).__name__))
                del self.errors[:-50]
        published += await self._republish_snoozes()
        return published

    async def _run_play(self, play: Play, mode: str) -> list[dict]:
        now = self.clock.now()
        try:
            cands = await asyncio.wait_for(asyncio.to_thread(play.when, self.state, now), WHEN_TIMEOUT_S)
        except asyncio.TimeoutError:
            log.warning("play %s when() timed out", play.id)
            self.errors.append((play.id, "timeout"))
            return []
        out: list[dict] = []
        for cand in cands or []:
            card = await self._fire(play, cand, mode)
            if card:
                out.append(card)
        return out

    async def _fire(self, play: Play, cand: Candidate, mode: str) -> dict | None:
        ts = self.clock.time()
        day = store.day_of(ts)
        # cooldown and daily cap are checked against live AND shadow so shadow mode behaves
        # exactly like live mode (what it logs is what it would have delivered)
        last = store.last_fired(play.id, cand.key)
        if last is not None and ts - last < play.cooldown_s:
            return None
        if play.daily_cap and store.play_count_today(play.id, day) >= play.daily_cap and mode == "on":
            return None
        try:
            evidence = await asyncio.wait_for(asyncio.to_thread(play.gather, cand, self.state),
                                              self.gather_timeout)
        except Exception as e:  # noqa: BLE001
            log.warning("play %s gather failed: %s", play.id, type(e).__name__)
            self.errors.append((play.id, "gather:" + type(e).__name__))
            return None
        draft = play.compose(cand, evidence)
        if draft is None:
            return None
        conf = self.state.conf()
        if conf.get("plays_polish"):
            draft.body = await compose.polish(draft.body, enabled=True, rewrite=self._polish_fn)

        cfg = store.get_config(play.id)
        if cfg.get("first_fire") is None:
            store.set_config(play.id, first_fire=ts)

        why = {"title": draft.title, "body": draft.body, "level": draft.level, "tier": draft.tier,
               "why": draft.why, "version": play.version}
        if mode == "shadow":
            store.record_fire(play.id, cand.key, ts, draft.tier, shadow=True, why=why)
            self.log.append({"play": play.id, "key": cand.key, "outcome": "shadow"})
            return None

        rt = deliver.route(draft, ceiling=learning.ceiling(play.id), conf=conf, clock=self.clock)
        why.update({"surface": rt.surface, "route": rt.reason, "spoken": rt.speak})
        if rt.surface == "digest":
            store.record_fire(play.id, cand.key, ts, "digest", why=why)
            self.log.append({"play": play.id, "key": cand.key, "outcome": "digest", "why": rt.reason})
            return None
        card = deliver.make_card(draft, rt, card_id=self._id(), ts_iso=self.clock.now().isoformat(timespec="seconds"),
                                 play=play.id, key=cand.key, version=play.version)
        store.record_fire(play.id, cand.key, ts, rt.surface, why=why, nudge_id=card["id"])
        store.bump_stat(play.id, "shown")
        store.mark_digest_shown(draft.digest_ids)
        res = self._publish(card)
        if inspect.isawaitable(res):
            await res
        self.log.append({"play": play.id, "key": cand.key, "outcome": rt.surface, "card": card["id"]})
        return card

    async def _republish_snoozes(self) -> list[dict]:
        out = []
        for item in feedback.due_snoozes(self.clock):
            card = item.get("card")
            if not isinstance(card, dict):
                continue
            card = dict(card, id=f"{item['nudge_id']}~{int(self.clock.time())}", snoozed_from=item["nudge_id"],
                        ts=self.clock.now().isoformat(timespec="seconds"))
            res = self._publish(card)
            if inspect.isawaitable(res):
                await res
            out.append(card)
        return out

    # -------------------------------------------------------------- feedback

    def handle_feedback(self, nudge_id: str, verdict: str, *, until: Any = None, card: dict | None = None) -> dict | None:
        """Record a verdict, update the play's acceptance and keep a snoozed card for re-delivery."""
        meta = card if isinstance(card, dict) else None
        play_id = (meta or {}).get("play")
        key = (meta or {}).get("key")
        if not play_id:
            known = store.fires_for_nudge(nudge_id)
            if known:
                play_id, key = known["play"], known["key"]
        row = feedback.record(nudge_id, verdict, play=play_id, key=key, until=until, card=meta, clock=self.clock)
        if row and play_id:
            learning.apply_feedback(play_id, verdict, self.clock.time())
        return row

    # --------------------------------------------------------------- reports

    def describe(self) -> list[dict]:
        out = []
        for p in self.plays:
            out.append({"id": p.id, "name": p.name or p.id, "area": getattr(p, "area", ""), "default": p.default,
                        "mode": self.mode(p), "acceptance": learning.acceptance_rate(p.id),
                        "ceiling": learning.ceiling(p.id), "stats": store.get_stats(p.id)})
        return out
