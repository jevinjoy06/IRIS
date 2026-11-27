"""R14: Ollama supervisor (autonomy refresh section 5.11, invariant I15, threat T14).

A policy layer over ``hub.ollama_health`` (which still detects: canary, stalled swap targets, degraded). The
supervisor decides what to *do*: restart the owner's own local Ollama (bounded), fall back to a small background
capability, and tell the owner in one line.

    HEALTHY -incident-> SUSPECT -canary ok-> HEALTHY          (swap target stays marked stalled; no restart)
    SUSPECT -canary fail-> DEGRADED -restart allowed-> RESTARTING -version+canary ok <= verify_s-> VERIFYING -> FALLBACK
    DEGRADED -restart not allowed-> FALLBACK          RESTARTING -fail-> DEGRADED (attempt+1; max_attempts -> GIVEN_UP)
    FALLBACK -canary ok twice, probe_s apart-> HEALTHY      GIVEN_UP -owner_recovered()-> SUSPECT

Restart is allowed only when ALL hold: ``ollama_auto_restart`` is on, Ollama is the owner's own local one
(loopback host), no foreground turn is in flight (it is *deferred*, never skipped, until the turn ends), at least
``cooldown_s`` since the previous episode's restart and fewer than ``supervisor_restarts_per_day`` restarts in the
last 24 h. Retries inside one episode back off exponentially and still count against the daily cap.

Process control goes only through an injectable ``ProcessRunner``; tests use a fake. ``RealProcessRunner`` wraps
``ollama_health.restart_ollama`` (taskkill 'ollama app.exe'/'ollama.exe', relaunch ``ollama serve`` hidden) and is
used only by the live component.

Fallback (I15): while ``fallback_active()``, background work is limited to the ``observe`` and ``notify`` domains
(``allows_background``) and background agent/code model calls are pinned to the fast chain
(``models.set_background_fallback``). Foreground keeps its normal chain and the shipped degrade-to-resident path.
"""
from __future__ import annotations

import asyncio
import logging
import sqlite3
from dataclasses import dataclass
from enum import Enum
from typing import Any, Awaitable, Callable, Protocol
from urllib.parse import urlparse

from hub import clock as hub_clock
from hub import memory

log = logging.getLogger("iris.autonomy.supervisor")

DAY_S = 86400.0
LOCAL_HOSTS = frozenset({"localhost", "127.0.0.1", "::1", "[::1]"})
FALLBACK_DOMAINS = frozenset({"observe", "notify"})  # I15


class State(str, Enum):
    HEALTHY = "healthy"
    SUSPECT = "suspect"
    DEGRADED = "degraded"
    RESTARTING = "restarting"
    VERIFYING = "verifying"
    FALLBACK = "fallback"
    GIVEN_UP = "given_up"


_FALLBACK_STATES = frozenset({State.DEGRADED, State.RESTARTING, State.VERIFYING, State.FALLBACK, State.GIVEN_UP})


@dataclass
class Policy:
    cooldown_s: float = 600.0     # between restart *episodes*
    verify_s: float = 30.0        # version + canary must answer within this after a restart
    verify_poll_s: float = 1.0
    probe_s: float = 300.0        # FALLBACK -> HEALTHY needs two ok canaries this far apart
    poll_s: float = 5.0           # run-loop / foreground-deferral tick
    backoff_s: float = 30.0       # first retry delay inside an episode (doubles)
    max_attempts: int = 2         # failed restarts before GIVEN_UP
    stale_s: float = 120.0        # lane heartbeat older than this is an incident


class ProcessRunner(Protocol):
    async def restart(self) -> str:
        """Stop and relaunch Ollama. Returns a short result; raises on failure."""


class RealProcessRunner:
    """Live runner: ``ollama_health.restart_ollama`` in a thread. Untested live by design (tests use fakes)."""

    async def restart(self) -> str:
        from hub import ollama_health
        return await asyncio.to_thread(ollama_health.restart_ollama)


class MemoryStore:
    """Event log kept in memory (tests)."""

    def __init__(self) -> None:
        self.rows: list[dict] = []

    def add(self, ts: float, kind: str, state: str, detail: str) -> None:
        self.rows.append({"ts": ts, "kind": kind, "state": state, "detail": detail})

    def restarts_since(self, ts: float) -> int:
        return sum(1 for r in self.rows if r["kind"] == "restart" and r["ts"] >= ts)

    def last_restart(self) -> float | None:
        ts = [r["ts"] for r in self.rows if r["kind"] == "restart"]
        return max(ts) if ts else None

    def recent(self, limit: int = 50) -> list[dict]:
        return list(reversed(self.rows[-limit:]))


