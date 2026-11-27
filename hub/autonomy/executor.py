"""Goal executor core (autonomy refresh R07, design 5.6; invariants I5, I6, I7, I12).

A tick loop on ``hub.clock`` finds due goals and, one episode at a time::

    due goal -> budget check -> lease -> lane.background -> run_task (single 'work' phase) -> checkpoint -> release

Every unattended episode goes through ``runner.run_task`` with ``initiator='goal'``, ``attended=False``,
``goal_id`` and ``should_stop`` set, so the R02 gate (``gate.decide``) decides each tool call; ``approval_mode='park'``
means an always-confirm call is filed as a parked approval instead of asked live. The executor NEVER approves
anything itself: a parked goal waits (``waiting(approval)``) until a human decides, and only a human-approved,
in-window, same-args-hash approval is dispatched (``approvals.consume`` + ``journal.dispatch``).

Safety properties implemented here (each has a test in tests/test_executor.py):
  * I5  paused => no tick starts an episode or an approved action; in-flight work is cancelled within
        ``KILL_GRACE_S`` (the runner polls ``should_stop`` before every tool call, the lane cancels the model call,
        and a watchdog cancels the episode task if a tool call is still running).
  * I6  ``should_stop`` re-reads goal and global budgets before every tool call and the model call meter charges
        every call, so no budget is exceeded by more than one model call or one tool call.
  * I7  a goal never blocks on a human: a parked approval moves it to ``waiting`` and releases the lease.
  * I12 crash-safe resume (``resume``, run before the first tick): open runs -> ``interrupted``; journal ``intent``
        rows -> ``unknown`` and the goal -> ``waiting(user)``; expired leases released; stale approvals expired;
        remaining due goals staggered. A side effect is never replayed: begin() refuses an unresolved call.
  * Goal taint is carried into every episode (sticky; I9) and a goal is never run while it has an unresolved
    unattended side effect.

The checkpoint (note + run end + spent + next_run_at + lease) is one ``BEGIN IMMEDIATE`` transaction; a crash
before commit leaves the previous checkpoint as the resume point.

With ``loop=False`` (R07 behaviour, the default for direct construction) an episode ends with a deterministic
checkpoint taken from an optional ``CHECKPOINT: done|continue|waiting|blocked|failed - note`` last line of the answer,
else from the runner's ``classify_outcome`` (done -> done; anything else -> a failed attempt, 3 failures -> blocked).

With ``loop=True`` (R08, design 5.6; the component turns it on) the same machinery runs plan -> step -> verify:
  * PLAN    first episode, read-only tools + ``goal_checkpoint(plan=[...])``; the plan is validated (<= 12 steps,
            each with an expected observable outcome) and stored in ``goals.plan_json``;
  * STEP    one episode per plan step; the model's ``goal_checkpoint`` is a PROPOSAL, never believed on its own;
  * VERIFY  mechanical kinds run here with read-only tools only (hub.autonomy.verify); ``judge`` is a read-only
            episode; ``user_confirm`` waits for the owner. Only a passed verification advances the plan (I13);
  * RETRY   failure n schedules the next run at ``min(60*4^(n-1), 3600)`` s; the 3rd failure replans (<= 2 replans);
            when the replan cap or the attempts are spent the goal is ``blocked`` with ONE escalation card (a nudge,
            never an action); the owner's reply (``goal_control resume note=...``) re-activates it;
  * K3      no-progress episodes are handed to the loop breaker (R13) when present, else counted here.
Every event/signal an episode emits is stamped with the goal's ``chain_depth`` (``events.chain_depth``) and a goal
already past ``MAX_CHAIN_DEPTH`` is blocked instead of run, so a trigger -> goal -> event loop stops.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import sqlite3
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Awaitable, Callable

from hub import clock as hub_clock
from hub import events, memory
from hub.persona import lines
from hub.autonomy import approvals, budgets, goals, journal, killswitch, planner, verify
from hub.autonomy import lane as lane_mod

log = logging.getLogger("iris.autonomy.executor")

TICK_S = 5.0
HEARTBEAT_S = 0.5           # status/pause poll while an episode runs
RENEW_S = 20.0              # lease renewal cadence (LEASE_TTL_S is 60)
KILL_GRACE_S = 1.0          # after a stop request, a still-running tool call is cancelled after this long
COOLDOWN_S = 30             # requeue delay after a 'continue' checkpoint / preemption
EPISODE_STEPS = 8
MAX_FAILED_ATTEMPTS = 3
NOTE_WINDOW = 8
PER_DAY_DEFER_S = 3600
ENV_ENABLE = "IRIS_GOAL_EXECUTOR"
ENV_LOOP = "IRIS_GOAL_LOOP"             # plan/step/verify loop on (default) or off ("0")
MAX_CHAIN_DEPTH = 2                     # trigger -> goal -> event hops (design 5.7); deeper goals are blocked, not run
_UNSET: Any = object()

# exhausted keys that mean "this episode is the last one we may start", not "stop mid-episode"
_START_ONLY = frozenset({"max_episodes", "max_episodes_per_day", "bg_episodes_per_day"})
_DEFER_KEYS = frozenset({"max_episodes_per_day"})
_GLOBAL_KEYS = frozenset({"bg_episodes_per_day", "bg_gpu_s_per_day", "bg_tokens_per_day", "bg_actions_per_day"})

_CHECKPOINT_RE = re.compile(r"^\s*CHECKPOINT:\s*(done|continue|waiting|blocked|failed)\b\s*[-:—]?\s*(.*)$",
                            re.IGNORECASE | re.MULTILINE)

RunTask = Callable[..., Awaitable[Any]]


def _ts(dt: datetime) -> str:
    return goals._ts(dt.astimezone(timezone.utc))


def _now() -> datetime:
    return hub_clock.get().now()


def parse_checkpoint(answer: str) -> tuple[str, str] | None:
    """The LAST ``CHECKPOINT:`` line of an answer as ``(status, note)``; None when there is none."""
    found = _CHECKPOINT_RE.findall(answer or "")
    if not found:
        return None
    status, note = found[-1]
    return status.lower(), note.strip()[:500]


class _Episode:
    """One guarded unit of work (an episode or an approved-call dispatch) for one goal."""

    def __init__(self, goal_id: str) -> None:
        self.goal_id = goal_id
        self.task: asyncio.Future | None = None
        self.ticket: Any = None
        self.stopped: str | None = None
        self.ctxs: list = []           # every TaskContext this episode ran under (the runner marks taint on them)
        self.watchdog: asyncio.Future | None = None
        self.started = hub_clock.get().monotonic()


class Executor:
    def __init__(self, *, run_task: RunTask | None = None, lane: Any = None, owner: str | None = None,
                 tick_s: float = TICK_S, kill_grace_s: float = KILL_GRACE_S,
                 notify: Callable[..., None] | None = None, loop: bool = False, breaker: Any = _UNSET,
                 backoff_jitter: float = 0.0, verify_dispatch: Any = None) -> None:
        self.loop = loop
        self._breaker_arg = breaker
        self.backoff_jitter = backoff_jitter
        self._verify_dispatch = verify_dispatch
        self._same: dict[str, tuple[str, int]] = {}      # local K3 fallback: goal -> (checkpoint hash, repeats)
        self._run_task_fn = run_task
        self.lane = lane or lane_mod.default()
        self.owner = owner or f"executor:{os.getpid()}:{uuid.uuid4().hex[:8]}"
        self.tick_s = tick_s
        self.kill_grace_s = kill_grace_s
        self._notify_fn = notify
        self.chaos: Callable[[str], None] | None = None     # test hook: called at named crash points
        self._loop_task: asyncio.Future | None = None
        self._ep: _Episode | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._cbs: tuple = ()
        self.episodes_run = 0

    # ------------------------------------------------------------------------------------------ lifecycle
    def attach(self) -> None:
        """Hook the kill switch (idempotent). ``start`` does this; tests that only call ``tick`` may too."""
        if self._cbs:
            return
        try:
            self._loop = asyncio.get_running_loop()
        except RuntimeError:
            self._loop = None
        self._cbs = (killswitch.on_pause(self._on_pause),)

    def detach(self) -> None:
        for fn in self._cbs:
            killswitch.remove_callback(fn)
        self._cbs = ()

    def start(self) -> None:
        self.attach()
        if self._loop_task is None or self._loop_task.done():
            self._loop_task = asyncio.ensure_future(self._run_loop())

    async def stop(self) -> None:
        self.detach()
        t, self._loop_task = self._loop_task, None
        ep = self._ep
        if ep is not None:
            self._request_stop(ep, "shutdown")
        if t is not None:
            t.cancel()
            await asyncio.gather(t, return_exceptions=True)

    async def _run_loop(self) -> None:
        clk = hub_clock.get()
        while True:
            try:
                await self.tick()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - a bad tick (locked DB, bad row) must not end the loop
                log.exception("goal executor tick failed")
            await clk.sleep(self.tick_s)

    def _chaos(self, point: str) -> None:
        if self.chaos is not None:
            self.chaos(point)

    # ------------------------------------------------------------------------------------------ kill / stop
    def _on_pause(self) -> None:
        ep = self._ep
        if ep is None:
            return
        try:
            asyncio.get_running_loop()
            self._request_stop(ep, "paused")
        except RuntimeError:  # called from a thread (sync REST handler): hop onto the loop
            if self._loop is not None and not self._loop.is_closed():
                self._loop.call_soon_threadsafe(self._request_stop, ep, "paused")

    def _request_stop(self, ep: _Episode, reason: str) -> None:
        """Ask the episode to stop now. With no model/tool in flight the task is cancelled at once; otherwise the
        runner stops at its next check and a watchdog cancels what is still running after ``kill_grace_s``."""
        if ep.stopped is None:
            ep.stopped = reason
        if ep.ticket is not None:
            try:
                ep.ticket.preempt(reason)
            except Exception:  # noqa: BLE001
                log.exception("could not preempt the lane ticket")
        task = ep.task
        if task is None or task.done():
            return
        if ep.ticket is None:
            task.cancel()
        elif ep.watchdog is None:
            ep.watchdog = asyncio.ensure_future(self._grace(ep))

    async def _grace(self, ep: _Episode) -> None:
        await hub_clock.get().sleep(self.kill_grace_s)
        if ep.task is not None and not ep.task.done():
            ep.task.cancel()

    def _overrun(self, goal: dict) -> list[str]:
        """Budget keys exhausted for work already in progress (excludes the 'may I start another' keys)."""
        out = [k for k in goals.budget_status(goal, _now(), episodes_today=0)["exhausted"] if k not in _START_ONLY]
        out += [k for k in budgets.check_global()["exhausted"] if k not in _START_ONLY]
        return out

    def _stop_check(self, ep: _Episode, *, check_budget: bool = True) -> str | None:
        """Why this episode must stop now (None = keep going). Reads fresh state every call: no caching (I10)."""
        if ep.stopped:
            return ep.stopped
        try:
            if killswitch.is_paused():
                return "paused"
            if ep.ticket is not None and ep.ticket.should_yield():
                return "preempted"
            g = goals.get(ep.goal_id)
            if g["status"] != "active":
                return f"goal_{g['status']}"
            if g["lease_owner"] != self.owner:
                return "lease_lost"
            if check_budget:
                if self._overrun(g):
                    return "budget"
                if budgets.episode_over(ep.started, g):
                    return "episode_time"
        except Exception:  # noqa: BLE001 - cannot tell: stop (fail closed)
            log.exception("stop check failed; stopping the episode")
            return "check_failed"
        return None

    def _should_stop(self, ep: _Episode) -> bool:
        reason = self._stop_check(ep)
        if reason and not ep.stopped:
            ep.stopped = reason          # remember WHY we stopped (preempted / budget / paused ...) for the checkpoint
        return reason is not None

    async def _heartbeat(self, ep: _Episode) -> None:
        clk = hub_clock.get()
        last_renew = clk.monotonic()
        while True:
            await clk.sleep(HEARTBEAT_S)
            reason = self._stop_check(ep, check_budget=False)
            if reason:
                self._request_stop(ep, reason)
                continue
            if clk.monotonic() - last_renew >= RENEW_S:
                last_renew = clk.monotonic()
                try:
                    if not goals.renew_lease(ep.goal_id, self.owner):
                        self._request_stop(ep, "lease_lost")
                except Exception:  # noqa: BLE001
                    log.exception("lease renewal failed")
                    self._request_stop(ep, "lease_lost")

    async def _guarded(self, goal_id: str, body: Callable[[_Episode], Awaitable[Any]]) -> Any:
        """Run ``body`` as a task with a heartbeat and the kill/stop machinery. A stop we asked for returns None;
        an outer cancellation propagates; any other BaseException (a crash) passes through untouched."""
        ep = _Episode(goal_id)
        self._ep = ep
        # Everything the episode publishes (events, signals, goal events) is stamped with the goal's chain depth: the
        # task below copies this context, so tool threads and nested tasks inherit it.
        with events.chain_scope(self._goal_depth(goal_id)):
            ep.task = asyncio.ensure_future(body(ep))
            hb = asyncio.ensure_future(self._heartbeat(ep))
        try:
            await asyncio.wait({ep.task})
        except asyncio.CancelledError:      # we (the loop / a caller) are being cancelled: take the episode down too
            ep.task.cancel()
            await asyncio.gather(ep.task, return_exceptions=True)
            raise
        finally:
            hb.cancel()
            if ep.watchdog is not None:
                ep.watchdog.cancel()
            self._ep = None
        if ep.task.cancelled():             # a stop WE asked for (kill / pause / yield): not an error
            return None
        return ep.task.result()             # re-raises a crash (BaseException) untouched

    @staticmethod
    def _goal_depth(goal_id: str) -> int:
        """The trigger->goal chain depth recorded in the goal's provenance (0 for an owner goal). Unreadable = 0 is
        safe here: the depth only ever stamps events and lets ``_maybe_run`` stop a deep goal."""
        try:
            v = (goals.get(goal_id).get("provenance") or {}).get("chain_depth")
        except Exception:  # noqa: BLE001
            return 0
        return v if isinstance(v, int) and not isinstance(v, bool) and v >= 0 else 0

    # ------------------------------------------------------------------------------------------ breaker (R13)
    def _br(self) -> Any:
        if self._breaker_arg is not _UNSET:
            return self._breaker_arg
        try:
            from hub.autonomy import breaker
            return breaker
        except ImportError:            # R13 not merged yet: the local K3 fallback below keeps loops bounded
            return None

    def _breaker_paused(self) -> bool:
        br = self._br()
        try:
            return bool(br is not None and hasattr(br, "executor_paused") and br.executor_paused())
        except Exception:  # noqa: BLE001 - cannot tell: do not run
            log.exception("breaker pause check failed")
            return True

    def _note_progress(self, gid: str, digest: str, progressed: bool) -> bool:
        """K3 (design 5.10): 3 consecutive episodes with an identical checkpoint hash and nothing new -> goal
        ``blocked`` + one escalation card. The breaker owns the count when it exists; else it is kept here."""
        br = self._br()
        tripped = False
        try:
            if br is not None and hasattr(br, "note_episode"):
                tripped = bool(br.note_episode(gid, digest, progressed))
            else:
                prev = self._same.get(gid)
                n = 1 if (progressed or prev is None or prev[0] != digest) else prev[1] + 1
                tripped = n >= 3
                self._same[gid] = (digest, 0 if tripped else n)
        except Exception:  # noqa: BLE001 - a breaker bug must not take the executor down
            log.exception("K3 check failed for goal %s", gid)
            return False
        if not tripped:
            return False
        try:
            g = goals.get(gid)
            if g["status"] in ("active", "waiting"):
                goals.add_note(gid, "question", "I am going around in circles (no progress in 3 episodes). "
                               "Tell me what to try.", {"breaker": "K3"})
                g = goals.transition(gid, "blocked", actor="system", reason="loop breaker K3: no progress")
            self._nudge(g, f"'{g['title']}' is stuck", lines.pick("executor.stuck", title=g["title"]), "warn")
        except goals.GoalError:
            log.exception("could not block goal %s after K3", gid)
        return True

    # ------------------------------------------------------------------------------------------ nudges
    def _nudge(self, goal: dict, title: str, body: str = "", severity: str = "info") -> None:
        try:
            if self._notify_fn is not None:
                self._notify_fn(goal, title, body, severity)
                return
            from hub.autonomy import attention
            attention.submit(attention.Nudge(
                title=title, body=body, kind="goal", key=f"goal:{goal['id']}", severity=severity, tier="card",
                tainted=goal.get("taint", "none") != "none", source="goal_executor", why="goal executor"))
            events.publish("goal_nudge", {"goal_id": goal["id"], "title": title, "body": body, "severity": severity})
        except Exception:  # noqa: BLE001 - a nudge is garnish; the state change already happened
            log.exception("goal nudge failed for %s", goal.get("id"))

    # ------------------------------------------------------------------------------------------ resume
    def resume(self) -> dict:
        """Crash-safe resume (design 5.6 order). Run once before the first tick. Never executes anything."""
        out: dict[str, Any] = {}
        now = _now()
        stamp = _ts(now)
        # (1) runs that never ended
        conn = memory._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            cur = conn.execute("UPDATE goal_runs SET ended_at=?, outcome='interrupted', stop_reason='restart' "
                               "WHERE ended_at IS NULL", (stamp,))
            out["interrupted_runs"] = cur.rowcount
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()
        # (1b) sticky taint: a goal is never less tainted than its approvals / journal rows (kill between the two writes)
        out["taint_raised"] = self._guard_missing_tables(self._reconcile_taint)
        # (2) journal: intent -> unknown; the goal waits for the owner (I12)
        swept = journal.startup_sweep()
        out["unknown"] = swept.get("unknown", 0)
        out["waiting_user"] = self._park_unknown_goals()
        # (3) expired leases
        conn = memory._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            cur = conn.execute("UPDATE goals SET lease_owner=NULL, lease_expires_at=NULL WHERE lease_owner IS NOT NULL "
                               "AND (lease_expires_at IS NULL OR lease_expires_at <= ?)", (stamp,))
            out["leases_released"] = cur.rowcount
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()
        # (4) approvals approved past the window -> expired (never auto-approved)
        out["approvals"] = approvals.startup_sweep()
        out["orphaned_approvals"] = self._guard_missing_tables(self._surface_orphaned_approvals)
        # (5) stagger what is due now so a restart is not a thundering herd
        conn = memory._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            rows = conn.execute("SELECT id FROM goals WHERE status='active' AND next_run_at IS NOT NULL AND "
                                "next_run_at <= ? AND lease_owner IS NULL ORDER BY next_run_at, created_at",
                                (stamp,)).fetchall()
            for k, r in enumerate(rows, start=1):
                conn.execute("UPDATE goals SET next_run_at=? WHERE id=?",
                             (_ts(now + timedelta(seconds=COOLDOWN_S * k)), r["id"]))
            out["staggered"] = len(rows)
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()
        return out

    @staticmethod
    def _guard_missing_tables(fn: Callable[[], int]) -> int:
        try:
            return fn()
        except sqlite3.OperationalError as e:     # a component set without goals/approvals/side_effects tables
            if "no such table" not in str(e):
                raise
            return 0

    def _reconcile_taint(self) -> int:
        """Raise each goal's taint (monotonic, one transaction) to the max over its approvals and journal rows, BEFORE
        the goal can be scheduled again. Never lowers anything."""
        conn = memory._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            n = 0
            for r in conn.execute(
                    "SELECT g, MAX(CASE t WHEN 'strict' THEN 2 WHEN 'low' THEN 1 ELSE 0 END) AS rank FROM "
                    "(SELECT goal_id AS g, taint AS t FROM approvals UNION ALL SELECT goal_id, taint FROM side_effects) "
                    "WHERE g IS NOT NULL GROUP BY g").fetchall():
                if r["rank"] > 0:
                    n += conn.execute(
                        "UPDATE goals SET taint=?, updated_at=? WHERE id=? AND "
                        "(CASE taint WHEN 'none' THEN 0 WHEN 'low' THEN 1 ELSE 2 END) < ?",
                        ("low" if r["rank"] == 1 else "strict", _ts(_now()), r["g"], r["rank"])).rowcount
            conn.commit()
            return n
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _surface_orphaned_approvals(self) -> int:
        """A kill between ``approvals.consume`` and ``journal.begin`` spends the owner's approval with no side effect.
        Never re-run it, never drop it silently: note on the goal, ONE nudge, and mark the row (provenance
        ``orphaned_at``; the status CHECK is left alone, 'consumed' stays truthful: the approval WAS spent)."""
        conn = memory._connect()
        try:
            rows = conn.execute(
                "SELECT a.id, a.goal_id, a.tool, a.summary, a.provenance_json FROM approvals a JOIN goals g ON g.id = a.goal_id "
                "WHERE a.status = 'consumed' AND g.status IN ('active','waiting','paused') AND NOT EXISTS "
                "(SELECT 1 FROM side_effects s WHERE s.approval_id = a.id)").fetchall()
        finally:
            conn.close()
        n = 0
        for r in rows:
            try:
                prov = json.loads(r["provenance_json"] or "{}")
            except (json.JSONDecodeError, TypeError):
                prov = {}
            if not isinstance(prov, dict) or prov.get("orphaned_at"):
                continue
            prov["orphaned_at"] = _ts(_now())
            conn = memory._connect()
            try:
                cur = conn.execute("UPDATE approvals SET provenance_json=? WHERE id=? AND provenance_json=?",
                                   (json.dumps(prov, sort_keys=True), r["id"], r["provenance_json"]))
                conn.commit()
                if cur.rowcount != 1:
                    continue
            finally:
                conn.close()
            try:
                g = goals.get(r["goal_id"])
                what = r["summary"] or r["tool"]
                goals.add_note(g["id"], "question", f"The action you approved ({what}) never started: I restarted before "
                               "running it. It was NOT run and will not be re-run on its own; ask again if you still want it.",
                               {"orphaned_approval": r["id"]})
                self._nudge(g, f"Approved action did not run for '{g['title']}'",
                            f"{what}: I restarted before running it. Ask me again if you still want it.", "warn")
                n += 1
            except goals.GoalError:
                log.exception("could not surface orphaned approval %s", r["id"])
        return n

    def _park_unknown_goals(self) -> int:
        n = 0
        conn = memory._connect()
        try:
            rows = conn.execute("SELECT goal_id, tool FROM side_effects WHERE status='unknown' AND initiator != 'user' "
                                "AND goal_id IS NOT NULL ORDER BY id").fetchall()
        finally:
            conn.close()
        seen: dict[str, str] = {}
        for r in rows:
            seen.setdefault(r["goal_id"], r["tool"])
        for gid, tool in seen.items():
            if self._wait_for_unknown(gid, tool):
                n += 1
        return n

    def _wait_for_unknown(self, gid: str, tool: str) -> bool:
        try:
            g = goals.get(gid)
            if g["status"] != "active":
                return False
            goals.add_note(gid, "question", f"I was in the middle of {tool} when I restarted; check it and tell me "
                           "to continue.", {"unknown": True, "tool": tool})
            g = goals.transition(gid, "waiting", wait_kind="user", actor="system", reason="unknown side effect")
            self._nudge(g, f"Check on '{g['title']}'",
                        f"I was in the middle of {tool} when I restarted. Check it and tell me to continue.", "warn")
            return True
        except goals.GoalError:
            log.exception("could not park goal %s for an unknown side effect", gid)
            return False

    # ------------------------------------------------------------------------------------------ tick
    async def tick(self) -> int:
        """One pass: parked approvals, then due goals. Returns how many episodes/actions ran."""
        if killswitch.is_paused():                                                    # I5
            return 0
        if self.loop and self._breaker_paused():                                      # K6 retry storm: pause 30 min
            return 0
        n = 0
        if self.loop:
            self._expire_confirms()
        try:
            approvals.expire_due()
        except Exception:  # noqa: BLE001
            log.exception("approval expiry failed")
        n += await self._service_approvals()
        for g in goals.due(_now()):
            if killswitch.is_paused():
                break
            if await self._maybe_run(g["id"]):
                n += 1
        return n

    def _budget_gate(self, goal: dict) -> str:
        """'ok' | 'paused' (goal budget spent: paused + nudge) | 'deferred' (a daily cap) | 'global'."""
        glob = budgets.check_global()["exhausted"]
        if glob:
            return "global"
        ok, exhausted = budgets.can_start_episode(goal, now=_now())
        if ok:
            return "ok"
        if set(exhausted) <= _DEFER_KEYS:
            goals.update(goal["id"], next_run_at=_ts(_now() + timedelta(seconds=PER_DAY_DEFER_S)), actor="system")
            return "deferred"
        keys = sorted(set(exhausted) - _DEFER_KEYS)
        try:
            goals.add_note(goal["id"], "progress", f"Paused: budget used ({', '.join(keys)}).", {"exhausted": keys})
            g = goals.transition(goal["id"], "paused", actor="system", reason="budget: " + ",".join(keys),
                                 paused_by="budget")
            self._nudge(g, f"'{g['title']}' used its budget", lines.pick("executor.budget", title=g["title"]), "info")
        except goals.GoalError:
            log.exception("could not pause goal %s on budget", goal["id"])
        return "paused"

    async def _maybe_run(self, goal_id: str) -> bool:
        try:
            g = goals.get(goal_id)
        except goals.GoalError:
            return False
        if g["status"] != "active":
            return False
        if journal.blocking_unknown(goal_id):                                          # I12: never run past one
            tool = journal.blocking_unknown(goal_id)[0]["tool"]
            self._wait_for_unknown(goal_id, tool)
            return False
        if self._goal_depth(goal_id) > MAX_CHAIN_DEPTH:                 # trigger->goal->event loop
            self._block_deep(g)
            return False
        if self._budget_gate(g) != "ok":
            return False
        if not goals.claim_lease(goal_id, self.owner):
            return False
        await self._guarded(goal_id, lambda ep: self._episode(g, ep))
        self.episodes_run += 1
        return True

    def _block_deep(self, goal: dict) -> None:
        depth = self._goal_depth(goal["id"])
        try:
            goals.add_note(goal["id"], "error", f"Not run: this goal is {depth} automatic hops from anything you "
                           f"asked for (limit {MAX_CHAIN_DEPTH}). Tell me if it should run.", {"chain_depth": depth})
            g = goals.transition(goal["id"], "blocked", actor="system", reason=f"chain depth {depth} > {MAX_CHAIN_DEPTH}")
            self._nudge(g, f"'{g['title']}' stopped: automatic chain too long",
                        lines.pick("executor.chain"), "warn")
        except goals.GoalError:
            log.exception("could not block deep goal %s", goal["id"])

    # ------------------------------------------------------------------------------------------ the episode
    def _prompt(self, goal: dict) -> str:
        notes = [n for n in goals.list_notes(goal["id"], limit=60)
                 if n["kind"] in ("checkpoint", "side_effect", "user", "question", "error", "plan", "verify")]
        lines = []
        for n in notes[-NOTE_WINDOW:]:
            tag = "ALREADY DONE, do not repeat" if n["kind"] == "side_effect" else n["kind"]
            lines.append(f"- [{tag}] {n['text']}")
        if lines and goal.get("taint", "none") != "none":
            lines = planner.untrusted_block(lines)
        rem = goals.budget_status(goal, _now(), episodes_today=goals.episodes_today(goal["id"]))["remaining"]
        parts = [f"Goal: {goal['title']}"]
        if goal["spec"]:
            parts.append(goal["spec"])
        parts.append("Earlier notes:\n" + "\n".join(lines) if lines else "Earlier notes: none yet.")
        parts.append(f"Remaining budget: {rem['episodes']} episodes, {max(0, rem['tokens'])} tokens, "
                     f"{rem['steps']} steps.")
        parts.append("Do the next useful part of this goal now. End your answer with one line: "
                     "CHECKPOINT: done|continue|waiting|blocked|failed - a one-line note.")
        return "\n\n".join(parts)

    def _task_ctx(self, goal: dict, ep: _Episode, phase: str = "work") -> Any:
        from hub.agent import runner, taint
        g = goal
        b = {**goals.DEFAULT_BUDGET, **(g.get("budget") or {})}
        spent_steps = int((g.get("spent") or {}).get("steps", 0))
        steps = max(1, min(EPISODE_STEPS, b["max_steps_total"] - spent_steps))
        time_s = float(b["max_episode_s"])
        if phase != "work":                                  # the loop's bounded episodes (design 5.6)
            steps = max(1, min(planner.STEP_BUDGET if phase == "step" else 6, steps))
            time_s = min(planner.MAX_EPISODE_S, time_s)
        ctx = runner.TaskContext(
            source="goal", initiator="goal", attended=False, goal_id=g["id"], approval_mode="park",
            should_stop=lambda: self._should_stop(ep),
            step_budget=steps, time_budget_s=time_s, require_tool=False, learn=False, use_procedures=False,
            spoken=False, send_done=False, data={"chain_depth": self._goal_depth(g["id"]), "goal_id": g["id"],
                                                 "phase": phase})
        if phase != "work":
            ctx.tools = self._tools_for(phase)
            ctx.route_tools = True      # the tool router narrows this explicit list to what the goal needs
        if g["taint"] != "none":                       # sticky taint rides into every episode (I9)
            ctx.tainted = True
            ctx.taint_sources.add(taint.PRIVATE if g["taint"] == "strict" else taint.WEB)
        ep.ctxs.append(ctx)
        return ctx

    def _absorb_taint(self, ep: _Episode) -> None:
        """W3 audit H1: whatever untrusted content the episode read (the runner marks ``ctx.tainted``) becomes the GOAL's
        taint BEFORE any checkpoint note, plan or CHECKPOINT line is written. Monotonic: only an owner action clears it."""
        from hub.agent import runner
        for ctx in ep.ctxs:
            if getattr(ctx, "tainted", False):
                try:
                    goals.raise_taint(ep.goal_id, runner._taint_level(ctx))
                except goals.GoalError:
                    log.warning("could not raise taint on goal %s", ep.goal_id, exc_info=True)

    def _tools_for(self, phase: str) -> list[dict]:
        """plan / verify episodes may only LOOK (the runner refuses any tool not offered, and the gate still decides
        every call); a step episode gets every tool plus ``goal_checkpoint``."""
        from hub.agent import risk
        from hub.tools import goal_tools, registry
        defs = list(registry.active_tool_definitions())
        if phase in ("plan", "verify"):
            defs = [t for t in defs if risk.in_read_only_set(t["function"]["name"])
                    and t["function"]["name"] != "goal_checkpoint"]
        if phase != "verify" and not any(t["function"]["name"] == "goal_checkpoint" for t in defs):
            defs.append(goal_tools.definition("goal_checkpoint"))
        return defs

    async def _episode(self, goal: dict, ep: _Episode) -> None:
        if self.loop:
            await self._episode_loop(goal, ep)
            return
        gid = goal["id"]
        run_id = goals.start_run(gid)
        budgets.record_call(gid, episodes=1, background=True)
        before = goals.get(gid)["spent"] or {}
        result: Any = None
        error = ""
        try:
            async with self.lane.background(f"goal:{gid}") as ticket:
                ep.ticket = ticket
                tok = budgets._goal_var.set(gid)
                try:
                    fn = self._run_task_fn
                    if fn is None:
                        from hub.agent import runner
                        fn = runner.run_task
                    result = await fn(self._prompt(goals.get(gid)), self._task_ctx(goals.get(gid), ep))
                finally:
                    budgets._goal_var.reset(tok)
                    self._absorb_taint(ep)
        except asyncio.CancelledError:
            if ep.stopped is None:
                raise
        except lane_mod.Preempted:
            ep.stopped = ep.stopped or "preempted"
        except Exception as e:  # noqa: BLE001 - one bad episode must not take the executor down
            log.exception("episode for goal %s failed", gid)
            error = f"{type(e).__name__}: {e}"
        self._chaos("before_checkpoint")
        self._checkpoint(goal, ep, run_id, result, error, before)

    # ------------------------------------------------------------------------------------------ checkpoint
    def _decide(self, goal: dict, ep: _Episode, result: Any, error: str) -> dict:
        """The deterministic checkpoint: ``{status, note, kind, wait_kind, attempt, next_in_s}`` (no model)."""
        early = self._interrupt_decision(goal, ep)
        if early is not None:
            return early
        attempt = int(goal.get("attempt") or 0)
        stop = ep.stopped
        outcome = getattr(result, "outcome", "failed") if result is not None else "failed"
        answer = getattr(result, "answer", "") or ""
        marker = parse_checkpoint(answer)
        note = (marker[1] if marker and marker[1] else answer.strip().splitlines()[-1][:300] if answer.strip()
                else error[:300] or outcome)
        return self._decide_work(goal, stop, result, error, attempt, outcome, marker, note)

    def _interrupt_decision(self, goal: dict, ep: _Episode) -> dict | None:
        """Decisions that do not depend on what the model said: we were stopped, preempted, parked on an approval, or a
        side effect is unresolved. None = the episode ended on its own."""
        gid = goal["id"]
        attempt = int(goal.get("attempt") or 0)
        stop = ep.stopped
        if stop in ("paused", "lease_lost", "shutdown") or (stop or "").startswith("goal_"):
            return {"status": "stay", "note": f"stopped: {stop}", "kind": "progress", "outcome": "cancelled"}
        if stop == "preempted":
            return {"status": "active", "note": "yielded to you; resuming shortly", "kind": "progress",
                    "next_in_s": COOLDOWN_S, "attempt": attempt, "outcome": "preempted"}
        pending = [a for a in approvals.list_approvals("pending", 200) if a.get("goal_id") == gid]
        if pending:
            a = pending[0]
            return {"status": "waiting", "wait_kind": "approval", "kind": "question", "attempt": attempt,
                    "note": f"Waiting for your approval: {a.get('summary') or a['tool']}", "outcome": "waiting",
                    "approval_ids": [x["id"] for x in pending]}
        unknown = journal.blocking_unknown(gid)
        if unknown:
            return {"status": "waiting", "wait_kind": "user", "kind": "question", "attempt": attempt,
                    "note": f"I was in the middle of {unknown[0]['tool']} when it was interrupted; check it and tell "
                            "me to continue.", "outcome": "unknown"}
        return None

    def _decide_work(self, goal: dict, stop: Any, result: Any, error: str, attempt: int, outcome: str,
                     marker: Any, note: str) -> dict:
        if marker and marker[0] in ("waiting", "blocked"):               # a stop the model asked for is always safe
            return {"status": marker[0], "wait_kind": "user" if marker[0] == "waiting" else "", "note": note,
                    "kind": "question", "attempt": attempt, "outcome": outcome}
        clean = result is not None and outcome == "done" and not error
        if clean and (marker is None or marker[0] == "done"):
            declined = self._declined_decision(goal, [], None, outcome)
            if declined is not None:
                return declined                # something the owner declined: honest blocked, never done
            return {"status": "done", "note": note, "kind": "result", "attempt": 0, "outcome": outcome}
        if marker and marker[0] == "failed" and clean:
            return {"status": "failed", "note": note, "kind": "error", "attempt": attempt, "outcome": outcome}
        if clean and marker and marker[0] == "continue":
            return {"status": "active", "note": note, "kind": "checkpoint", "attempt": 0, "next_in_s": COOLDOWN_S,
                    "outcome": outcome}
        if stop in ("budget", "episode_time"):                           # we cut it off: not the goal's failure
            return {"status": "active", "note": f"stopped at the {stop.replace('_', ' ')} limit", "kind": "checkpoint",
                    "attempt": attempt, "next_in_s": COOLDOWN_S, "outcome": outcome}
        attempt += 1                                                     # a failed attempt
        if attempt >= MAX_FAILED_ATTEMPTS:
            return {"status": "blocked", "note": f"Stuck after {attempt} attempts: {note}", "kind": "question",
                    "attempt": attempt, "outcome": outcome}
        return {"status": "active", "note": f"attempt {attempt} did not finish: {note}", "kind": "error",
                "attempt": attempt, "next_in_s": min(60 * 4 ** (attempt - 1), 3600), "outcome": outcome}

    # ------------------------------------------------------------------------------------------ owner declines
    @staticmethod
    def _denied_for(gid: str) -> list[dict]:
        """Hard fact: approvals the OWNER declined for this goal (live card or parked). No model is consulted."""
        return approvals.denied_for_goal(gid)

    def _declined_decision(self, goal: dict, steps: list[dict], idx: int | None, outcome: str) -> dict | None:
        """An owner decline is terminal for the step it happened in: it is recorded on the step, can never be passed or
        overridden by a verification (mechanical or judge), and the goal ends ``blocked`` (never ``done``) with the
        honest reason. Returns the decision, or None when nothing was declined."""
        gid = goal["id"]
        try:
            rows = self._denied_for(gid)
        except Exception:  # noqa: BLE001 - cannot read the facts: never count the goal as done on a guess
            log.exception("could not read declined approvals for %s", gid)
            return {"status": "blocked", "kind": "question", "attempt": int(goal.get("attempt") or 0),
                    "outcome": outcome, "note": "Blocked: I could not check whether you declined any step, so I will "
                    "not call this done."}
        claimed = {i for s in steps for i in s.get("declined_ids", [])}
        fresh = [a for a in rows if a["id"] not in claimed]
        if fresh and idx is not None and steps:
            st = steps[idx]
            st["declined_ids"] = [*st.get("declined_ids", []), *[a["id"] for a in fresh]]
            st["declined"] = [*st.get("declined", []), *[str(a.get("summary") or a["tool"])[:120] for a in fresh]]
            st["declined_tools"] = [*st.get("declined_tools", []), *[str(a["tool"])[:40] for a in fresh]]
            st["status"] = "declined"
            for k in ("judge_pending", "awaiting_confirm", "confirm_id"):
                st.pop(k, None)
        bad = [(i, s) for i, s in enumerate(steps) if s.get("declined_ids")]
        if not bad and not rows:
            return None
        if not bad:                                    # declined, but no plan step to pin it on (single-phase)
            what = "; ".join(str(a.get("summary") or a["tool"])[:80] for a in rows[:3])
            note = f"Blocked, not done: you declined {what}. I did not do it and nothing I check can override that."
        else:
            what = "; ".join(f"step {i + 1} ({'; '.join(s.get('declined', [])[:2])})" for i, s in bad)
            done = sum(1 for s in steps if s.get("status") == "done")
            note = (f"Blocked, not done: you declined {what}. I did not do it, and no check can override that. "
                    f"{done} of {len(steps)} steps were finished.")
        d = {"status": "blocked", "kind": "question", "attempt": int(goal.get("attempt") or 0), "outcome": outcome,
             "note": note[:goals.MAX_NOTE], "notes": [("verify", "NOT verified: " + note[:240], {"ok": False, "declined": True})]}
        if steps:
            d["sets"] = {"plan_json": planner.dump(steps)}
        return d

    # ------------------------------------------------------------------------------------------ the R08 loop
    def _loop_phase(self, goal: dict) -> tuple[str, list[dict], int | None]:
        steps = planner.load(goal)
        if not steps:
            return "plan", [], None
        idx = planner.current_index(goal, steps)
        if idx is None:
            return "finish", steps, None          # every step verified but the goal is still active: close it
        if steps[idx].get("judge_pending"):
            return "verify", steps, idx
        if steps[idx].get("awaiting_confirm"):
            return "confirm", steps, idx
        return "step", steps, idx

    def _loop_notes(self, gid: str) -> list[dict]:
        return [n for n in goals.list_notes(gid, limit=60)
                if n["kind"] in ("checkpoint", "side_effect", "user", "question", "error", "plan", "verify")]

    def _loop_prompt(self, goal: dict, phase: str, steps: list[dict], idx: int | None) -> str:
        notes = self._loop_notes(goal["id"])
        rem = goals.budget_status(goal, _now(), episodes_today=goals.episodes_today(goal["id"]))["remaining"]
        if phase == "plan":
            return planner.plan_prompt(goal, notes, rem, replan=int(goal.get("replans") or 0) > 0)
        if phase == "verify":
            return planner.judge_prompt(goal, steps[idx], notes)
        return planner.step_prompt(goal, steps, idx, notes, rem)

    @staticmethod
    def _claim(col: Any, result: Any) -> str:
        """What the episode claims, from the model's checkpoint (a proposal) or, failing that, facts and the
        ``CHECKPOINT:`` line. Never from prose."""
        if col is not None and col.status:
            return col.status
        if result is None:
            return "failed"
        marker = parse_checkpoint(getattr(result, "answer", "") or "")
        if marker:
            return "step_done" if marker[0] == "done" else marker[0]
        return "step_done" if getattr(result, "outcome", "failed") == "done" else "failed"

    @staticmethod
    def _valid_evidence(gid: str, seqs: list[int]) -> list[int]:
        """Evidence is only believed when it names a journal row of THIS goal that finished ok (I13)."""
        if not seqs:
            return []
        conn = memory._connect()
        try:
            q = ",".join("?" for _ in seqs)
            rows = conn.execute(f"SELECT result_seq FROM side_effects WHERE goal_id=? AND status='done' "
                                f"AND result_seq IN ({q})", (gid, *seqs)).fetchall()
        finally:
            conn.close()
        return sorted({r["result_seq"] for r in rows})

    def _confirm_result(self, goal: dict, step: dict) -> verify.VerifyResult:
        """Fail closed: only an explicit, authenticated affirmative for THIS question verifies (verify.confirm_verdict)."""
        notes = goals.list_notes(goal["id"], kind="user", limit=50)
        return verify.confirm_verdict(notes, question_id=str(step.get("confirm_id") or ""),
                                      since=str(step.get("awaiting_confirm")), risky=bool(step.get("side_effecting")))

    def _expire_confirms(self) -> None:
        """A user_confirm question nobody answered within CONFIRM_TTL_S never auto-passes: the goal is blocked with
        ONE attention card (a nudge, never an action)."""
        now = _now()
        try:
            waiting = [g for g in goals.list_goals("waiting", 200) if g["wait_kind"] == "user"]
        except Exception:  # noqa: BLE001
            log.exception("could not list waiting goals")
            return
        for g in waiting:
            steps = planner.load(g)
            idx = planner.current_index(g, steps) if steps else None
            since = steps[idx].get("awaiting_confirm") if idx is not None else None
            if not since:
                continue
            try:
                age = (now - datetime.fromisoformat(str(since))).total_seconds()
                if age < verify.CONFIRM_TTL_S:
                    continue
                steps[idx].pop("awaiting_confirm", None)
                steps[idx].pop("confirm_id", None)
                conn = memory._connect()
                try:
                    conn.execute("UPDATE goals SET plan_json=?, escalated_at=? WHERE id=?",
                                 (planner.dump(steps), _ts(now), g["id"]))
                    conn.commit()
                finally:
                    conn.close()
                goals.add_note(g["id"], "question", "Nobody confirmed this step in time, so I did not count it. "
                               "What should I do?", {"timeout": True})
                g2 = goals.transition(g["id"], "blocked", actor="system", reason="confirmation timed out")
                self._nudge(g2, f"'{g2['title']}' is stuck", "I asked you to confirm a step and heard nothing.", "warn")
            except Exception:  # noqa: BLE001
                log.exception("confirm expiry failed for %s", g.get("id"))

    async def _episode_loop(self, goal: dict, ep: _Episode) -> None:
        from hub.tools import goal_tools
        gid = goal["id"]
        phase, steps, idx = self._loop_phase(goal)
        run_id = goals.start_run(gid)
        budgets.record_call(gid, episodes=1, background=True)
        before = goals.get(gid)["spent"] or {}
        result: Any = None
        error = ""
        vres: verify.VerifyResult | None = None
        col = goal_tools.begin(gid, phase)
        try:
            if phase in ("plan", "step", "verify"):
                async with self.lane.background(f"goal:{gid}") as ticket:
                    ep.ticket = ticket
                    tok = budgets._goal_var.set(gid)
                    try:
                        fn = self._run_task_fn
                        if fn is None:
                            from hub.agent import runner
                            fn = runner.run_task
                        cur = goals.get(gid)
                        result = await fn(self._loop_prompt(cur, phase, steps, idx), self._task_ctx(cur, ep, phase))
                    finally:
                        budgets._goal_var.reset(tok)
                        self._absorb_taint(ep)
            if ep.stopped is None and not (phase in ("plan", "step", "verify") and result is None):
                if phase == "step" and self._claim(col, result) in ("step_done", "done"):
                    v = steps[idx]["verify"]
                    if v["kind"] in verify.MECHANICAL:                  # the hub checks it itself, read-only, no model
                        vres = await verify.run_mechanical(v["kind"], v["spec"], goals.get(gid),
                                                           dispatch=self._verify_dispatch)
                elif phase == "verify":
                    vres = verify.parse_verdict(getattr(result, "answer", "") or "")
                elif phase == "confirm":
                    vres = self._confirm_result(goal, steps[idx])
        except asyncio.CancelledError:
            if ep.stopped is None:
                raise
        except lane_mod.Preempted:
            ep.stopped = ep.stopped or "preempted"
        except Exception as e:  # noqa: BLE001 - one bad episode must not take the executor down
            log.exception("episode for goal %s failed", gid)
            error = f"{type(e).__name__}: {e}"
        finally:
            goal_tools.end(gid)
        self._chaos("before_checkpoint")
        lp = {"phase": phase, "steps": steps, "idx": idx, "col": col, "vres": vres}
        self._checkpoint(goal, ep, run_id, result, error, before, lp)

    def _fail(self, goal: dict, steps: list[dict], idx: int | None, note: str, outcome: str) -> dict:
        """One failed attempt: retry with exact backoff, replan on the 3rd, escalate when the caps are spent."""
        gid = goal["id"]
        attempt = int(goal.get("attempt") or 0) + 1
        replans = int(goal.get("replans") or 0)
        action = planner.after_failure(attempt, replans, has_plan=bool(steps))
        if idx is not None and steps:                      # a failed check leaves no half-verified flags behind
            for k in ("judge_pending", "awaiting_confirm", "confirm_id"):
                steps[idx].pop(k, None)
        if action == "retry":
            br = self._br()
            try:
                if br is not None and hasattr(br, "note_retry"):
                    br.note_retry()                        # K6: > 20 retries/h globally pauses the executor
            except Exception:  # noqa: BLE001
                log.exception("retry-storm note failed")
            return {"status": "active", "kind": "error", "attempt": attempt, "outcome": outcome,
                    "note": f"attempt {attempt} did not work: {note}",
                    "next_in_s": planner.backoff_s(attempt, gid, jitter=self.backoff_jitter), "backoff": True,
                    "sets": {"plan_json": planner.dump(steps)} if steps else {}}
        if action == "replan":
            return {"status": "active", "kind": "plan", "attempt": 0, "outcome": outcome,
                    "note": f"Replanning ({replans + 1}/{planner.MAX_REPLANS}) after {attempt} failed attempts: "
                            f"{note}",
                    "next_in_s": planner.backoff_s(attempt, gid, jitter=self.backoff_jitter), "backoff": True,
                    "sets": {"plan_json": None, "plan_step": None, "replans": replans + 1}}
        return {"status": "blocked", "kind": "question", "attempt": attempt, "outcome": outcome, "escalate": True,
                "note": f"I am stuck after {attempt} failed attempts ({note}). What should I try?",
                "sets": {"plan_json": planner.dump(steps)} if steps else {}}

    def _decide_loop(self, goal: dict, ep: _Episode, result: Any, error: str, lp: dict) -> dict:
        """The loop's deterministic checkpoint (no model): plan accepted / step advanced / retry / replan / escalate."""
        early = self._interrupt_decision(goal, ep)
        if early is not None:
            return early
        gid, phase, steps, idx, col, vres = goal["id"], lp["phase"], lp["steps"], lp["idx"], lp["col"], lp["vres"]
        attempt = int(goal.get("attempt") or 0)
        stop = ep.stopped
        outcome = getattr(result, "outcome", "failed") if result is not None else ("verified" if vres else "failed")
        answer = getattr(result, "answer", "") or ""
        marker = parse_checkpoint(answer)
        note = ((col.note if col is not None and col.note else "")
                or (marker[1] if marker and marker[1] else "")
                or (answer.strip().splitlines()[-1][:300] if answer.strip() else error[:300] or outcome))
        if stop in ("budget", "episode_time"):                           # we cut it off: not the goal's failure
            return {"status": "active", "note": f"stopped at the {stop.replace('_', ' ')} limit", "kind": "checkpoint",
                    "attempt": attempt, "next_in_s": COOLDOWN_S, "outcome": outcome}
        if phase == "plan":
            if col is not None and col.plan and not error:
                text = "Plan: " + "; ".join(f"{i}. {s['text']}" for i, s in enumerate(col.plan, start=1))
                return {"status": "active", "kind": "plan", "attempt": 0, "next_in_s": COOLDOWN_S, "outcome": outcome,
                        "note": text[:goals.MAX_NOTE], "progressed": True,
                        "sets": {"plan_json": planner.dump(col.plan), "plan_step": 0}}
            rej = list(getattr(col, "rejections", []) or []) if col is not None else []
            if rej:
                prior = sum(1 for n in goals.list_notes(gid, limit=200) if n["kind"] == "plan"
                            and (n.get("data") or {}).get("rejected"))
                if len(rej) >= 2 or prior >= 1:
                    # the plan and its ONE repair attempt were both invalid: no plan means no action. Notify-only.
                    why = rej[-1][:200]
                    return {"status": "blocked", "kind": "question", "attempt": attempt, "outcome": outcome,
                            "note": f"I could not make a valid plan after one repair attempt ({why}), so I did nothing and "
                                    "am only telling you. Tell me how you want it done, or cancel it.",
                            "notes": [("plan", f"Plan rejected again: {why}", {"rejected": True})]}
                d = self._fail(goal, [], None, f"the plan was invalid ({rej[-1][:200]}); repair it once", outcome)
                d["notes"] = [("plan", f"Plan rejected: {rej[-1][:300]}", {"rejected": True})]
                return d
            return self._fail(goal, [], None, "no usable plan was produced" + (f" ({error})" if error else ""), outcome)
        declined = self._declined_decision(goal, steps, idx, outcome)
        if declined is not None:               # hard facts first: a model judge never sees, let alone overrides, a decline
            return declined
        if phase == "finish":
            return {"status": "done", "kind": "result", "attempt": 0, "outcome": outcome, "progressed": True,
                    "note": "All steps verified.", "sets": {}}
        step = steps[idx]
        claim = self._claim(col, result) if phase == "step" else "step_done"
        if phase == "step":
            if claim in ("waiting", "blocked"):                          # a stop the model asked for is always safe
                return {"status": claim, "wait_kind": "user" if claim == "waiting" else "", "note": note,
                        "kind": "question", "attempt": attempt, "outcome": outcome}
            if claim == "continue" and not error and result is not None:
                return {"status": "active", "note": note, "kind": "checkpoint", "attempt": 0,
                        "next_in_s": COOLDOWN_S, "outcome": outcome}
            if claim == "failed" or error or result is None or outcome != "done":
                return self._fail(goal, steps, idx, note or "the step did not finish", outcome)
        # a step_done / done claim (or a judge / confirm result): only a passed verification advances the plan
        notes_out: list[tuple[str, str, dict]] = []
        if phase == "step":
            ev = list(col.evidence) if col is not None else []
            good = self._valid_evidence(gid, ev)
            if claim == "done" and idx < len(steps) - 1:
                notes_out.append(("progress", "Claimed done before the last step; checking this step first.", {}))
            if not good and step.get("side_effecting"):
                notes_out.append(("verify", "No evidence recorded for a side-effecting step; verifying it myself.",
                                  {"evidence": ev}))
            elif ev and len(good) != len(ev):
                notes_out.append(("verify", "Some evidence numbers do not match any action of this goal; ignored.",
                                  {"evidence": ev, "valid": good}))
        if vres is None and phase in ("verify", "confirm"):               # the judge could not be run: a failed attempt
            return self._fail(goal, steps, idx, error or "the check could not be completed", outcome)
        if vres is None:                                                  # judge / user_confirm start here
            kind = step["verify"]["kind"]
            stamp = _ts(_now())
            if kind == "user_confirm":
                step["awaiting_confirm"] = stamp
                step["confirm_id"] = uuid.uuid4().hex[:12]
                q = step["verify"]["spec"].get("question") or f"Did this work: {step['text']}?"
                return {"status": "waiting", "wait_kind": "user", "kind": "question", "attempt": attempt,
                        "outcome": outcome, "note": q[:400], "notes": notes_out,
                        "data": {"confirm_id": step["confirm_id"], "question": True},
                        "sets": {"plan_json": planner.dump(steps)}}
            step["judge_pending"] = True
            return {"status": "active", "kind": "verify", "attempt": attempt, "next_in_s": COOLDOWN_S,
                    "outcome": outcome, "note": f"Checking step {idx + 1} before counting it done.",
                    "notes": notes_out, "sets": {"plan_json": planner.dump(steps)}}
        notes_out.append(("verify", f"{'Verified' if vres.ok else 'NOT verified'}: {vres.detail}",
                          {"kind": vres.kind, "ok": vres.ok}))
        if not vres.ok:
            d = self._fail(goal, steps, idx, f"verification failed: {vres.detail}", outcome)
            d["notes"] = notes_out + d.get("notes", [])
            return d
        step["status"] = "done"
        step.pop("judge_pending", None)
        step.pop("awaiting_confirm", None)
        step.pop("confirm_id", None)
        nxt = planner.current_index({"plan_step": None}, steps)
        if nxt is None:
            return {"status": "done", "kind": "result", "attempt": 0, "outcome": outcome, "progressed": True,
                    "note": note or "All steps verified.", "notes": notes_out,
                    "sets": {"plan_json": planner.dump(steps), "plan_step": idx}}
        return {"status": "active", "kind": "checkpoint", "attempt": 0, "next_in_s": COOLDOWN_S, "outcome": outcome,
                "note": f"Step {idx + 1} verified: {note or step['text']}", "progressed": True, "notes": notes_out,
                "sets": {"plan_json": planner.dump(steps), "plan_step": nxt}}

    def _checkpoint(self, goal: dict, ep: _Episode, run_id: int, result: Any, error: str, before: dict,
                    lp: dict | None = None) -> None:
        """Note + run end + spent + next_run_at + lease release in ONE transaction, then the status transition."""
        gid = goal["id"]
        self._absorb_taint(ep)
        cur = goals.get(gid)
        d = self._decide_loop(cur, ep, result, error, lp) if lp is not None else self._decide(cur, ep, result, error)
        steps = len(getattr(result, "steps", []) or [])
        after = cur.get("spent") or {}
        tokens = int(after.get("tokens", 0)) - int(before.get("tokens", 0))
        actions = int(after.get("actions", 0)) - int(before.get("actions", 0))
        elapsed = max(0.0, hub_clock.get().monotonic() - ep.started)
        now = _now()
        stamp = _ts(now)
        digest = hashlib.sha256(f"{d['status']}|{d['note']}".encode()).hexdigest()[:16]
        next_at = _ts(now + timedelta(seconds=d["next_in_s"])) if d.get("next_in_s") else None
        conn = memory._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            owner_row = conn.execute("SELECT lease_owner FROM goals WHERE id=?", (gid,)).fetchone()
            mine = owner_row is not None and owner_row["lease_owner"] == self.owner
            conn.execute("UPDATE goal_runs SET ended_at=?, outcome=?, stop_reason=?, steps=?, gpu_s=?, tokens=?, "
                         "actions=?, model=?, phase=? WHERE id=?",
                         (stamp, str(d["outcome"])[:40], str(ep.stopped or getattr(result, "error", "") or "")[:40],
                          steps, round(elapsed, 3), max(0, tokens), max(0, actions),
                          str(getattr(result, "model", "") or "")[:80] or None,
                          lp["phase"] if lp is not None else "work", run_id))
            if mine and d["status"] != "stay":
                conn.execute("INSERT INTO goal_notes (goal_id, ts, kind, text, data_json) VALUES (?,?,?,?,?)",
                             (gid, stamp, d["kind"], d["note"][:goals.MAX_NOTE],
                              json.dumps({"run_id": run_id, "outcome": d["outcome"],
                                          "approval_ids": d.get("approval_ids", []), **(d.get("data") or {})})))
                spent = json.loads(conn.execute("SELECT spent_json FROM goals WHERE id=?", (gid,)).fetchone()[0] or "{}")
                spent["steps"] = int(spent.get("steps", 0)) + steps
                sets = {"spent_json": json.dumps(spent), "last_checkpoint_hash": digest, "updated_at": stamp,
                        "attempt": d.get("attempt", int(cur.get("attempt") or 0))}
                if next_at:
                    sets["next_run_at"] = next_at
                    sets["backoff_until"] = next_at if (d["kind"] == "error" or d.get("backoff")) else None
                sets.update(d.get("sets") or {})
                if d.get("escalate"):
                    sets["escalated_at"] = stamp
                for kind, text, data in d.get("notes") or []:
                    conn.execute("INSERT INTO goal_notes (goal_id, ts, kind, text, data_json) VALUES (?,?,?,?,?)",
                                 (gid, stamp, kind, text[:goals.MAX_NOTE], json.dumps(data)))
                conn.execute(f"UPDATE goals SET {', '.join(f'{k}=?' for k in sets)} WHERE id=?", (*sets.values(), gid))
            self._chaos("checkpoint")
            conn.commit()
        except BaseException:
            conn.rollback()       # a crash here leaves the previous checkpoint as the resume point
            raise
        finally:
            conn.close()
        if not mine:
            return                # we lost the lease: whoever has it owns the goal now
        self._apply_status(gid, cur, d)
        if lp is not None and d["status"] != "stay" and d.get("outcome") not in ("preempted", "cancelled"):
            self._note_progress(gid, digest, bool(d.get("progressed")))

    def _apply_status(self, gid: str, cur: dict, d: dict) -> None:
        status = d["status"]
        try:
            if status == "stay":
                goals.release_lease(gid, self.owner)
                return
            if status == "active":
                goals.release_lease(gid, self.owner)
                return
            g = goals.transition(gid, status, wait_kind=d.get("wait_kind", "") if status == "waiting" else "",
                                 actor="system", reason=d["note"][:200])
            if status == "done":
                self._nudge(g, f"Finished: {g['title']}", d["note"])
            elif status == "waiting" and d.get("wait_kind") == "user":
                self._nudge(g, f"'{g['title']}' needs you", d["note"], "info")
            elif status == "blocked":
                self._nudge(g, f"'{g['title']}' is stuck", d["note"], "warn")
            elif status == "failed":
                self._nudge(g, f"'{g['title']}' failed", d["note"], "warn")
        except goals.GoalError:
            log.info("goal %s moved while its checkpoint was applied", gid, exc_info=True)
            goals.release_lease(gid, self.owner)

    # ------------------------------------------------------------------------------------------ parked approvals
    async def _service_approvals(self) -> int:
        """Goals parked on approvals: dispatch a human-approved call, or wake the goal when its asks are all dead."""
        ran = 0
        try:
            waiting = [g for g in goals.list_goals("waiting", 200) if g["wait_kind"] == "approval"]
        except Exception:  # noqa: BLE001
            log.exception("could not list parked goals")
            return 0
        for g in waiting:
            if killswitch.is_paused():
                break
            rows = [a for a in approvals.list_approvals(None, 500) if a.get("goal_id") == g["id"]
                    and a["mode"] == "park"]
            if any(a["status"] == "pending" for a in rows):
                continue
            ready = [a for a in rows if a["status"] == "approved"]
            if ready:
                if await self._run_approved(g["id"], ready[0]):
                    ran += 1
                continue
            self._wake_after_approval(g, rows)
        return ran

    def _wake_after_approval(self, g: dict, rows: list[dict]) -> None:
        last = rows[0] if rows else None
        if last is not None and last["status"] == "denied":
            text = f"You declined {last.get('summary') or last['tool']}; do not ask for it again."
        elif last is not None and last["status"] == "consumed":
            return
        else:
            text = "The approval request lapsed; ask again only if it is still needed."
        try:
            goals.add_note(g["id"], "user" if last and last["status"] == "denied" else "progress", text)
            goals.transition(g["id"], "active", actor="system", reason="approval resolved",
                             next_run_at=_ts(_now() + timedelta(seconds=COOLDOWN_S)))
        except goals.GoalError:
            log.exception("could not wake goal %s after its approval", g["id"])

    async def _run_approved(self, gid: str, appr: dict) -> bool:
        """The owner approved a parked call. Re-check everything, consume the approval, journal and dispatch it.
        Nothing here approves; a stale/changed/tainted ask is refused by ``approvals.consume`` and asked again."""
        if killswitch.is_paused():
            return False
        goal = goals.get(gid)
        try:
            goals.add_note(gid, "progress", f"Running the action you approved: {appr.get('summary') or appr['tool']}")
            goals.transition(gid, "active", actor="system", reason="approved",
                             next_run_at=_ts(_now() + timedelta(seconds=COOLDOWN_S)))
        except goals.GoalError:
            return False
        if not goals.claim_lease(gid, self.owner):
            return False

        async def body(ep: _Episode) -> None:
            await self._dispatch_approved(goal, appr, ep)

        await self._guarded(gid, body)
        goals.release_lease(gid, self.owner)
        return True

    async def _dispatch_approved(self, goal: dict, appr: dict, ep: _Episode) -> None:
        from hub.agent import risk as risk_gate
        from hub.autonomy import gate as agate
        from hub.tools import registry
        gid, tool, args, device = goal["id"], appr["tool"], dict(appr["args"] or {}), appr.get("device")
        taint = goal["taint"] if goal["taint"] in ("none", "low", "strict") else "strict"
        try:
            call = agate.build_call(tool, args, device)
            decision = agate.decide(call, agate.GateContext(attended=False, initiator="goal", taint=taint, goal_id=gid),
                                    agate.state_from_settings())
            if decision.verdict is agate.Verdict.DENY:                   # paused, breaker, fallback, home_security...
                goals.add_note(gid, "error", f"Not run: {decision.reason}")
                return
            row = approvals.consume(appr["id"], tool=tool, args=args, device=device, attended=False, taint=taint)
        except approvals.Refused as e:
            goals.add_note(gid, "progress", f"The approved action was not run ({e}); it will be asked again.")
            return
        except Exception as e:  # noqa: BLE001 - cannot verify: do not run
            log.exception("approved dispatch refused for goal %s", gid)
            goals.add_note(gid, "error", f"The approved action was not run ({type(e).__name__}).")
            return
        call_d = {"tool": tool, "args": args, "device": device, "domain": call.domain, "risk": call.risk,
                  "always_confirm": call.always_confirm}
        jc = {"initiator": "goal", "attended": False, "goal_id": gid, "rule_id": appr.get("rule_id"),
              "taint": taint, "approval_id": row["id"], "task_id": f"exec-{row['id'][:8]}"}
        used = [False]

        async def once(request: dict) -> bool:        # the approval was already consumed; answer the registry once
            if used[0] or request.get("tool") != tool:
                return False
            used[0] = True
            return True

        async def run() -> str:
            tok = risk_gate.set_call_context(risk_gate.CallContext(args))
            try:
                return await asyncio.wait_for(registry.async_dispatch(tool, args, None, None, confirmer=once), 45.0)
            finally:
                risk_gate.reset_call_context(tok)

        budget_tok = budgets._goal_var.set(gid)
        try:
            async with self.lane.background(f"goal:{gid}:approved", heavy=False) as ticket:
                ep.ticket = ticket
                raw = await journal.dispatch(call_d, jc, run)
        except journal.JournalError as e:
            goals.add_note(gid, "error", f"The approved action was not run: {e}")
            return
        except asyncio.CancelledError:
            if ep.stopped is None:
                raise
            return                                     # journal.dispatch already marked it unknown
        except Exception as e:  # noqa: BLE001
            goals.add_note(gid, "error", f"The approved action failed: {type(e).__name__}: {e}"[:400])
            return
        finally:
            budgets._goal_var.reset(budget_tok)
        try:
            ok = bool(json.loads(raw).get("ok", True)) if isinstance(raw, str) else True
        except (json.JSONDecodeError, AttributeError):
            ok = False
        goals.add_note(gid, "side_effect", f"Ran {appr.get('summary') or tool} ({'ok' if ok else 'failed'}). "
                       "It is already done; do not repeat it.", {"approval_id": row["id"], "ok": ok})


