"""Harness: a fresh hub core on a temp DB with SimClock, stub models and a fake fleet.

    async with Harness(scenario) as h:
        await h.run_until("15:40")          # or h.play() to run the scenario's timeline
        h.trace.of("card")

``scenario`` is a plain dict (the YAML of design section 10.3, parsed): ``clock {start, tz}``, ``fleet``,
``calendar``, ``model``, ``settings``, ``timeline``, ``web``, ``files``. Missing keys use defaults.

Safety: refuses to run against the real database, blocks real network (``NetGuard``), and restores every global it
touches (DB path, env, clock, models backend, registry overrides, devices, event subscriptions) on exit.
"""
from __future__ import annotations

import os
import shutil
import tempfile
from pathlib import Path
from typing import Any, Callable

from hub import devices, events, memory, models, paths, settings
from hub.agent import taint
from hub.autonomy import runtime as autonomy_runtime
from hub.proactive import context_store as ctx_mod
from hub.proactive import engine

from tests.sim.clock import SimClock
from tests.sim.fleet import FakeFleet
from tests.sim.models import ScriptedModel
from tests.sim.netguard import NetGuard
from tests.sim.tools import FakeTools
from tests.sim.trace import Trace

BASE_SETTINGS = {
    "proactive_enabled": True, "plays_enabled": False, "system_sensor_enabled": False, "google_enabled": False,
    "routines_enabled": False, "proactive_speak": False, "proactive_toast": False, "quiet_hours": "",
    "context_enabled": True,
}


class FakeWS:
    """Stands in for a chat websocket: records what the hub streams to it."""

    def __init__(self) -> None:
        self.sent: list[dict] = []

    async def send_json(self, msg: dict) -> None:
        self.sent.append(msg)

    def text(self) -> str:
        return "".join(m.get("text", "") for m in self.sent if m.get("type") == "token")