class SqliteStore:
    """``supervisor_events`` table (digest and doctor read it); survives hub restarts so the daily cap holds."""

    def add(self, ts: float, kind: str, state: str, detail: str) -> None:
        conn = _conn()
        try:
            conn.execute("INSERT INTO supervisor_events (ts, kind, state, detail) VALUES (?,?,?,?)",
                         (ts, kind, state, detail[:500]))
            conn.commit()
        finally:
            conn.close()

    def restarts_since(self, ts: float) -> int:
        conn = _conn()
        try:
            return int(conn.execute("SELECT COUNT(*) FROM supervisor_events WHERE kind='restart' AND ts >= ?",
                                    (ts,)).fetchone()[0])
        finally:
            conn.close()

    def last_restart(self) -> float | None:
        conn = _conn()
        try:
            r = conn.execute("SELECT MAX(ts) FROM supervisor_events WHERE kind='restart'").fetchone()
        finally:
            conn.close()
        return r[0] if r and r[0] is not None else None

    def recent(self, limit: int = 50) -> list[dict]:
        conn = _conn()
        try:
            rows = conn.execute("SELECT ts, kind, state, detail FROM supervisor_events ORDER BY id DESC LIMIT ?",
                                (int(limit),)).fetchall()
        finally:
            conn.close()
        return [dict(zip(("ts", "kind", "state", "detail"), r)) for r in rows]


_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS supervisor_events (
        id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL NOT NULL, kind TEXT NOT NULL,
        state TEXT NOT NULL DEFAULT '', detail TEXT NOT NULL DEFAULT '')""",
)


def init_tables(conn: sqlite3.Connection) -> None:
    for stmt in _SCHEMA:
        conn.execute(stmt)


def _conn() -> sqlite3.Connection:
    conn = memory._connect()
    init_tables(conn)
    return conn


# ----------------------------------------------------------------------------------------- live defaults

def _default_is_local() -> bool:
    try:
        from hub import models
        host = (urlparse(models._ollama_root()).hostname or "").lower()
    except Exception:  # noqa: BLE001 - unreadable config => not provably local => never restart
        return False
    return host in LOCAL_HOSTS


def _default_auto_restart() -> bool:
    try:
        from hub import settings
        return bool(settings.get("ollama_auto_restart"))
    except Exception:  # noqa: BLE001
        return False


def _default_per_day() -> int:
    try:
        from hub import settings
        return int(settings.get("supervisor_restarts_per_day"))
    except Exception:  # noqa: BLE001
        return 0  # unreadable => no restarts


def _default_foreground_busy() -> bool:
    from hub.autonomy import lane
    return lane.default().active_turns > 0


async def _default_canary() -> bool:
    from hub import ollama_health
    ok, _detail = await ollama_health.canary()
    return ok


async def _default_version_probe() -> bool:
    import httpx
    from hub import models
    try:
        async with models._client(2.0) as c:
            (await c.get("/api/version")).raise_for_status()
        return True
    except (httpx.HTTPError, ValueError):
        return False


async def _default_after_restart() -> None:
    """Mirror what ollama_health's own auto-restart did after a successful relaunch."""
    from hub import models, ollama_health
    ollama_health._s.stalled.clear()
    ollama_health.mark_ok("restarted by the supervisor")
    try:
        await models.warm()
    except Exception as e:  # noqa: BLE001
        log.warning("re-warm after restart failed: %s", e)


def _default_notify(kind: str, title: str, detail: str, severity: str) -> None:
    try:
        from hub import events
        events.emit_activity("proactive", title, detail=detail or None, ok=severity not in ("high", "med"),
                             data={"source": "supervisor", "kind": kind, "severity": severity})
    except Exception as e:  # noqa: BLE001 - telling the owner must not break supervision
        log.warning("supervisor notice not emitted: %s", e)


def _default_audit(action: str, detail: dict) -> None:
    try:
        from hub.autonomy import audit
        audit.record("system", action, "ollama", "local", detail=detail)
    except Exception as e:  # noqa: BLE001
        log.warning("supervisor audit failed: %s", e)


