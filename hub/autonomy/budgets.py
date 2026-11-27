"""R06: budgets, the global daily ledger and model token usage (design 5.5).

Two layers, both checked *before* each episode / model call / side-effecting call and charged *after* it, so a
budget can be overrun by at most the one call that was in flight when it ran out (invariant I6):

* per goal: ``goals.budget_status`` (keys ``max_tokens``, ``max_actions``, ``max_episode_s`` + the built ones);
* global per local day: ``budget_ledger`` rows keyed (day, scope, scope_id), compared against the ``bg_*_per_day``
  settings. Day = the local calendar date from ``hub.clock``, so it rolls at local midnight (a DST day is 23/25 h).

``install()`` hooks ``models.on_call_complete`` so background model calls are charged automatically.
"""
from __future__ import annotations

import contextvars
import logging
import math
import sqlite3
from datetime import datetime
from typing import Any

from hub import clock as hub_clock
from hub import memory, settings
from hub.autonomy import goals

log = logging.getLogger(__name__)

SCOPE_GLOBAL = "global"
SCOPE_GOAL = "goal"
_FIELDS = ("episodes", "gpu_s", "tokens", "actions", "wall_s")
# ledger field -> (setting holding its daily cap, exhausted key reported)
_CAPS = {"episodes": "bg_episodes_per_day", "gpu_s": "bg_gpu_s_per_day",
         "tokens": "bg_tokens_per_day", "actions": "bg_actions_per_day"}

_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS budget_ledger (
        day TEXT NOT NULL, scope TEXT NOT NULL, scope_id TEXT NOT NULL DEFAULT '',
        episodes INTEGER NOT NULL DEFAULT 0, gpu_s REAL NOT NULL DEFAULT 0, tokens INTEGER NOT NULL DEFAULT 0,
        actions INTEGER NOT NULL DEFAULT 0, wall_s REAL NOT NULL DEFAULT 0, PRIMARY KEY (day, scope, scope_id))""",
)


def init_tables(conn: sqlite3.Connection) -> None:
    for stmt in _SCHEMA:
        conn.execute(stmt)


def _conn() -> sqlite3.Connection:
    conn = memory._connect()
    init_tables(conn)
    return conn


def today(now: datetime | None = None) -> str:
    """Local calendar date (ISO) under the clock seam; the ledger rolls over at local midnight."""
    local = now.astimezone(hub_clock.get().local_now().tzinfo) if now else hub_clock.get().local_now()
    return local.date().isoformat()


def charge(scope: str = SCOPE_GLOBAL, scope_id: str = "", *, episodes: int = 0, gpu_s: float = 0.0,
           tokens: int = 0, actions: int = 0, wall_s: float = 0.0, day: str | None = None) -> dict:
    """Atomically add to today's ledger row (created on first use). Negative amounts are refused."""
    inc = {"episodes": episodes, "gpu_s": gpu_s, "tokens": tokens, "actions": actions, "wall_s": wall_s}
    if any(isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) or v < 0
           for v in inc.values()):
        raise ValueError("ledger charges must be finite non-negative numbers")
    day = day or today()
    conn = _conn()
    try:
        conn.execute("INSERT OR IGNORE INTO budget_ledger (day, scope, scope_id) VALUES (?,?,?)", (day, scope, scope_id))
        conn.execute("UPDATE budget_ledger SET episodes = episodes + ?, gpu_s = gpu_s + ?, tokens = tokens + ?, "
                     "actions = actions + ?, wall_s = wall_s + ? WHERE day = ? AND scope = ? AND scope_id = ?",
                     (int(episodes), float(gpu_s), int(tokens), int(actions), float(wall_s), day, scope, scope_id))
        conn.commit()
    finally:
        conn.close()
    return usage(scope, scope_id, day=day)


def usage(scope: str = SCOPE_GLOBAL, scope_id: str = "", *, day: str | None = None) -> dict:
    day = day or today()
    conn = _conn()
    try:
        r = conn.execute("SELECT episodes, gpu_s, tokens, actions, wall_s FROM budget_ledger "
                         "WHERE day = ? AND scope = ? AND scope_id = ?", (day, scope, scope_id)).fetchone()
    finally:
        conn.close()
    return {k: (r[k] if r else 0) for k in _FIELDS}


def check_global(day: str | None = None) -> dict:
    """``{exhausted: [setting names], remaining: {...}}`` for today's global background ledger."""
    used, conf = usage(day=day), settings.get_all()
    rem = {k: conf[name] - used[k] for k, name in _CAPS.items()}
    return {"exhausted": [_CAPS[k] for k, v in rem.items() if v <= 0], "remaining": rem}


def can_start_episode(goal: dict | None = None, *, now: datetime | None = None) -> tuple[bool, list[str]]:
    """Gate for the executor before an episode / a model call: ``(ok, exhausted_keys)``. Fail closed."""
    exhausted = list(check_global()["exhausted"])
    if goal is not None:
        try:
            n_today = goals.episodes_today(goal["id"], now)
            exhausted += goals.budget_status(goal, now, episodes_today=n_today)["exhausted"]
        except Exception:  # unknown state must not buy extra spend
            exhausted.append("budget_unreadable")
    return (not exhausted, exhausted)


