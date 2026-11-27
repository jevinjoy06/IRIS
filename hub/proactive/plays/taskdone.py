"""D1 "your task finished" and D2 "watch this for me".

D1: a task that ran 30 s or more ends (``task_finished`` / ``task_failed`` on the activity topic). The
card is a toast-capable interrupt unless the origin device's screen shows IRIS in front, in which case
it is a plain card. Body = outcome + how many steps failed. IRIS's own proactive tasks are skipped.

D2: ``watch_process`` (hub/tools/watch_tools.py) registers a watch; this play polls the device's
read-only ``process_list`` every 15 s (the same device RPC the tool uses), and on exit raises a toast
with the runtime. A program must be missing from two polls in a row to count as exited; a device that
stays gone for 5 minutes yields one "lost track" card, never a false "finished". The play itself
calls no tool except read-only ``process_list``.

Settings: none of its own (shadow days: a user-asked watch has ``shadow_days = 0``).
Tables: process_watches (watch_tools), play_fires.
"""
from __future__ import annotations

import asyncio
import logging
import threading
from datetime import datetime, timedelta
from typing import Any, Callable

from hub.persona import lines
from hub.proactive.plays import compose
from hub.proactive.plays.base import Candidate, Draft, Play
from hub.proactive.plays.common import human_duration, parse_ts
from hub.tools import watch_tools

log = logging.getLogger("iris.plays.taskdone")

MIN_DURATION_S = 30.0
POLL_S = 15.0
LOST_AFTER_S = 5 * 60.0
MISSING_POLLS = 2
IRIS_APPS = ("iris", "electron")

# poll(device_id, name) -> True running / False not running / None cannot tell (device gone, RPC error)
PollFn = Callable[[str, str], "bool | None"]


class TaskDone(Play):
    id = "taskdone"
    name = "Your task finished"
    area = "Developer"
    default = "on"
    cooldown_s = 30.0
    daily_cap = 0
    max_age_s = 30 * 60.0
    subscribes = ("activity",)

    def __init__(self, poll_fn: PollFn | None = None):
        self._poll = poll_fn or default_poll
        self._lock = threading.Lock()
        self._tasks: dict[str, dict] = {}      # task_id -> {start, title, failures, source, device}
        self._queue: list[tuple[datetime, Candidate]] = []
        self._last_poll: float | None = None   # clock.monotonic() of the previous watch poll

    # ---- D1 -------------------------------------------------------------
    def observe(self, topic: str, payload: dict, state: Any) -> bool:
        ev = payload.get("event") if isinstance(payload, dict) else None
        if not isinstance(ev, dict):
            return False
        kind, tid = ev.get("kind"), ev.get("task_id")
        if not tid:
            return False
        ts = parse_ts(ev.get("ts")) or state.clock.now()
        with self._lock:
            if kind == "task_started":
                self._tasks[tid] = {"start": ts, "title": str(ev.get("title") or "task"), "failures": 0,
                                    "source": (ev.get("data") or {}).get("source", "user"),
                                    "device": ev.get("device")}
                while len(self._tasks) > 100:
                    self._tasks.pop(next(iter(self._tasks)))
                return False
            if kind == "step_result":
                if ev.get("ok") is False and tid in self._tasks:
                    self._tasks[tid]["failures"] += 1
                return False
            if kind not in ("task_finished", "task_failed"):
                return False
            info = self._tasks.pop(tid, None)
        if info is None or info["source"] == "proactive":
            return False
        duration = (ts - info["start"]).total_seconds()
        if duration < MIN_DURATION_S:
            return False
        outcome = (ev.get("data") or {}).get("outcome") or ("done" if kind == "task_finished" else "failed")
        cand = Candidate(key=f"done:{tid}", data={
            "title": info["title"], "outcome": outcome, "duration_s": duration,
            "failures": info["failures"], "device": ev.get("device") or info["device"]})
        with self._lock:
            self._queue.append((state.clock.now(), cand))
        return True

    def when(self, state: Any, now: datetime) -> list[Candidate]:
        out: list[Candidate] = []
        with self._lock:
            queue, self._queue = self._queue, []
        for queued_at, cand in queue:
            if (now - queued_at).total_seconds() <= self.max_age_s:
                out.append(cand)
        return out

    def gather(self, cand: Candidate, state: Any) -> dict[str, Any]:
        ev = dict(cand.data)
        ev["in_front"] = self._iris_in_front(state, ev.get("device"))
        return ev

    # ---- D2 -------------------------------------------------------------
    def next_due(self, state: Any, now: datetime) -> datetime | None:
        return None

    def _watch_candidates(self, state: Any, now: datetime) -> list[Candidate]:
        mono = state.clock.monotonic()
        if self._last_poll is not None and mono - self._last_poll < POLL_S - 0.5:
            return []
        try:
            watches = watch_tools.active(now.timestamp())
        except Exception:  # noqa: BLE001
            log.warning("watch table unreadable", exc_info=True)
            return []
        if not watches:
            return []
        self._last_poll = mono
        out = []
        for w in watches:
            running = self._poll(w["device"], w["name"])
            ts = now.timestamp()
            if running is True:
                watch_tools.update(w["id"], missing=0, gone_since=None)
            elif running is False:
                missing = w["missing"] + 1
                if missing >= MISSING_POLLS:
                    watch_tools.update(w["id"], state="done")
                    out.append(Candidate(key=f"watch:{w['id']}", data={
                        "watch": True, "name": w["name"], "say": w["say"],
                        "runtime_s": ts - w["created"]}))
                else:
                    watch_tools.update(w["id"], missing=missing)
            else:  # cannot tell: the device may be asleep or off the network
                gone = w["gone_since"] or ts
                if w["gone_since"] is None:
                    watch_tools.update(w["id"], gone_since=gone)
                if ts - gone >= LOST_AFTER_S:
                    watch_tools.update(w["id"], state="lost")
                    out.append(Candidate(key=f"watch:{w['id']}", data={
                        "watch": True, "lost": True, "name": w["name"], "say": w["say"]}))
        return out

    # ---- compose --------------------------------------------------------
    def compose(self, cand: Candidate, ev: dict[str, Any]) -> Draft | None:
        if ev.get("watch"):
            label = compose.clean(ev.get("say") or ev["name"], 60)
            if ev.get("lost"):
                return Draft(title=f"Lost track of {label}", level="info", tier="card",
                             body="The device dropped off before I saw it finish, so I cannot say how it went.",
                             why="You asked IRIS to watch this and the device has been unreachable for 5 minutes.",
                             actions=[{"id": "dismiss", "label": "Got it"}])
            took = human_duration(ev.get("runtime_s") or 0)
            return Draft(title=f"{label} finished", body=f"It ran for {took}.", level="info", tier="interrupt",
                         why="You asked IRIS to tell you when this program exits.",
                         speech=f"{label} finished after {took}.",
                         actions=[{"id": "dismiss", "label": "Got it"}])
        failed = ev["outcome"] in ("failed", "timed_out", "cancelled")
        title = compose.clean(ev["title"], 70)
        bits = [f"Took {human_duration(ev['duration_s'])}."]
        if ev["failures"]:
            bits.append(f"{compose.plural(ev['failures'], 'step')} failed along the way.")
        in_front = bool(ev.get("in_front"))
        return Draft(
            title=f"{'Stopped' if failed else 'Finished'}: {title}", body=" ".join(bits),
            level="warn" if failed else "info", tier="card" if in_front else "interrupt",
            why="A task you started ran for 30 seconds or more and just ended while you were away from IRIS.",
            speech=lines.pick("taskdone.stopped" if failed else "taskdone.done"),
            actions=[{"id": "dismiss", "label": "Got it"}])

    @staticmethod
    def _iris_in_front(st: Any, device: str | None) -> bool:
        if st is None or not device:
            return False
        ctx = st.contexts().get(device)
        if not isinstance(ctx, dict) or ctx.get("stale"):
            return False
        proc = str(ctx.get("process") or "").lower()
        return any(a in proc for a in IRIS_APPS) and isinstance(ctx.get("idle_s"), (int, float)) and ctx["idle_s"] < 10