# ----------------------------------------------------------------------------------------- supervisor

class Supervisor:
    def __init__(self, *, clock: Any = None, runner: ProcessRunner | None = None, store: Any = None,
                 policy: Policy | None = None,
                 canary: Callable[[], Awaitable[bool]] | None = None,
                 version_probe: Callable[[], Awaitable[bool]] | None = None,
                 foreground_busy: Callable[[], bool] | None = None,
                 auto_restart: Callable[[], bool] | None = None,
                 restarts_per_day: Callable[[], int] | None = None,
                 is_local: Callable[[], bool] | None = None,
                 notify: Callable[[str, str, str, str], Any] | None = None,
                 audit_fn: Callable[[str, dict], Any] | None = None,
                 after_restart: Callable[[], Awaitable[Any]] | None = None,
                 lane: Any = None, background_fallback: Callable[[bool], Any] | None = None) -> None:
        self._clk = clock
        self.runner: ProcessRunner = runner or RealProcessRunner()
        self.store = store if store is not None else SqliteStore()
        self.policy = policy or Policy()
        self.canary = canary or _default_canary
        self.version_probe = version_probe or _default_version_probe
        self.foreground_busy = foreground_busy or _default_foreground_busy
        self.auto_restart = auto_restart or _default_auto_restart
        self.restarts_per_day = restarts_per_day or _default_per_day
        self.is_local = is_local or _default_is_local
        self.notify = notify or _default_notify
        self.audit_fn = audit_fn or _default_audit
        self.after_restart = after_restart or _default_after_restart
        self._lane = lane
        self._set_bg_fallback = background_fallback
        self.state = State.HEALTHY
        self.reason = ""
        self._busy = asyncio.Lock()
        self._fallback_told = False
        self._restart_told = False
        self._ok_count = 0
        self._next_probe = 0.0
        self._last_stale_at: float | None = None
        self._tasks: set[asyncio.Task] = set()
        self._runner_task: asyncio.Task | None = None

    # ----- time / plumbing
    def _c(self) -> Any:
        return self._clk or hub_clock.get()

    def _now(self) -> float:
        return self._c().monotonic()

    def _epoch(self) -> float:
        return self._c().time()

    def _get_lane(self) -> Any:
        if self._lane is not None:
            return self._lane
        from hub.autonomy import lane
        return lane.default()

    def _event(self, kind: str, detail: str = "") -> None:
        try:
            self.store.add(self._epoch(), kind, self.state.value, detail)
        except Exception as e:  # noqa: BLE001 - the log must never stop supervision
            log.warning("supervisor event not stored: %s", e)

    def _tell(self, kind: str, title: str, detail: str, severity: str) -> None:
        try:
            self.notify(kind, title, detail, severity)
        except Exception as e:  # noqa: BLE001
            log.warning("supervisor notify failed: %s", e)

    def _set(self, state: State, why: str = "") -> None:
        if state is self.state:
            return
        prev, self.state = self.state, state
        self._event("state", f"{prev.value} -> {state.value}" + (f": {why}" if why else ""))
        self._apply_fallback()

    def _apply_fallback(self) -> None:
        on = self.fallback_active()
        if self._set_bg_fallback is not None:
            fn = self._set_bg_fallback
        else:
            from hub import models
            fn = models.set_background_fallback
        try:
            fn(on)
        except Exception:  # noqa: BLE001
            log.exception("background fallback toggle failed")
        if on:
            try:
                self._get_lane().preempt("supervisor")  # background model calls yield now
            except Exception:  # noqa: BLE001
                log.exception("lane preempt failed")
        else:
            self._fallback_told = False
            self._restart_told = False

    # ----- read side (gate provider, lane input, status)
    def fallback_active(self) -> bool:
        return self.state in _FALLBACK_STATES

    def light_ok(self) -> bool:
        """Lane input: light (non-heavy) background work may run on the resident model while in FALLBACK."""
        return self.state is State.FALLBACK

    def allows_background(self, domain: str) -> bool:
        """I15: in fallback only ``observe``/``notify`` background calls are allowed (everything else is DENY)."""
        return not self.fallback_active() or domain in FALLBACK_DOMAINS

    def snapshot(self) -> dict:
        now = self._epoch()
        return {"state": self.state.value, "reason": self.reason, "fallback": self.fallback_active(),
                "restarts_24h": self.store.restarts_since(now - DAY_S), "last_restart": self.store.last_restart()}

    # ----- policy
    def restart_blocker(self, *, new_episode: bool) -> str | None:
        """Why a restart is not allowed right now (None = allowed). Foreground busy is *not* a blocker: it defers."""
        if not self.auto_restart():
            return "ollama_auto_restart is off"
        if not self.is_local():
            return "Ollama is not the owner's own local instance"
        now = self._epoch()
        if self.store.restarts_since(now - DAY_S) >= max(0, int(self.restarts_per_day())):
            return "daily restart cap reached"
        last = self.store.last_restart()
        if new_episode and last is not None and now - last < self.policy.cooldown_s:
            return "restart cooldown"
        return None

    # ----- inputs
    async def report_incident(self, reason: str, *, already_failed: bool = False) -> None:
        """A stall/cancel/heartbeat incident (or, with ``already_failed``, a canary that already failed)."""
        if self._busy.locked() or self.state in (State.GIVEN_UP, State.RESTARTING, State.VERIFYING):
            return  # single flight; GIVEN_UP waits for the owner
        async with self._busy:
            self.reason = reason
            await self._investigate(reason, already_failed=already_failed)

    async def owner_recovered(self) -> None:
        """The owner fixed Ollama by hand (or asks for a re-check): leave GIVEN_UP through SUSPECT."""
        async with self._busy:
            if self.state is State.GIVEN_UP:
                self._set(State.SUSPECT, "owner action")
            await self._investigate("owner re-check", already_failed=False)

    async def _investigate(self, reason: str, *, already_failed: bool) -> None:
        if self.state is State.HEALTHY:
            self._set(State.SUSPECT, reason)
        if not already_failed:
            ok = await self._safe_canary()
            if ok:
                if self.state is State.SUSPECT:
                    self._event("stall_ok", reason)  # a swap target stalled but Ollama answers: no restart
                    self._set(State.HEALTHY, "canary ok")
                return
        self._set(State.DEGRADED, reason)
        await self._recover()

    async def _safe_canary(self) -> bool:
        try:
            return bool(await self.canary())
        except Exception as e:  # noqa: BLE001 - an erroring canary counts as a failed one
            log.warning("canary raised: %s", e)
            return False

    async def _recover(self) -> None:
        p = self.policy
        attempt, restarts_this_episode = 0, 0
        while True:
            deferred = False
            while self.foreground_busy():  # never restart while a foreground turn is mid-stream
                if not deferred:
                    deferred = True
                    self._event("restart_deferred", "foreground turn in flight")
                    self._tell_fallback()
                await self._c().sleep(p.poll_s)
            if deferred and await self._safe_canary():  # it healed while we waited
                self._enter_probation("recovered while a turn ran")
                return
            blocker = self.restart_blocker(new_episode=restarts_this_episode == 0)
            if blocker:
                self._event("restart_skipped", blocker)
                self._tell_fallback(blocker)
                self._set(State.FALLBACK, blocker)
                self._schedule_probe()
                return
            self._set(State.RESTARTING)
            restarts_this_episode += 1
            self._event("restart", f"attempt {attempt + 1}")
            self.audit_fn("ollama_restart", {"attempt": attempt + 1, "reason": self.reason})
            if not self._restart_told:
                self._restart_told = True
                self._tell("supervisor_restart", "Restarting Ollama",
                           "Ollama stopped answering, so I am restarting it. Background work is limited to "
                           "watching and notifying until it is steady.", "med")
            try:
                res = await self.runner.restart()
                self._event("restart_result", str(res))
            except Exception as e:  # noqa: BLE001 - a failed restart is data, not a crash
                self._event("restart_result", f"failed: {e}")
            if await self._verify():
                self._set(State.VERIFYING)
                try:
                    await self.after_restart()
                except Exception:  # noqa: BLE001
                    log.exception("after_restart hook failed")
                self._enter_probation("restart verified")
                return
            attempt += 1
            if attempt >= p.max_attempts:
                self._set(State.GIVEN_UP, "restart did not recover Ollama")
                self._tell("supervisor_given_up", "Ollama will not recover",
                           "I restarted Ollama and it still does not answer. I stopped trying; please restart it "
                           "by hand. I will keep answering you honestly meanwhile.", "high")
                return
            self._set(State.DEGRADED, f"restart attempt {attempt} failed")
            await self._c().sleep(p.backoff_s * (2 ** (attempt - 1)))

    async def _verify(self) -> bool:
        deadline = self._now() + self.policy.verify_s
        while True:
            try:
                if await self.version_probe() and await self._safe_canary():
                    return True
            except Exception as e:  # noqa: BLE001
                log.debug("verify probe error: %s", e)
            if self._now() >= deadline:
                return False
            await self._c().sleep(self.policy.verify_poll_s)

    def _enter_probation(self, why: str) -> None:
        self._set(State.FALLBACK, why)
        self._schedule_probe()

    def _schedule_probe(self) -> None:
        self._ok_count = 0
        self._next_probe = self._now() + self.policy.probe_s

    def _tell_fallback(self, why: str = "") -> None:
        if self._fallback_told:
            return
        self._fallback_told = True
        self._tell("fallback_on", "Using the small model for now",
                   "Ollama is struggling, so background work is limited to watching and notifying until it "
                   "recovers." + (f" ({why})" if why else ""), "low")

    # ----- periodic
    async def tick(self) -> None:
        """Heartbeat check (HEALTHY) and the 5-minute recovery probe (FALLBACK). Cheap when nothing is wrong."""
        now = self._now()
        if self.state is State.HEALTHY:
            try:
                hb = self._get_lane().heartbeat()
            except Exception:  # noqa: BLE001
                hb = {}
            if hb.get("stale") and (self._last_stale_at is None or now - self._last_stale_at >= self.policy.stale_s):
                self._last_stale_at = now
                await self.report_incident("lane heartbeat stale")
            return
        if self.state is State.FALLBACK and now >= self._next_probe and not self._busy.locked():
            async with self._busy:
                if self.state is not State.FALLBACK:
                    return
                if await self._safe_canary():
                    self._ok_count += 1
                    self._next_probe = self._now() + self.policy.probe_s
                    if self._ok_count >= 2:
                        self._event("recovered", "two canaries ok")
                        self._set(State.HEALTHY, "recovered")
                else:
                    self._ok_count = 0
                    self._event("probe_failed")
                    self._set(State.DEGRADED, "fallback probe failed")
                    await self._recover()

    async def run(self) -> None:
        while True:
            await self._c().sleep(self.policy.poll_s)
            try:
                await self.tick()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                log.exception("supervisor tick failed")

    # ----- wiring into ollama_health
    def _spawn(self, coro: Awaitable[Any]) -> None:
        try:
            t = asyncio.get_running_loop().create_task(coro)  # type: ignore[arg-type]
        except RuntimeError:
            if asyncio.iscoroutine(coro):
                coro.close()
            return
        self._tasks.add(t)
        t.add_done_callback(self._tasks.discard)
        t.add_done_callback(lambda f: f.cancelled() or f.exception())

    def _on_health_event(self, event: str, **info: Any) -> None:
        if event == "incident":
            self._spawn(self.report_incident(f"incident on {info.get('model')}"))

    def _on_degraded(self, why: str) -> None:
        self._spawn(self.report_incident(why, already_failed=True))

    def install(self) -> None:
        from hub import ollama_health
        ollama_health.add_state_listener(self._on_health_event)
        ollama_health.set_restart_policy(self._on_degraded)
        try:
            self._get_lane().inputs.light_ok = self.light_ok
        except Exception:  # noqa: BLE001
            log.exception("could not wire lane light_ok")
        try:
            self._runner_task = asyncio.get_running_loop().create_task(self.run())
        except RuntimeError:
            log.warning("supervisor installed outside an event loop; periodic probe not started")

    def uninstall(self) -> None:
        from hub import models, ollama_health
        ollama_health.remove_state_listener(self._on_health_event)
        ollama_health.set_restart_policy(None)
        if self._runner_task is not None:
            self._runner_task.cancel()
            self._runner_task = None
        for t in list(self._tasks):
            t.cancel()
        models.set_background_fallback(False)


# ------------------------------------------------------------------------------------------ component

_live: Supervisor | None = None


def current() -> Supervisor | None:
    return _live


def _start(rt: Any) -> None:
    global _live
    _live = Supervisor(lane=getattr(rt, "lane", None))
    _live.install()


def _stop(rt: Any) -> None:
    global _live
    if _live is not None:
        _live.uninstall()
        _live = None


COMPONENT = {"name": "supervisor", "init_tables": init_tables, "start": _start, "stop": _stop}
