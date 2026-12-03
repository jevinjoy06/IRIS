"""Run a scene: each step goes through the normal tool gate, stop on the first failure, return a short summary.

* Attended (a WebSocket or a confirmer can ask the owner): steps are dispatched exactly like typed requests, so a
  risky step still shows its confirmation card (an AV2 grant, when one exists, applies as usual).
* Unattended (no ws and no confirmer: a timer, a trigger, a background lane): FAIL CLOSED. Only the read-only
  allowlist (``risk.READ_ONLY_TOOLS`` plus ``risk.UNATTENDED_SAFE``) may run; the first other step stops the scene
  and nothing risky is attempted.
Only ok / error notes come back, never the raw output of a step (step output can be third-party text).
"""
from __future__ import annotations

import json
import logging
from typing import Any, Awaitable, Callable

from hub.agent import risk, taint
from hub.scenes import store

log = logging.getLogger("iris.scenes")

Dispatch = Callable[..., Awaitable[str]]


def unattended_allowed(tool: str) -> bool:
    return risk.in_read_only_set(tool) or tool in risk.UNATTENDED_SAFE


def _step_ok(res: Any) -> tuple[bool, str]:
    if not isinstance(res, dict):
        return False, "no result"
    if res.get("ok") is False or res.get("error"):
        return False, str(res.get("error") or "failed")[:200]
    return True, ""


async def run_scene(name: object, *, ws: Any = None, confirmer: Any = None, device: str | None = None,
                    unattended: bool | None = None, dispatch: Dispatch | None = None) -> dict:
    """Run the ACTIVE scene ``name``. ``unattended`` defaults to "no ws and no confirmer"."""
    scene = store.get(name)
    if scene is None:
        return {"ok": False, "error": f"no scene called {str(name)[:40]!r}"}
    if scene["status"] != "active":
        return {"ok": False, "error": f"scene {scene['name']!r} is still a draft; approve it in the Scenes view first"}
    return await run_steps(scene, ws=ws, confirmer=confirmer, device=device, unattended=unattended,
                           dispatch=dispatch, on_ran=lambda ok: store.mark_ran(scene["name"], ok=ok))


async def run_steps(scene: dict, *, ws: Any = None, confirmer: Any = None, device: str | None = None,
                    unattended: bool | None = None, dispatch: Dispatch | None = None,
                    on_ran: Callable[[bool], Any] | None = None) -> dict:
    """The step loop shared by scenes and owner skills (hub/skills/runner.py): ``scene`` is
    ``{name, title, steps:[{tool,args}]}``. ``on_ran(ok)`` is called with False before the first step (failure is
    the default) and with True after the last one."""
    if unattended is None:
        unattended = ws is None and confirmer is None
    if dispatch is None:
        from hub.tools import registry
        dispatch = registry.async_dispatch
    if on_ran:
        on_ran(False)
    done: list[dict] = []
    for i, st in enumerate(scene["steps"], 1):
        tool, args = st["tool"], st["args"]
        if unattended and not unattended_allowed(tool):
            done.append({"step": i, "tool": tool, "ok": False,
                         "note": "refused: nobody is here to confirm, so unattended scenes may only read"})
            return _summary(scene, done, completed=False)
        try:
            raw = await dispatch(tool, dict(args), ws, device, confirmer=confirmer)
            res = json.loads(raw) if isinstance(raw, str) else raw
        except Exception as e:  # noqa: BLE001 - one bad step stops the scene, never the hub
            log.warning("scene %s step %d (%s) raised %s", scene["name"], i, tool, type(e).__name__)
            res = {"ok": False, "error": f"{type(e).__name__}"}
        ok, note = _step_ok(res)
        done.append({"step": i, "tool": tool, "ok": ok, **({"note": note} if note else {})})
        if not ok:
            return _marked(_summary(scene, done, completed=False), res)
    if on_ran:
        on_ran(True)
    return _summary(scene, done, completed=True)


def _marked(summary: dict, failed: Any) -> dict:
    """The summary quotes the failed step's error text: it keeps that result's mark, so outside text cannot be
    washed through a scene. (A successful step's output never comes back.)"""
    if not (isinstance(failed, dict) and failed.get("untrusted") is True):
        return summary
    return {**summary, "untrusted": True, "untrusted_source": taint.normalize_source(failed.get("untrusted_source"))}


def _summary(scene: dict, done: list[dict], *, completed: bool) -> dict:
    ran = sum(1 for d in done if d["ok"])
    total = len(scene["steps"])
    text = (f"Ran {scene['title']}: all {total} steps done." if completed else
            f"Stopped {scene['title']} at step {len(done)} of {total}: {done[-1].get('note', 'failed')}")
    return {"ok": completed, "scene": scene["name"], "steps": done, "completed": ran, "total": total,
            "summary": text, **({} if completed else {"error": text})}
