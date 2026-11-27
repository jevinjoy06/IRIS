"""``HubRuntime``: one object owning the proactive runtime, the scheduler loop and autonomy components.

``build_runtime(clock=None, models_backend=None)`` returns an independent runtime (nothing shared with another
one built in the same process except the SQLite DB and event bus). ``server.py``'s lifespan builds one and calls
``install()``; the testbed builds a fresh one per scenario.

``COMPONENTS`` is append-only (one entry per chunk): ``{"name", "init_tables"(conn), "start"(rt), "stop"(rt)}``;
every key but ``name`` is optional. A runtime copies the list when built.
"""
from __future__ import annotations

import inspect
import logging
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from hub import clock as hub_clock
from hub import models
from hub import scheduler
from hub.autonomy import approvals, audit, breaker, budgets, claims, digest, executor, explain, goals, grants, journal, killswitch, plans, presence, proposals, quarantine, selfcheck, selfeval, sources, supervisor, triggers, undo, wiring  # noqa: F401
from hub.autonomy import lane as lane_mod
from hub.checkpoints import store as checkpoint_store
from hub.persona import loops as open_loops
from hub.proactive import engine
from hub.watch import runner as watch_runner

log = logging.getLogger("iris.autonomy.runtime")

COMPONENTS: list[dict] = []
# One line per chunk, append only (a module's COMPONENT is {name, init_tables, start, stop}).
COMPONENTS.append(audit.COMPONENT)        # C07
COMPONENTS.append(killswitch.COMPONENT)   # C07
COMPONENTS.append(goals.COMPONENT)        # C16
COMPONENTS.append(presence.COMPONENT)     # C12
COMPONENTS.append(quarantine.COMPONENT)   # R15
COMPONENTS.append(supervisor.COMPONENT)   # R14
COMPONENTS.append(approvals.COMPONENT)    # R04
COMPONENTS.append(journal.COMPONENT)      # R04
COMPONENTS.append(budgets.COMPONENT)      # R06
COMPONENTS.append(lane_mod.COMPONENT)     # R05
COMPONENTS.append(grants.COMPONENT)      # R03
COMPONENTS.append(triggers.COMPONENT)     # R11
COMPONENTS.append(wiring.COMPONENT)       # W1 glue: ws_approvals, SourceHub (R12) feeds
COMPONENTS.append(breaker.COMPONENT)       # R13
COMPONENTS.append(claims.COMPONENT)        # R13
COMPONENTS.append(digest.COMPONENT)       # R10 digest tables (composed by the morning/eod plays)
COMPONENTS.append(explain.COMPONENT)      # R16 'why did you do that'
COMPONENTS.append(plans.COMPONENT)        # lane P (plan-then-approve): tables + restart sweep
COMPONENTS.append(undo.COMPONENT)         # R16 'undo that'
COMPONENTS.append(proposals.COMPONENT)    # R19 rule compiler + routine proposals
COMPONENTS.append(watch_runner.COMPONENT)   # W2 watch checker (no model; tick 30 s)
COMPONENTS.append(checkpoint_store.COMPONENT)   # C4 file snapshots (tables + sweep)
COMPONENTS.append(executor.COMPONENT)     # R07 goal executor (tick loop only when rt.run_executor / IRIS_GOAL_EXECUTOR=1)
COMPONENTS.append(selfcheck.COMPONENT)    # C25 turn_flags table + stall-struggling lane input
COMPONENTS.append(selfeval.COMPONENT)     # C26 turn_evals + background sampler tick (default off)
COMPONENTS.append(open_loops.COMPONENT)   # C23 open loops table + follow-up tick (default off)


class _ProactiveClock:
    """Adapts a ``hub.clock.Clock`` to the proactive layer's Clock (local-aware now / time / monotonic)."""

    def __init__(self, clk: hub_clock.Clock) -> None:
        self._clk = clk

    def now(self) -> datetime:
        return self._clk.local_now()

    def time(self) -> float:
        return self._clk.time()

    def monotonic(self) -> float:
        return self._clk.monotonic()


async def _maybe_await(res: Any) -> None:
    if inspect.isawaitable(res):
        await res


@dataclass
class HubRuntime:
    clock: hub_clock.Clock | None = None
    models_backend: Any = None
    proactive: Any = None
    lane: lane_mod.Lane = field(default_factory=lane_mod.Lane)
    components: list[dict] = field(default_factory=list)
    started: bool = False
    run_scheduler: bool = True
    _proactive_on: bool = False
    _prev: dict = field(default_factory=dict)

    def install(self) -> "HubRuntime":
        """Make this the process-wide runtime (REST/WS/brain use the module-level accessors)."""
        self._prev["proactive"] = engine.set_runtime(self.proactive)
        self._prev["lane"] = lane_mod.set_default(self.lane)
        return self

    def uninstall(self) -> None:
        if "proactive" in self._prev:
            engine.set_runtime(self._prev.pop("proactive"))
        if "lane" in self._prev:
            lane_mod.set_default(self._prev.pop("lane"))

    def init_tables(self) -> None:
        from hub import memory
        with memory._connect() as conn:
            for c in self.components:
                fn = c.get("init_tables")
                if fn:
                    fn(conn)

    async def start(self, *, proactive: bool = True) -> None:
        if self.started:
            return
        self.started = True
        if self.clock is not None:
            self._prev["clock"] = hub_clock.set_for_tests(self.clock)
        if self.models_backend is not None:
            self._prev["backend"] = models.set_backend(self.models_backend)
        self.init_tables()
        if self.run_scheduler:
            scheduler.start()
        for c in self.components:
            if c.get("start"):
                try:
                    await _maybe_await(c["start"](self))
                except Exception:  # noqa: BLE001 - one component must not block the hub
                    log.exception("autonomy component %s failed to start", c.get("name"))
        if proactive and self.proactive is not None:
            self._proactive_on = True
            await self.proactive.start()

    async def stop(self) -> None:
        if not self.started:
            return
        self.started = False
        if self._proactive_on and self.proactive is not None:
            self._proactive_on = False
            await self.proactive.stop()
        for c in reversed(self.components):
            if c.get("stop"):
                try:
                    await _maybe_await(c["stop"](self))
                except Exception:  # noqa: BLE001
                    log.exception("autonomy component %s failed to stop", c.get("name"))
        if self.run_scheduler:
            await scheduler.stop()
        if "backend" in self._prev:
            models.set_backend(self._prev.pop("backend"))
        if "clock" in self._prev:
            hub_clock.set_for_tests(self._prev.pop("clock"))


def build_runtime(clock: hub_clock.Clock | None = None, models_backend: Any = None, *,
                  proactive: Any = None, **proactive_kwargs: Any) -> HubRuntime:
    """A fresh runtime. ``proactive`` reuses an existing ProactiveRuntime (the server's); otherwise one is built
    from ``proactive_kwargs`` (decide_fn, run_task_fn, ...) on ``clock``."""
    if proactive is None:
        clk = clock or hub_clock.get()
        kwargs: dict[str, Any] = {"clock": _ProactiveClock(clk)}
        if clock is not None and "sleep" not in proactive_kwargs:
            kwargs["sleep"] = clock.sleep
        kwargs.update(proactive_kwargs)
        proactive = engine.make_runtime(**kwargs)
    return HubRuntime(clock=clock, models_backend=models_backend, proactive=proactive,
                      components=list(COMPONENTS))