# ---------------------------------------------------------------------------------------------- component

def _enabled(rt: Any) -> bool:
    flag = getattr(rt, "run_executor", None)
    if flag is not None:
        return bool(flag)
    if os.environ.get(ENV_ENABLE, "0") == "1":
        return True
    try:  # R-W3: the admin-only Settings flag (default off); a settings read failure means off
        from hub import settings
        return bool(settings.get("autonomy_executor_enabled"))
    except Exception:  # noqa: BLE001
        log.warning("autonomy_executor_enabled unreadable; executor stays off", exc_info=True)
        return False


def _loop_enabled(rt: Any) -> bool:
    flag = getattr(rt, "goal_loop", None)
    if flag is not None:
        return bool(flag)
    return os.environ.get(ENV_LOOP, "1") != "0"


def _start(rt: Any) -> None:
    loop = _loop_enabled(rt)
    ex = Executor(lane=getattr(rt, "lane", None), loop=loop)
    rt.executor = ex
    if loop:
        from hub.tools import goal_tools
        goal_tools.register()
    ex.resume()
    if _enabled(rt):
        ex.start()


async def _stop(rt: Any) -> None:
    ex = getattr(rt, "executor", None)
    if ex is not None:
        await ex.stop()
        if ex.loop:
            from hub.tools import goal_tools
            goal_tools.unregister()
        rt.executor = None


COMPONENT = {"name": "executor", "start": _start, "stop": _stop}
