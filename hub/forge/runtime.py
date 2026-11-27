"""Tool Forge runtime wiring (SA-F4 resolution): the ONE place that opens the product store and binds it everywhere.

Everything here is INERT unless ``hub.forge.enabled()`` (Labs ``tool_forge`` on AND ``forge_enabled`` AND not killed):
importing this module creates no file, opens no database and imports no store. ``ensure()`` is idempotent and is called

  * at hub startup (``hub.server`` lifespan -> ``startup()``) when the forge is enabled then, and
  * lazily at first use (the REST ``_live`` dependency, the model tools' entry guard, the proposer tick) when Labs or the
    forge is switched on at runtime.

One factory (``new_store`` / ``new_lifecycle``) is used by the REST routes, the CLI (via ``api.get_store`` /
``api.get_lifecycle``), the model-facing tools and the broker, so they share ONE store, ONE lifecycle and ONE classifier
(built from the agent risk registry). ``ensure()`` binds: ``bridge.configure(lifecycle, budgets)``,
``forge_tools.configure(lifecycle)``, ``api.set_backend(store, lifecycle)``; the import trust anchor is
``api.trusted_keys_provider`` (the hub's own key + the owner-managed ``forge_trusted_hubs.json``), read by ``api.import_blob``.

Maintenance (``maintenance()``: stale-checker ``verify_all``, draft purge, review-request expiry) runs once at ``ensure()``
and then every ``MAINT_EVERY_S`` from the loop started by ``startup()`` / first async use.

The proposer tick (``proposer_tick``) and the accepted-proposal pickup (``after_attended_turn``) are gated by Labs +
``forge.enabled()`` + setting ``forge_proposals_enabled``; an accepted proposal only queues an authoring request which the
author task takes on the NEXT attended, typed, clean turn (never autonomously).
"""
from __future__ import annotations

import asyncio
import logging
import os
import threading
import time
from typing import Any

from hub import forge

log = logging.getLogger("iris.forge.runtime")

MAINT_EVERY_S = 6 * 3600.0
LOOP_POLL_S = 30.0          # F6-8: how often the maintenance loop re-checks that the forge is still on
PROPOSE_EVERY_S = 3600.0

_lock = threading.RLock()
_S: dict[str, Any] = {"wired": False, "task": None, "last_propose": 0.0, "authoring": None, "swept": False}


def _live() -> bool:
    """``forge.enabled()`` after making sure ``hub.labs`` (which installs the enabled provider) is imported."""
    from hub import labs  # noqa: F401
    return forge.enabled()


# ---------------------------------------------------------------------------------------------- factories
def _tool_risk(tool: str):
    from hub.agent import risk as agent_risk
    level, _why = agent_risk.assess(tool, {})
    if level in (None, "none"):
        return ()
    return (level,) if level in ("destructive", "outbound", "spend") else None


def _read_only(tool: str) -> bool:
    from hub.agent import risk as agent_risk
    return bool(agent_risk.is_read_only(tool))


def _max_tier() -> str:
    from hub import settings
    return str(settings.get("forge_max_tier"))


def new_store(path: str | None = None):
    """The product store: ``<data dir>/forge.db`` (``:memory:`` under pytest unless a path is given)."""
    from hub.forge import store as fs
    if path is None:
        if "PYTEST_CURRENT_TEST" in os.environ:
            path = ":memory:"                           # a test that forgot set_backend never touches the data dir
        else:
            from hub import paths
            d = paths.data_dir()
            d.mkdir(parents=True, exist_ok=True)
            path = str(d / "forge.db")
    return fs.Store(path)


def store_exists() -> bool:
    """True when a product store is already bound or its file is on disk. Never creates anything (F6-3)."""
    from hub.forge import api
    if api.store_bound():
        return True
    from hub import paths
    return (paths.data_dir() / "forge.db").exists()


def new_lifecycle(store):
    """The one lifecycle: classifier built from the agent risk registry, tier cap from ``forge_max_tier``."""
    from hub.forge import lifecycle as lc
    from hub.forge import risk as fr
    return lc.Lifecycle(store, fr.RiskClassifier(tool_risk=_tool_risk, read_only=_read_only), max_tier=_max_tier)


# ---------------------------------------------------------------------------------------------- wiring
def wired() -> bool:
    return bool(_S["wired"])