class Harness:
    def __init__(self, scenario: "dict | None" = None, *, models_backend: Any = None,
                 run_scheduler: bool | None = None, tmp_dir: "str | Path | None" = None,
                 components: "list[dict] | None" = None) -> None:
        self.scenario = dict(scenario or {})
        self._backend_override = models_backend
        self.run_scheduler = run_scheduler  # None: follow scenario "scheduler: true" (off by default; 24h of 15 s polls is slow)
        self._tmp_given = Path(tmp_dir) if tmp_dir else None
        self._extra_components = components
        self.goals: dict[str, str] = {}           # scenario goal title -> id
        self.handlers: dict[str, Callable] = {}   # timeline entry kinds added by later chunks
        self.guard = NetGuard()
        self.started = False
        self.chaos_world: Any = None              # R21: lazily built by the "chaos" timeline handler
        from tests.sim import chaos as _chaos
        self.handlers["chaos"] = _chaos.handler

    # -- lifecycle --------------------------------------------------------------------------------------
    async def __aenter__(self) -> "Harness":
        sc = self.scenario
        self.guard.__enter__()
        self.tmp = self._tmp_given or Path(tempfile.mkdtemp(prefix="iris-sim-"))
        self._own_tmp = self._tmp_given is None
        self._saved: dict[str, Any] = {"db": memory._DB_PATH, "ctx_store": engine.context_store,
                                       "env": {k: os.environ.get(k) for k in ("IRIS_CONNECTORS", "IRIS_PROACTIVE")}}
        memory._DB_PATH = self.tmp / "sim.db"
        if memory._db_path().resolve() == paths.db_path().resolve():  # pragma: no cover - belt and braces
            raise RuntimeError("testbed refuses to use the real database")
        memory.init_db()
        os.environ["IRIS_CONNECTORS"] = "0"
        settings.update({**BASE_SETTINGS, **(sc.get("settings") or {})})
        devices.reset_for_tests()
        taint.reset_for_tests()

        clk = sc.get("clock") or {}
        self.clock = SimClock(clk.get("start", "2026-11-20T09:00"), clk.get("tz", "UTC"))
        self.store = ctx_mod.ContextStore(clock=self.clock.time)
        engine.context_store = self.store
        self.model = self._backend_override or ScriptedModel(sc.get("model") or {})
        self.runtime = autonomy_runtime.build_runtime(clock=self.clock, models_backend=self.model, store=self.store)
        self.runtime.run_scheduler = bool(sc.get("scheduler")) if self.run_scheduler is None else self.run_scheduler
        if self._extra_components is not None:
            self.runtime.components = list(self._extra_components)
        self.trace = Trace(self.clock.now)
        self._wrap_decision_log()
        self.fleet = FakeFleet.from_spec(sc.get("fleet") or [], self.store)
        self.tools = FakeTools(self.tmp / "fs")
        for url, text in (sc.get("web") or {}).items():
            self.tools.add_page(url, text)
        for path, text in (sc.get("files") or {}).items():
            p = self.tools.root / path
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(text, encoding="utf-8")
        for ev in sc.get("calendar") or []:
            self.tools.calendar.add(ev["title"], ev["start"], ev["end"])
        self.tools.install()
        self.fleet.connect_all()
        self.trace.start()
        await self.runtime.start(proactive=True)
        presence = getattr(self.runtime, "presence", None)
        if presence is not None:  # the scenario's fake calendar feeds presence (HH:MM -> aware ISO on the sim date)
            presence.calendar_fn = self._calendar_rows
        self.started = True
        await self.run_until(self.clock.now())  # let start-up tasks settle at t0
        return self

    async def __aexit__(self, *exc: Any) -> None:
        try:
            if self.chaos_world is not None:
                self.chaos_world.close()
            await self.runtime.stop()
            await self.trace.stop()
            self.tools.uninstall()
            self.fleet.drop_all()
        finally:
            devices.reset_for_tests()
            taint.reset_for_tests()
            engine.context_store = self._saved["ctx_store"]
            for k, v in self._saved["env"].items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v
            memory._DB_PATH = self._saved["db"]
            if self._own_tmp:
                shutil.rmtree(self.tmp, ignore_errors=True)
            self.guard.__exit__(*exc)
        if self.guard.attempts and exc[0] is None:
            raise AssertionError(f"testbed made real network attempts: {self.guard.attempts}")

    async def restart(self) -> None:
        """R21: the hub process died and came back. Same temp DB, same SimClock, same scripted model; a brand-new
        runtime (fresh components, lane, executor, in-memory state) whose start-up runs the crash-recovery sweeps
        (``Executor.resume``). The caller must have stopped the dying process's writes first (``Chaos`` freezes the
        DB the instant it 'kills'); this only tears down in-process hooks, it never cleans up on the dead
        process's behalf. The trace, fleet and tool fakes are the outside world and survive."""
        old = self.runtime
        run_scheduler = old.run_scheduler
        components = list(old.components) if self._extra_components is not None else None
        await old.stop()
        self.runtime = autonomy_runtime.build_runtime(clock=self.clock, models_backend=self.model, store=self.store)
        self.runtime.run_scheduler = run_scheduler
        if components is not None:
            self.runtime.components = components
        self._wrap_decision_log()
        await self.runtime.start(proactive=True)
        presence = getattr(self.runtime, "presence", None)
        if presence is not None:
            presence.calendar_fn = self._calendar_rows
        await self.run_until(self.clock.now())

    def _wrap_decision_log(self) -> None:
        pe = self.runtime.proactive.engine
        orig = pe._decision_log

        async def log_decision(entry: dict) -> None:
            self.trace.record("decision", **entry)
            if orig is not None:
                res = orig(entry)
                if hasattr(res, "__await__"):
                    await res

        pe._decision_log = log_decision

    def _calendar_rows(self) -> list[dict]:
        rows = []
        for e in self.tools.calendar.events:
            rows.append({**e, "start": self.clock.at(str(e["start"])).isoformat(), "end": self.clock.at(str(e["end"])).isoformat()})
        return rows

    # -- driving ----------------------------------------------------------------------------------------
    async def run_until(self, t: Any) -> None:
        await self.clock.run_until(t)

    async def advance(self, seconds: float) -> None:
        await self.clock.advance(seconds)

    @property
    def decisions(self) -> list[dict]:
        return list(self.runtime.proactive.engine.decisions)

    def signal(self, **sig: Any) -> None:
        sig.setdefault("kind", "system")
        sig.setdefault("severity", "info")
        sig.setdefault("title", str(sig.get("key", "signal")))
        events.publish("signals", sig)

    async def say(self, text: str, *, device: str | None = None, voice: bool = False) -> FakeWS:
        from hub import brain
        ws = FakeWS()
        await brain.process_turn(text, ws, None, 1, origin_device_id=device, voice=voice)
        return ws

    async def routines_tick(self, pattern: str, hour: float = 9.0, days: int = 14) -> list[dict]:
        """Seed ``days`` of history of the user doing ``pattern`` at ``hour`` and run one routines tick."""
        from datetime import timedelta
        local = self.clock.local_now().replace(tzinfo=None)
        rows = []
        for d in range(1, days + 1):
            ts = (local - timedelta(days=d)).replace(hour=int(hour), minute=int((hour % 1) * 60), second=0,
                                                      microsecond=0)
            rows.append({"kind": "task_started", "title": pattern, "ts": ts.isoformat(),
                         "data": {"source": "user"}})
        return await self.runtime.proactive.routines_tick(rows=rows)

    # -- timeline ---------------------------------------------------------------------------------------
    async def apply(self, entry: dict) -> None:
        for kind, fn in self.handlers.items():
            if kind in entry:
                res = fn(self, entry)
                if hasattr(res, "__await__"):
                    await res
                return
        if "signal" in entry:
            self.signal(**entry["signal"])
        elif "context" in entry:
            ctx = dict(entry["context"])
            self.fleet[ctx.pop("device")].send_context(**ctx)
        elif "device" in entry:
            d = entry["device"]
            dev = self.fleet[d["id"]]
            dev.drop() if d.get("action") == "drop" else dev.reconnect()
        elif "autonomy" in entry:
            from hub.autonomy import killswitch
            spec = entry["autonomy"]
            if spec.get("paused"):
                killswitch.pause("user", spec.get("reason", "scenario"), source="sim")
            else:
                killswitch.resume("user", spec.get("reason", "scenario"), source="sim")
        elif "goal" in entry:
            from hub.autonomy import goals
            spec = dict(entry["goal"])
            if "transition" in spec:   # {ref: <title of a goal created earlier>, transition: paused|active|...}
                goals.transition(self.goals[spec["ref"]], spec["transition"], actor="user",
                                 wait_kind=spec.get("wait_kind", ""))
            else:                      # {title, spec?, origin?, initiator?, taint?, budget?}
                g = goals.create(spec.pop("title"), spec.pop("spec", ""), **spec)
                self.goals[g["title"]] = g["id"]
        elif "routines_tick" in entry:
            await self.routines_tick(**entry["routines_tick"])
        elif "say" in entry:
            await self.say(entry["say"], device=entry.get("device"), voice=bool(entry.get("voice")))
        else:
            raise ValueError(f"unknown timeline entry: {sorted(entry)}")

    async def play(self, until: Any = None) -> None:
        for entry in sorted(self.scenario.get("timeline") or [], key=lambda e: self.clock.at(str(e["at"]))):
            await self.run_until(entry["at"])
            await self.apply({k: v for k, v in entry.items() if k != "at"})
        if until is not None:
            await self.run_until(until)
        else:
            await self.run_until(self.clock.now())
