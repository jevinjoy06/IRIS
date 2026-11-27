"""Lane v2: the VRAM arbiter (autonomy refresh R05, design section 5.4, invariant I11).

One model-heavy holder at a time. Foreground (a user turn) never waits for background work:

* ``foreground(turn_id)`` never takes the holder lock. On entry it raises the yield flag and *cancels the holder's
  in-flight model call* (model calls have no side effects); an in-flight tool call is left to finish and the runner
  sees ``ticket.should_yield()`` at its loop head and stops with ``stop_reason="preempted"``.
* ``background(owner, heavy=True)`` queues FIFO on one ``asyncio.Lock`` and only becomes the holder once
  ``ready()``: no foreground turn for ``quiet_s``, Ollama healthy (or the supervisor permits light work), no
  recent ``ModelStalled``, not paused, and GPU courtesy (light mode) off.

Model calls made by a holder go through ``Ticket.model_call`` / ``guard_model``: the call is raced against the
ticket's preempt event, so a yield returns control in the same event-loop turn (the lane never awaits the
cancelled call; even a stream that swallows cancellation cannot hold the foreground up).

Heartbeat: the holder calls ``ticket.progress()`` per step; ``lane.heartbeat()`` reports staleness (> 120 s is a
supervisor input).

Composition with other signals (all injectable via ``ReadyInputs`` so tests need no GPU/DB):
  paused      <- ``killswitch.is_paused`` (pause also preempts the holder via the component's on_pause hook)
  ollama      <- ``ollama_health.is_degraded`` / ``stalled_models``
  courtesy    <- ``models.courtesy_light()`` when present (R3 GPU courtesy / light mode) or the proactive
                 engine's ``lane_paused``; entering light mode preempts the holder immediately
  light_ok    <- supervisor fallback permits light (non-heavy) work (default: no)

``COMPONENT`` (name ``lane``) wraps the proactive engine's ``_run_task_body`` so unattended proactive ``act`` runs
hold the lane (same pattern as ``killswitch._install_guard``; no ``engine.py`` edit). ``scheduler._safe_run``
goes through ``default()``.
"""
from __future__ import annotations

import asyncio
import contextlib
import contextvars
import logging
from dataclasses import dataclass
from typing import Any, AsyncIterator, Awaitable, Callable

from hub import clock as hub_clock

log = logging.getLogger("iris.autonomy.lane")

QUIET_S = 5.0          # no foreground turn for this long before background may start
POLL_S = 1.0           # re-check readiness at least this often (clock time)
STALE_S = 120.0        # heartbeat older than this is a supervisor input


class Preempted(Exception):
    """A holder's model call was cancelled (or its hold ended) because the lane asked it to yield."""


def _default_paused() -> bool:
    from hub.autonomy import killswitch
    return killswitch.is_paused()  # fails closed on its own


def _default_ollama_ok() -> bool:
    try:
        from hub import ollama_health
        return not (ollama_health.enabled() and ollama_health.is_degraded())
    except Exception:  # noqa: BLE001 - health module trouble must not wedge the lane
        log.exception("lane: ollama_health unreadable; assuming ok")
        return True


def _default_stalled() -> bool:
    try:
        from hub import ollama_health
        return bool(ollama_health.enabled() and ollama_health.stalled_models())
    except Exception:  # noqa: BLE001
        return False


def _default_courtesy() -> bool:
    try:
        from hub import models
        fn = getattr(models, "courtesy_light", None)  # exists once R3 GPU courtesy is merged
        return bool(fn()) if fn else False
    except Exception:  # noqa: BLE001
        return False


@dataclass
class ReadyInputs:
    """Every external readiness signal, injectable. ``None`` fields use the live defaults."""
    paused: Callable[[], bool] | None = None
    ollama_ok: Callable[[], bool] | None = None
    stalled: Callable[[], bool] | None = None
    courtesy: Callable[[], bool] | None = None
    light_ok: Callable[[], bool] | None = None   # supervisor fallback permits light work while degraded

    def resolved(self) -> "ReadyInputs":
        return ReadyInputs(
            self.paused or _default_paused, self.ollama_ok or _default_ollama_ok,
            self.stalled or _default_stalled, self.courtesy or _default_courtesy,
            self.light_ok or (lambda: False))


current_ticket: contextvars.ContextVar["Ticket | None"] = contextvars.ContextVar("lane_ticket", default=None)