def ensure() -> bool:
    """Bind the shared store/lifecycle/budgets everywhere. No-op (False) while the forge is not live. Never raises."""
    with _lock:
        if _S["wired"]:
            return True
        if not _live():
            return False
        try:
            from hub.forge import api, bridge, budgets
            from hub.tools import forge_tools
            store = api.get_store()
            life = api.get_lifecycle()
            bridge.configure(lifecycle=life, budgets=budgets.Budgets(store))
            forge_tools.configure(lifecycle=life, runner="default", notify=None)
            api.set_backend(store, life)          # the same objects the REST routes and the CLI use
            _S["wired"] = True
        except Exception:  # noqa: BLE001 - a wiring fault leaves the forge unwired (tools answer not_configured)
            log.warning("forge wiring failed", exc_info=True)
            return False
    maintenance()
    return True


def reset_for_tests() -> None:
    with _lock:
        t = _S.get("task")
        if t is not None and not t.done():
            t.cancel()
        _S.update({"wired": False, "task": None, "last_propose": 0.0, "authoring": None, "swept": False})


def maintenance() -> dict:
    """Stale-checker sweep, draft purge, review-request expiry. No-op while the forge is off. Never raises."""
    out: dict[str, Any] = {}
    if not _live() or not _S["wired"]:
        return out
    if not _S["swept"]:
        _S["swept"] = True
        out["startup"] = _startup_sweep()
    try:
        from hub.forge import api
        from hub.forge import requests as freq
        store, life = api.get_store(), api.get_lifecycle()
        out["verify"] = life.verify_all()
        out["purged"] = store.purge()
        out["expired_requests"] = freq.expire_stale(store)
        out["reconciled_requests"] = freq.reconcile(store)     # F6-2: an owner decision whose row was not closed
        pruned = getattr(store, "prune_events", None)
        if callable(pruned):
            out["events_pruned"] = pruned()
    except Exception:  # noqa: BLE001 - maintenance is best effort
        log.warning("forge maintenance failed", exc_info=True)
    return out


def _startup_sweep() -> dict:
    """F6-7, once per process: scratch dirs and proposer rows orphaned by a crash. Never raises."""
    out: dict[str, Any] = {}
    try:
        from hub.forge import sandbox_runner
        out["scratch_removed"] = sandbox_runner.sweep_scratch()
    except Exception:  # noqa: BLE001
        log.warning("forge scratch sweep failed", exc_info=True)
    try:
        from hub.forge import proposer
        out["authoring_closed"] = proposer.close_orphan_authoring()
    except Exception:  # noqa: BLE001
        log.warning("forge orphan authoring sweep failed", exc_info=True)
    return out


async def _maintenance_loop() -> None:
    """Runs maintenance every ``MAINT_EVERY_S`` while the forge is on; ends by itself (F6-8) once it is switched off.
    ``lazy_ensure`` / ``startup`` start it again on the next use after a switch-on."""
    waited = 0.0
    try:
        while True:
            try:
                await asyncio.sleep(LOOP_POLL_S)
                if not _live():
                    return
                waited += LOOP_POLL_S
                if waited >= MAINT_EVERY_S:
                    waited = 0.0
                    await asyncio.to_thread(maintenance)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                log.warning("forge maintenance loop error", exc_info=True)
    finally:
        with _lock:
            if _S.get("task") is asyncio.current_task():
                _S["task"] = None


def _start_loop() -> None:
    with _lock:
        t = _S.get("task")
        if t is not None and not t.done():
            return
        try:
            _S["task"] = asyncio.get_running_loop().create_task(_maintenance_loop())
        except RuntimeError:
            pass                                  # no running loop (CLI / sync caller): the next async use starts it


async def startup() -> bool:
    """Lifespan hook. Only wires (and only starts the loop) when the forge is enabled right now."""
    if not _live():
        return False
    ok = await asyncio.to_thread(ensure)
    if ok:
        _start_loop()
    return ok


async def shutdown() -> None:
    with _lock:
        t = _S.get("task")
        _S["task"] = None
    if t is not None:
        t.cancel()
        await asyncio.gather(t, return_exceptions=True)


def lazy_ensure() -> bool:
    """First-use hook (REST dependency, model-tool entry): wires when Labs/forge were switched on after startup."""
    if _S["wired"]:
        if _live():
            _start_loop()                         # F6-8: the loop ended when the forge was switched off; restart it
        return True
    ok = ensure()
    if ok:
        _start_loop()
    return ok