def record_call(goal_id: str | None, *, tokens: int = 0, gpu_s: float = 0.0, actions: int = 0,
                episodes: int = 0, background: bool = True) -> None:
    """Charge one finished call to the goal (if any) and, for background work, to the global ledger."""
    try:
        tokens, actions, episodes = int(tokens), int(actions), int(episodes)
        gpu_s = float(gpu_s)
    except (TypeError, ValueError, OverflowError):
        tokens = actions = episodes = 0
        gpu_s = 0.0
    if not math.isfinite(gpu_s):
        gpu_s = 0.0
    if goal_id:
        try:
            goals.spend(goal_id, tokens=tokens, gpu_s=gpu_s, actions=actions, episodes=episodes)
        except goals.GoalError as e:  # never crash the runner over bad accounting
            log.warning("budget charge rejected for goal %s: %s", goal_id, e)
    if background:
        charge(episodes=episodes, gpu_s=gpu_s, tokens=tokens, actions=actions)


def episode_over(started_monotonic: float, goal: dict) -> bool:
    """True once the current episode has used its ``max_episode_s`` wall budget."""
    cap = {**goals.DEFAULT_BUDGET, **(goal.get("budget") or {})}["max_episode_s"]
    return hub_clock.get().monotonic() - started_monotonic >= cap


def total_tokens(usage_dict: "dict | None") -> int:
    if not usage_dict:
        return 0
    try:
        return max(0, int(usage_dict.get("prompt_tokens") or 0)) + max(0, int(usage_dict.get("completion_tokens") or 0))
    except (TypeError, ValueError):
        return 0


# The goal an episode is running for, bound in the EPISODE'S OWN context (the executor sets it inside its task).
# A process-global would charge a foreground user turn that happens to overlap an episode to the background ledger.
_goal_var: contextvars.ContextVar["str | None"] = contextvars.ContextVar("budget_goal", default=None)
EST_TOKENS_PER_S = 20   # rough local-model rate, used only when a call reports no usage (failed/timed-out)


def _unattended_scope() -> bool:
    from hub.autonomy import lane
    return lane.current_ticket.get() is not None


def charge_action() -> None:
    """One side-effecting call dispatched by background work (called from ``journal.begin``)."""
    goal = _goal_var.get()
    if goal is None and not _unattended_scope():
        return                                          # a foreground/attended call is not metered here
    try:
        record_call(goal, actions=1, background=True)
    except Exception:  # noqa: BLE001 - accounting must never block the call it counts
        log.exception("could not charge an action")


SCOPE_NOTIFY = "notifications"


def charge_notification() -> None:
    """One notification (toast / timer) fired by background work. Counted apart from ``actions`` so a notification cap
    can be applied at the gate (``proactive_interrupts_per_day``, the documented speech + toast budget)."""
    try:
        charge(SCOPE_NOTIFY, "", actions=1)
    except Exception:  # noqa: BLE001 - accounting must never block the call it counts
        log.exception("could not charge a notification")


def gate_budget(call: Any, ctx: Any) -> "str | None":
    """The gate's ``budget`` provider (step 9 of ``gate.decide``): a reason when an UNATTENDED would-be ALLOW would
    exceed today's cap, else None. ``bg_actions_per_day`` bounds every side-effecting call; notify-class calls also
    obey the notification cap. Looking (observe) is free. A user-attended call is never metered. Any failure to read the
    ledger raises, which the gate turns into a DENY (fail closed): the caller degrades it to the digest."""
    if getattr(ctx, "user_attended", False):
        return None
    dom = getattr(call, "domain", "")
    if dom == "observe":
        return None
    conf = settings.get_all()
    if dom == "notify":
        used, cap = usage(SCOPE_NOTIFY)["actions"], int(conf["proactive_interrupts_per_day"])
        if used >= cap:
            return f"daily notification budget spent ({used}/{cap})"
    used, cap = usage()["actions"], int(conf["bg_actions_per_day"])
    if used >= cap:
        return f"daily action budget spent ({used}/{cap})"
    return None


class CallMeter:
    """Charges model calls made in a background context: under a lane ticket (scheduler, proactive, triggers,
    executor) and/or with a goal bound in this context. ``install()`` registers it with ``models``.

    A foreground turn runs in its own context (no ticket, no bound goal) and is never charged, even while an
    episode is bound elsewhere. A ticket without a goal is charged to the global ledger only. A call that reports
    no ``usage`` (failed, timed out) is charged an estimate from its duration so caps still bound it.
    """

    def __init__(self) -> None:
        self.background = True

    @property
    def current_goal(self) -> "str | None":
        return _goal_var.get()

    @current_goal.setter
    def current_goal(self, goal_id: "str | None") -> None:
        _goal_var.set(goal_id)

    def __call__(self, role: str, model: str, seconds: float, ok: bool, usage: dict | None = None) -> None:
        goal = _goal_var.get()
        if goal is None and not _unattended_scope():
            return
        try:
            secs = max(0.0, float(seconds))
        except (TypeError, ValueError):
            secs = 0.0
        if not math.isfinite(secs):
            secs = 0.0
        tokens = total_tokens(usage)
        if tokens == 0 and not usage:
            tokens = int(secs * EST_TOKENS_PER_S)
        record_call(goal, tokens=tokens, gpu_s=secs, background=self.background)


meter = CallMeter()


def install() -> None:
    from hub import models
    from hub.autonomy import gate
    models.on_call_complete(meter)
    gate.register_provider("budget", gate_budget)


def uninstall() -> None:
    from hub import models
    from hub.autonomy import gate
    models.remove_call_listener(meter)
    if gate._providers.get("budget") is gate_budget:
        gate.register_provider("budget", None)


def _start(rt: Any) -> None:
    install()


def _stop(rt: Any) -> None:
    uninstall()


COMPONENT = {"name": "budgets", "init_tables": init_tables, "start": _start, "stop": _stop}