class Ticket:
    """A background hold. ``should_yield()`` is the runner's ``should_stop``; ``model_call`` is the cancel point."""

    def __init__(self, lane: "Lane", owner: str, heavy: bool) -> None:
        self.lane = lane
        self.owner = owner
        self.heavy = heavy
        self.preempted = False
        self.reason = ""
        self._evt = asyncio.Event()
        self._models: set[asyncio.Task] = set()
        self.started_at = lane._now()
        self.steps = 0
        self.side_effects = 0     # journal.begin calls under this hold (a replay would repeat them)

    def should_yield(self) -> bool:
        return self.preempted or self.lane.should_yield()

    def progress(self) -> None:
        self.steps += 1
        self.lane._last_progress = self.lane._now()

    def preempt(self, reason: str = "foreground") -> None:
        """Cancel in-flight model calls now. Idempotent; never awaits."""
        if not self.preempted:
            self.preempted, self.reason = True, reason
        self._evt.set()
        for t in list(self._models):
            t.cancel()

    async def model_call(self, call: Awaitable[Any]) -> Any:
        """Run one model call (coroutine or awaitable) so a yield cancels it. Raises ``Preempted``."""
        if self.should_yield():
            if asyncio.iscoroutine(call):
                call.close()
            self.preempt(self.reason or "yield")
            raise Preempted(self.reason)
        task = asyncio.ensure_future(call)
        self._models.add(task)
        waiter = asyncio.ensure_future(self._evt.wait())
        try:
            await asyncio.wait({task, waiter}, return_when=asyncio.FIRST_COMPLETED)
            if task.done() and not task.cancelled():
                self.progress()
                return task.result()
            if task.cancelled() and not self._evt.is_set():
                raise asyncio.CancelledError  # the call was cancelled by someone else
            task.cancel()
            task.add_done_callback(_swallow)
            raise Preempted(self.reason)
        except asyncio.CancelledError:
            task.cancel()
            task.add_done_callback(_swallow)
            raise
        finally:
            self._models.discard(task)
            waiter.cancel()


def _swallow(t: asyncio.Task) -> None:
    if not t.cancelled():
        t.exception()  # mark retrieved; a cancelled model call's error is irrelevant


def _enter_unattended_episode(owner: str):
    """Everything under a background hold is unattended: memory writes are routed to quarantine (I14)."""
    try:
        from hub.autonomy import quarantine
        if quarantine.episode.get() is None:
            return quarantine.episode.set(quarantine.WriteContext(
                source_kind="background", initiator="background", tainted=False, taint="", source_ref=owner))
    except Exception:  # noqa: BLE001 - never let bookkeeping break the lane; context_for still fails closed
        log.exception("could not mark the background hold as an unattended episode")
    return None


def _exit_unattended_episode(token) -> None:
    if token is not None:
        try:
            from hub.autonomy import quarantine
            quarantine.episode.reset(token)
        except (ValueError, RuntimeError):  # reset from another context: leave it, it dies with that context
            log.debug("quarantine episode token not resettable here")


def note_side_effect() -> None:
    """Called by ``journal.begin``: the current background hold has dispatched (or is dispatching) a side effect."""
    t = current_ticket.get()
    if t is not None:
        t.side_effects += 1


async def guard_model(call: Awaitable[Any]) -> Any:
    """Model-call seam: run ``call`` under the current ticket (no ticket = foreground/direct: just await)."""
    t = current_ticket.get()
    return await call if t is None else await t.model_call(call)


