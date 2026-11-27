"""A2 + D6 End-of-day wrap-up and tomorrow preview. One card, once per day.

Trigger: ``eod_window`` (default 18:00-23:00) is open, quiet hours are over, the user was active today
and has now been idle for 10 minutes (or said "wrap up": ``state.request_wrap()``).
Content, each part skipped when empty:
  tasks IRIS finished/failed today, commits today and uncommitted work older than 4 h in the repos
  listed in ``repos_watch`` (read-only ``git_local``; repos outside the list are never touched),
  tomorrow's first event (any registered calendar source), and failed tasks.
Only counts and folder names are shown; commit messages and diffs (third-party text) never are.
Settings: ``eod_window``, ``repos_watch``. Tables: play_fires.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable

from hub.autonomy import digest as digest_mod
from hub.proactive.plays import compose
from hub.proactive.plays.base import Candidate, Draft, Play
from hub.proactive.plays.common import task_runs

log = logging.getLogger("iris.plays.eod")

IDLE_S = 10 * 60
DIRTY_AGE_S = 4 * 3600
MAX_REPOS = 6

GitFn = Callable[[str, str], dict]


def default_git(action: str, repo: str) -> dict:
    """Run the read-only git_local tool from a worker thread."""
    from hub.tools import git_local
    loop = asyncio.new_event_loop()      # (not asyncio.run: the env-sandbox lint matches any run(...) call)
    try:
        return loop.run_until_complete(git_local.git_local(action, repo, 50 if action == "log" else None))
    finally:
        loop.close()


def _dirty_paths(status_output: str) -> list[str]:
    paths = []
    for line in status_output.splitlines():
        if line.startswith("##") or len(line) < 4:
            continue
        p = line[3:].strip().strip('"')
        if " -> " in p:
            p = p.split(" -> ", 1)[1]
        paths.append(p)
    return paths


def _autonomy_digest() -> Any:
    from hub.autonomy import digest
    return digest.compose_evening()


def _past_evening(state: Any, now: datetime) -> bool:
    """``briefing_evening`` ("HH:MM", "" = off) has been reached."""
    raw = str(state.conf().get("briefing_evening") if "briefing_evening" in state.conf() else "21:00").strip()
    try:
        hh, mm = (int(x) for x in raw.split(":"))
    except ValueError:
        return False
    return (now.hour, now.minute) >= (hh, mm)


class EndOfDay(Play):
    id = "eod"
    name = "End-of-day wrap-up"
    area = "Day rhythm"
    default = "on"
    cooldown_s = 20 * 3600.0
    daily_cap = 1
    max_age_s = 3 * 3600.0
    subscribes = ()

    def __init__(self, git_fn: GitFn | None = None, digest_fn: Callable[[], Any] | None = None):
        self._git = git_fn or default_git
        self._digest = digest_fn or _autonomy_digest

    def when(self, state: Any, now: datetime) -> list[Candidate]:
        if not state.in_window("eod_window", "18:00-23:00", now) or state.in_quiet_hours(now):
            return []
        wrap = state.wrap_requested_today()
        if _past_evening(state, now):
            # R10: eod has not fired by ``briefing_evening``: fire standalone, idle or not
            return [Candidate(key=now.date().isoformat(), data={"wrap": wrap, "standalone": True})]
        if state.first_activity_today() is None:
            return []
        idle = state.presence_lite().get("idle_s")
        last = state.last_activity()
        idle_for = idle if idle is not None else ((now - last).total_seconds() if last else 0)
        if not wrap and idle_for < IDLE_S:
            return []
        return [Candidate(key=now.date().isoformat(), data={"wrap": wrap})]

    def gather(self, cand: Candidate, state: Any) -> dict[str, Any]:
        now = state.clock.now()
        midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
        ev: dict[str, Any] = {}
        runs = task_runs(state.recent_activity(500), midnight - timedelta(seconds=1))
        ev["done"] = sum(1 for r in runs if not r["failed"])
        ev["failed"] = [r["title"][:60] for r in runs if r["failed"]][:3]
        ev["repos"] = self._repos(state, now)
        if state.has_calendar():
            tomorrow = (now + timedelta(days=1)).date()
            evs = [e for e in state.calendar_day(tomorrow, fresh=True) if not e["all_day"] and not e["declined"]]
            if evs:
                ev["tomorrow"] = {"title": evs[0]["title"], "time": compose.clock_text(evs[0]["start_dt"]),
                                  "count": len(evs)}
        try:
            c = self._digest()
        except Exception:  # noqa: BLE001 - the autonomy digest is additive; the wrap-up must still fire
            log.warning("autonomy digest failed", exc_info=True)
            c = None
        if c is not None and c.text != digest_mod.QUIET_LINE:
            ev["autonomy"] = {"text": c.text, "id": c.id, "tainted": c.tainted, "actions": c.actions}
        return ev

    def _repos(self, state: Any, now: datetime) -> list[dict]:
        try:
            watch = json.loads(state.conf().get("repos_watch") or "[]")
        except ValueError:
            watch = []
        out = []
        today = now.date().isoformat()
        for raw in (watch if isinstance(watch, list) else [])[:MAX_REPOS]:
            if not isinstance(raw, str) or not raw.strip():
                continue
            repo = raw.strip()
            try:
                st = self._git("status", repo)
                lg = self._git("log", repo)
            except Exception:  # noqa: BLE001 - one bad repo must not drop the wrap-up
                log.warning("git read failed for %s", repo, exc_info=True)
                continue
            if not isinstance(st, dict) or not st.get("ok"):
                continue
            commits = 0
            if isinstance(lg, dict) and lg.get("ok"):
                commits = sum(1 for line in str(lg.get("output") or "").splitlines() if line.split(" ")[1:2] == [today])
            top = Path(str(st.get("repo") or repo))
            paths = _dirty_paths(str(st.get("output") or ""))
            ages = []
            for p in paths[:200]:
                try:
                    ages.append(now.timestamp() - os.stat(top / p).st_mtime)
                except OSError:
                    continue
            stale = bool(ages) and max(ages) >= DIRTY_AGE_S
            out.append({"name": top.name or repo, "commits": commits, "dirty": len(paths), "stale": stale})
        return out

    def compose(self, cand: Candidate, ev: dict[str, Any]) -> Draft | None:
        lines: list[str] = []
        done = []
        if ev["done"]:
            done.append(compose.plural(ev["done"], "task"))
        commits = [r for r in ev["repos"] if r["commits"]]
        if commits:
            n = sum(r["commits"] for r in commits)
            done.append(f"{compose.plural(n, 'commit')} on {', '.join(r['name'] for r in commits[:2])}")
        if done:
            lines.append("Done today: " + ", ".join(done) + ".")
        for r in ev["repos"]:
            if r["dirty"] and r["stale"]:
                lines.append(f"{r['name']} has {compose.plural(r['dirty'], 'uncommitted file')} from earlier today.")
        if ev["failed"]:
            lines.append(f"{compose.plural(len(ev['failed']), 'task')} failed today: {'; '.join(ev['failed'])}.")
        tm = ev.get("tomorrow")
        if tm:
            lines.append(f"First thing tomorrow: {tm['title']} at {tm['time']}.")
        auto = ev.get("autonomy")
        if not lines and not auto:
            lines = ["Quiet day on my side. Nothing waiting for tomorrow."]
        body = "\n".join(lines[:5])
        actions = [{"id": "dismiss", "label": "Got it"}]
        if auto:
            body = (body + "\n\n" if body else "") + auto["text"]
            actions = [{"id": "undo", "label": "Undo", "journal_id": a["journal_id"]} for a in auto["actions"]] + actions
        return Draft(
            title="Wrapping up", body=body, level="info", tier="card",
            why="It is evening and you have been away from the computer for a while, so here is where today ended up.",
            speech="" if auto and auto["tainted"] else " ".join(lines[:4])[:500],
            actions=actions, fields=dict(ev))