# ---------------------------------------------------------------------------------------------- proposer
def _proposals_on() -> bool:
    try:
        from hub import settings
        return bool(settings.get("forge_proposals_enabled"))
    except Exception:  # noqa: BLE001 - unknown / unreadable: off
        return False


async def proposer_tick() -> None:
    """Called from the proactive engine's routines tick. Inert unless Labs + forge + ``forge_proposals_enabled``. Never raises."""
    try:
        if not (_live() and _proposals_on()):
            return
        mono = time.monotonic()
        if mono - _S["last_propose"] < PROPOSE_EVERY_S and _S["last_propose"]:
            return
        _S["last_propose"] = mono
        await asyncio.to_thread(lazy_ensure)
        from hub.forge import proposer
        prop = await asyncio.to_thread(lambda: proposer.Proposer().propose())
        if prop is not None:
            _notify_proposal(prop)
    except asyncio.CancelledError:
        raise
    except Exception:  # noqa: BLE001 - the proposer must never break the proactive tick
        log.warning("forge proposer tick failed", exc_info=True)


def _notify_proposal(prop) -> None:
    """One Needs-you item built from hub text only (the sentence is generated from validated identifiers and counts)."""
    from hub.autonomy import attention
    from hub.forge.prompts import escape_for_owner
    nudge = attention.Nudge(title="A tool IRIS could write for you", body=escape_for_owner(prop.sentence, 400),
                            kind="forge_proposal", key=f"forgeprop:{prop.id}", tier="card",
                            why="IRIS noticed a repeated pattern", source="forge")
    attention.submit(nudge)


def decide_proposal(card_id: str, decision: str) -> dict:
    """Owner decision (the route has verified the owner). Accepting only queues an authoring request."""
    from hub.forge import proposer
    return proposer.Proposer().decide(card_id, decision)


def pending_proposals() -> list[dict]:
    if not _proposals_on():
        return []
    from hub.forge import proposer
    return proposer.Proposer().pending()


# ---------------------------------------------------------------------------------------------- accepted-proposal pickup
_REQUEUE = ("tainted", "voice", "unattended", "forge_disabled")


def authoring_text(candidate: dict) -> str:
    """The request text for the author task, built from the candidate's validated fields (identifiers, counts)."""
    steps = ", ".join(str(s) for s in (candidate.get("example_steps") or [])[:6])
    return (f"{candidate.get('title') or 'A small helper tool'}. It should do what these steps do together: {steps}. "
            f"({candidate.get('why') or 'noticed repeatedly'})")[:600]


def after_attended_turn(ctx: Any) -> bool:
    """Called by the brain after an attended TASK turn. Starts ONE authoring task for a queued accepted proposal, only when
    this very turn was attended, typed, user-initiated and clean (``author.refuse_reason``); never raises, never blocks."""
    try:
        if not (_live() and _proposals_on()):
            return False
        t = _S.get("authoring")
        if t is not None and not t.done():
            return False
        from hub.forge import author
        if author.refuse_reason(ctx, author.context_sources(ctx)):
            return False
        lazy_ensure()
        from hub.forge import proposer
        req = proposer.Proposer().claim_authoring()
        if req is None:
            return False
        _S["authoring"] = asyncio.get_running_loop().create_task(_author_task(ctx, req))
        return True
    except Exception:  # noqa: BLE001
        log.warning("forge authoring pickup failed", exc_info=True)
        return False


async def _author_task(ctx: Any, req: dict) -> None:
    from hub.forge import author, proposer
    status = "failed"
    try:
        res = await author.author_tool(authoring_text(req["candidate"]), ctx=ctx, source="proposal")
        status = "queued" if res.refused_reason in _REQUEUE else ("done" if res.status in ("approval_requested", "draft_only")
                                                                  else "failed")
    except asyncio.CancelledError:
        status = "queued"
        raise
    except Exception:  # noqa: BLE001
        log.warning("forge authoring task failed", exc_info=True)
    finally:
        try:
            proposer.Proposer().finish_authoring(req["id"], status)
        except Exception:  # noqa: BLE001
            log.warning("could not record the authoring outcome", exc_info=True)