class Lane:
    def __init__(self, inputs: ReadyInputs | None = None, *, clock: Any = None,
                 quiet_s: float = QUIET_S, poll_s: float = POLL_S) -> None:
        self.active_turns = 0
        self.inputs = (inputs or ReadyInputs()).resolved()
        self.quiet_s = quiet_s
        self.poll_s = poll_s
        self._clk = clock
        self._bg_lock: asyncio.Lock | None = None
        self._changed: asyncio.Event | None = None
        self._holder: Ticket | None = None
        self._fg_last_end: float | None = None
        self._last_progress: float | None = None
        self.max_holders_seen = 0

    # ----- time (lazy so a Lane built before a SimClock is installed still follows it)
    def _c(self) -> Any:
        return self._clk or hub_clock.get()

    def _now(self) -> float:
        return self._c().monotonic()

    def _lock(self) -> asyncio.Lock:
        if self._bg_lock is None:  # bound lazily to the running loop
            self._bg_lock = asyncio.Lock()
        return self._bg_lock

    def _evt(self) -> asyncio.Event:
        if self._changed is None:
            self._changed = asyncio.Event()
        return self._changed

    # ----- state
    @property
    def holder(self) -> Ticket | None:
        return self._holder

    def should_yield(self) -> bool:
        """True while background work must stop at its next step: a foreground turn is in flight, autonomy is
        paused, GPU courtesy is active or Ollama is degraded."""
        if self.active_turns > 0:
            return True
        return self._blocked_reason(heavy=True, check_quiet=False) is not None

    def _blocked_reason(self, heavy: bool, check_quiet: bool = True) -> str | None:
        i = self.inputs
        try:
            if i.paused():
                return "paused"
            if i.courtesy():
                return "courtesy"
            if i.stalled():
                return "model_stalled"
            if not i.ollama_ok() and (heavy or not i.light_ok()):
                return "ollama_degraded"
        except Exception:  # noqa: BLE001 - an unreadable input fails closed
            log.exception("lane: readiness input failed; treating as not ready")
            return "input_error"
        if check_quiet:
            if self.active_turns > 0:
                return "foreground"
            if self._fg_last_end is not None and self._now() - self._fg_last_end < self.quiet_s:
                return "foreground_quiet"
        return None

    def not_ready_reason(self, heavy: bool = True) -> str | None:
        return self._blocked_reason(heavy)

    def ready(self, heavy: bool = True) -> bool:
        return self._blocked_reason(heavy) is None

    def heartbeat(self) -> dict:
        h = self._holder
        stale = None
        if h is not None:
            ref = self._last_progress if self._last_progress is not None else h.started_at
            stale = max(0.0, self._now() - max(ref, h.started_at))
        return {"holder": h.owner if h else None, "heavy": h.heavy if h else None, "stale_s": stale,
                "stale": bool(stale is not None and stale > STALE_S), "last_progress": self._last_progress,
                "foreground": self.active_turns}

    def preempt(self, reason: str = "signal") -> None:
        """Ask the holder (if any) to yield now: cancels its in-flight model call (pause/courtesy/supervisor)."""
        if self._holder is not None:
            self._holder.preempt(reason)

    # ----- foreground
    @contextlib.asynccontextmanager
    async def foreground(self, turn_id: Any = None) -> AsyncIterator[None]:
        self.active_turns += 1
        self.preempt("foreground")  # synchronous: the foreground never waits on background work
        try:
            yield
        finally:
            self.active_turns -= 1
            self._fg_last_end = self._now()
            self._evt().set()

    # ----- background
    @contextlib.asynccontextmanager
    async def background(self, owner: str = "background", heavy: bool = True) -> AsyncIterator[Ticket]:
        lock = self._lock()
        await lock.acquire()
        try:
            await self._wait_ready(heavy)
            ticket = Ticket(self, owner, heavy)
            self._holder = ticket
            self._last_progress = ticket.started_at
            self.max_holders_seen = max(self.max_holders_seen, 1)
            token = current_ticket.set(ticket)
            q_token = _enter_unattended_episode(owner)
            try:
                yield ticket
            finally:
                _exit_unattended_episode(q_token)
                current_ticket.reset(token)
                ticket.preempt("released")  # nothing may outlive the hold
                self._holder = None
        finally:
            lock.release()

    async def _wait_ready(self, heavy: bool) -> None:
        while not self.ready(heavy):
            evt = self._evt()
            evt.clear()
            if self.ready(heavy):
                return
            waiter = asyncio.ensure_future(evt.wait())
            sleeper = asyncio.ensure_future(self._c().sleep(self.poll_s))
            try:
                await asyncio.wait({waiter, sleeper}, return_when=asyncio.FIRST_COMPLETED)
            finally:
                for t in (waiter, sleeper):
                    t.cancel()
                await asyncio.gather(waiter, sleeper, return_exceptions=True)


_default = Lane()


def default() -> Lane:
    return _default


def set_default(lane: Lane) -> Lane:
    global _default
    prev, _default = _default, lane
    return prev


def foreground(turn_id: Any = None):
    return _default.foreground(turn_id)


def background(owner: str = "background", heavy: bool = True):
    return _default.background(owner, heavy)


def should_yield() -> bool:
    return _default.should_yield()


# ------------------------------------------------------------------------------------------ component

def _install(rt: Any) -> None:
    """Wrap the proactive engine's task body (holds the lane) and hook pause / courtesy signals to preempt."""
    lane = rt.lane
    eng = getattr(getattr(rt, "proactive", None), "engine", None)
    if eng is not None and getattr(eng, "_lane_orig_body", None) is None and hasattr(eng, "_run_task_body"):
        orig = eng._run_task_body

        async def laned(*args: Any, **kw: Any) -> Any:
            source = str(args[2]) if len(args) > 2 else str(kw.get("source", "proactive"))
            try:
                async with lane.background(f"proactive:{source}") as _t:
                    return await orig(*args, **kw)
            except Preempted:
                log.info("proactive %s preempted; the next tick will re-decide", source)

        eng._lane_orig_body = orig
        eng._run_task_body = laned
        orig_court = getattr(eng, "on_courtesy", None)
        if orig_court is not None:
            async def on_courtesy(event: str | None) -> Any:
                res = await orig_court(event)
                if event == "enter":
                    lane.preempt("courtesy")
                lane._evt().set()
                return res
            eng._lane_orig_courtesy = orig_court
            eng.on_courtesy = on_courtesy
    from hub.autonomy import killswitch

    def _on_pause() -> None:
        lane.preempt("paused")
    rt._lane_on_pause = _on_pause
    killswitch.on_pause(_on_pause)


def _uninstall(rt: Any) -> None:
    eng = getattr(getattr(rt, "proactive", None), "engine", None)
    if eng is not None:
        orig = getattr(eng, "_lane_orig_body", None)
        if orig is not None:
            eng._run_task_body = orig
            eng._lane_orig_body = None
        court = getattr(eng, "_lane_orig_courtesy", None)
        if court is not None:
            eng.on_courtesy = court
            eng._lane_orig_courtesy = None
    cb = getattr(rt, "_lane_on_pause", None)
    if cb is not None:
        from hub.autonomy import killswitch
        killswitch.remove_callback(cb)
        rt._lane_on_pause = None


COMPONENT = {"name": "lane", "start": _install, "stop": _uninstall}
