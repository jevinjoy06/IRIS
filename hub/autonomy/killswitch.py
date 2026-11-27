"""Autonomy kill switch (design section 13.3, invariant I5).

Paused when the ``autonomy_paused`` setting is true OR the environment has ``IRIS_AUTONOMY=0``. Pausing:
  * writes the setting and an audit row, publishes ``{"paused": bool}`` on the ``autonomy`` event topic;
  * runs ``on_pause`` callbacks (goals and triggers register theirs later; a failing callback never blocks the rest);
  * makes the proactive engine refuse autonomous ``act`` runs (the decision is logged ``failed: AutonomyPaused``,
    never ``started``) while still delivering cards and notifications.

``resume()`` clears the setting; it cannot override ``IRIS_AUTONOMY=0`` (status then says ``by_env``).
Component name ``killswitch`` (start wraps the runtime's task starter, stop restores it).
"""
from __future__ import annotations

import asyncio
import inspect
import logging
import os
from typing import Any, Callable

from hub import events, settings
from hub.autonomy import audit

log = logging.getLogger("iris.autonomy.killswitch")

ENV = "IRIS_AUTONOMY"
_pause_cbs: list[Callable[[], Any]] = []
_resume_cbs: list[Callable[[], Any]] = []


class AutonomyPaused(RuntimeError):
    """Raised where autonomous work would start while paused."""


def env_disabled() -> bool:
    return os.environ.get(ENV, "").strip().lower() in ("0", "false", "off", "no")


def is_paused() -> bool:
    """Fail closed: if the setting cannot be read, treat autonomy as paused."""
    if env_disabled():
        return True
    try:
        return bool(settings.get("autonomy_paused"))
    except Exception:  # noqa: BLE001
        log.exception("could not read autonomy_paused; treating autonomy as paused")
        return True


def status() -> dict:
    by_setting = bool(settings.get("autonomy_paused"))
    return {"paused": by_setting or env_disabled(), "by_setting": by_setting, "by_env": env_disabled()}


def on_pause(fn: Callable[[], Any]) -> Callable[[], Any]:
    _pause_cbs.append(fn)
    return fn


def on_resume(fn: Callable[[], Any]) -> Callable[[], Any]:
    _resume_cbs.append(fn)
    return fn


def remove_callback(fn: Callable[[], Any]) -> None:
    for lst in (_pause_cbs, _resume_cbs):
        if fn in lst:
            lst.remove(fn)


def _fire(cbs: list[Callable[[], Any]]) -> None:
    for fn in list(cbs):
        try:
            res = fn()
            if inspect.isawaitable(res):
                try:
                    asyncio.get_running_loop().create_task(res)
                except RuntimeError:  # no loop (CLI): a coroutine callback cannot run; do not leak a warning
                    res.close()
        except Exception:  # noqa: BLE001 - one bad callback must not block the others
            log.exception("autonomy kill-switch callback failed")


def _set(paused: bool, actor: str, reason: str, source: str) -> dict:
    was = is_paused()
    settings.update({"autonomy_paused": paused})
    audit.record(actor, "autonomy_pause" if paused else "autonomy_resume", "autonomy", "global", source=source,
                 detail={"reason": reason, "env_override": env_disabled()})
    now = status()
    events.publish("autonomy", {"paused": now["paused"], "by_env": now["by_env"], "reason": reason})
    if paused and not was:
        try:                      # a plan-then-approve pre-approval never survives the kill switch
            from hub.autonomy import plans
            plans.cancel_all("paused")
        except Exception:  # noqa: BLE001 - the pause itself stands; plans also die with their task / TTL
            log.exception("could not cancel live plans on pause")
        _fire(_pause_cbs)
    elif not paused and was and not now["paused"]:
        _fire(_resume_cbs)
    return now


def pause(actor: str = "user", reason: str = "", source: str = "api") -> dict:
    return _set(True, actor, reason, source)


def resume(actor: str = "user", reason: str = "", source: str = "api") -> dict:
    return _set(False, actor, reason, source)


def guard() -> None:
    """Raise ``AutonomyPaused`` when paused (call before starting autonomous work)."""
    if is_paused():
        raise AutonomyPaused("autonomy paused")


# ------------------------------------------------------------------------------------------ component

def _install_guard(rt: Any) -> None:
    eng = getattr(getattr(rt, "proactive", None), "engine", None)
    if eng is None or getattr(eng, "_ks_orig_run_task", None) is not None:
        return
    orig = eng._run_task

    async def guarded(goal: str, **kw: Any) -> Any:
        if kw.get("autonomous") and is_paused():
            try:
                audit.record("iris", "act_blocked", "task", "", initiator="iris", source=str(kw.get("source", "")),
                             decision="DENY", detail={"reason": "autonomy paused", "goal": goal[:200]})
            except Exception:  # noqa: BLE001 - the audit write must not turn a refusal into a start
                log.exception("audit write failed while refusing an autonomous run")
            raise AutonomyPaused("autonomy paused")
        return await orig(goal, **kw)

    eng._ks_orig_run_task = orig
    eng._run_task = guarded


def _remove_guard(rt: Any) -> None:
    eng = getattr(getattr(rt, "proactive", None), "engine", None)
    orig = getattr(eng, "_ks_orig_run_task", None)
    if eng is not None and orig is not None:
        eng._run_task = orig
        eng._ks_orig_run_task = None


COMPONENT = {"name": "killswitch", "init_tables": audit.init_tables, "start": _install_guard, "stop": _remove_guard}