class WatchPlay(TaskDone):
    """Registry alias: D2 shares the poller with D1 but is a separate play id so it can be turned off
    alone and skips the shadow period (the user explicitly asked for it)."""

    id = "watch"
    name = "Watch this for me"
    shadow_days = 0
    subscribes = ()

    def when(self, state: Any, now: datetime) -> list[Candidate]:
        return self._watch_candidates(state, now)

    def next_due(self, state: Any, now: datetime) -> datetime | None:
        try:
            if not watch_tools.active(now.timestamp()):
                return None
        except Exception:  # noqa: BLE001
            return None
        return now + timedelta(seconds=POLL_S)


def make_hub_poll(loop_getter: Callable[[], asyncio.AbstractEventLoop | None]) -> PollFn:
    """A ``PollFn`` that runs ``devtools.process_list`` on the hub loop from a worker thread."""
    def poll(device: str, name: str) -> bool | None:
        loop = loop_getter()
        if loop is None:
            return None
        from hub import devices
        from hub.tools import devtools

        if not devices.is_connected(device):
            return None
        want = name.casefold()
        found = False
        for top_by in ("cpu", "memory"):
            fut = asyncio.run_coroutine_threadsafe(
                devtools.run("process_list", {"top_by": top_by, "limit": 25, "target_device": device}), loop)
            try:
                res = fut.result(timeout=40)
            except Exception:  # noqa: BLE001 - treated as "cannot tell"
                return None
            if not isinstance(res, dict) or not res.get("ok"):
                return None
            for p in res.get("processes") or []:
                pname = str((p or {}).get("name") or "").casefold()
                pname = pname[:-4] if pname.endswith(".exe") else pname
                if pname == want:
                    found = True
        return found
    return poll


def default_poll(device: str, name: str) -> bool | None:  # replaced by the engine wiring
    return None
