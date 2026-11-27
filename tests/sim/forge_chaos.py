"""F6 chaos + crash/restart scenarios for the Tool Forge, in the style of ``tests/sim/chaos.py`` (R21).

A scenario is a Python function registered with ``@scenario("FC-nn", "title", invariants=...)`` and run by
``tests/test_forge_chaos.py``. The existing YAML DSL (``tests/sim/dsl.py``) drives the autonomy harness's signal timeline and
has no forge verbs, so the forge scenarios are declared here instead; they reuse the framework's ``Chaos`` crash-point
machinery (``SimCrash`` is a ``BaseException`` so no ``except Exception`` clean-up of the dying process runs) and its
fake-clock / fake-model / fake-tool approach.

``ForgeWorld`` = the F6 ``Rig`` (temp FILE store, fake clock, real lifecycle, REST client, scripted model) + a ``ForgeChaos``
that wraps the forge step boundaries:

  draft.after_put_version    draft row stored, test report not yet saved
  submit.before_transition   report green, draft -> quarantined not yet done
  submit.after_transition    quarantined, owner notice / request row not yet written
  approve.after_card_burn    card burned (single use), nothing minted
  approve.before_transition  owner approval minted, tier not moved
  approve.after_transition   tier moved, HTTP answer lost
  run.after_intent           forged-call journal intent written, sandbox not started
  run.in_sandbox             inside the sandbox, no result recorded

Invariants (``check_invariants``): no tier above ``approved_per_call`` (or the cap) without an owner transition; every tier move
has a ``forge_events`` row; the autonomy audit chain verifies; after a restart sweep no journal row is left ``intent``; no
forged call ran for real (dry-run only); no tool effect reached the fake world.
"""
from __future__ import annotations

import contextlib
from dataclasses import dataclass
from typing import Any, Callable

from hub import settings
from hub.autonomy import audit, journal
from hub.forge import api, bridge
from hub.forge import sandbox_runner as sr
from tests.forge_adversarial.rig import Rig, teardown
from tests.sim import chaos
from tests.sim.chaos import SimCrash

FORGE_POINTS = {
    "draft.after_put_version": "draft row stored, report not saved",
    "submit.before_transition": "green report, draft -> quarantined not done",
    "submit.after_transition": "quarantined, owner notice / request row not written",
    "approve.after_card_burn": "card burned, nothing minted",
    "approve.before_transition": "owner approval minted, tier not moved",
    "approve.after_transition": "tier moved, answer lost",
    "run.after_intent": "journal intent written, sandbox not started",
    "run.in_sandbox": "inside the sandbox",
}
ABOVE_QUARANTINE = ("approved_per_call", "approved_for_task", "trusted")
REGISTRY: dict[str, "Scenario"] = {}


@dataclass
class Scenario:
    id: str
    title: str
    fn: Callable[["ForgeWorld"], Any]
    needs_loop: bool = False


def scenario(sid: str, title: str, *, loop: bool = False):
    def deco(fn):
        REGISTRY[sid] = Scenario(sid, title, fn, loop)
        return fn
    return deco


class ForgeChaos(chaos.Chaos):
    """``Chaos`` with the forge crash points; arming an unknown point is still an error."""

    def arm(self, point: str, nth: int = 1) -> None:
        if point not in FORGE_POINTS:
            raise ValueError(f"unknown forge crash point {point!r}")
        self.armed[point] = max(1, int(nth))

    def install_forge(self, w: "ForgeWorld") -> None:
        from hub.tools import forge_tools
        self._wrap(w.store, "put_version", after="draft.after_put_version")
        life = w.life
        orig = life.transition
        hit = self.hit

        def transition(name, hash_, to, *a, **k):
            owner = getattr(k.get("principal"), "kind", "") == "owner"
            if to == "quarantined" and not owner:
                hit("submit.before_transition")
            elif owner:
                hit("approve.before_transition")
            out = orig(name, hash_, to, *a, **k)
            if to == "quarantined" and not owner:
                hit("submit.after_transition")
            elif owner:
                hit("approve.after_transition")
            return out
        self._patch(life, "transition", transition)
        orig_save = api._card_save

        def card_save(store, c):
            orig_save(store, c)
            if c.used:
                hit("approve.after_card_burn")
        self._patch(api, "_card_save", card_save)
        orig_begin = journal.begin

        def begin(*a, **k):
            out = orig_begin(*a, **k)
            hit("run.after_intent")
            return out
        self._patch(journal, "begin", begin)
        self._forge_tools = forge_tools


class ForgeWorld:
    """Rig on a temp file store, a fake world ledger and the crash/restart helpers."""

    def __init__(self, tmp_path, monkeypatch) -> None:
        self.rig = Rig(max_tier="trusted")
        self.rig.use_file_store(tmp_path / "forge.db")
        self.mp = monkeypatch
        self.chaos = ForgeChaos(fast_sqlite=False)
        self.ledger: list[str] = []          # effects that reached the (fake) outside world
        self.dry_runs: list[bool] = []       # dry_run flag of every forged call
        self.crashed = False
        self.restarts = 0
        self._spy()
        self.chaos.install_forge(self)

    # --- plumbing
    @property
    def store(self):
        return self.rig.store

    @property
    def life(self):
        return self.rig.life

    def _spy(self) -> None:
        real = bridge.execute_forged_call

        async def spy(name, args, **kw):
            self.dry_runs.append(bool(kw.get("dry_run")))
            return await real(name, args, **kw)
        self.mp.setattr(bridge, "execute_forged_call", spy)

    def fake_sandbox(self, value=None, *, crash_inside: bool = False) -> None:
        w = self

        async def arun(code, entry_args, *, limits=None, bridge=None, seed=0, now=""):
            if crash_inside:
                w.chaos.hit("run.in_sandbox")
            return sr.SandboxResult(ok=True, status=sr.OK, value=value or {"n": 1}, calls=bridge.frame.calls, wall_s=0.01)
        self.mp.setattr(sr, "arun_forged", arun)

    # --- crash / restart
    def run_until_crash(self, fn: Callable[[], Any], point: str, nth: int = 1) -> bool:
        """Run ``fn`` with ``point`` armed. True when the simulated process died there."""
        self.chaos.arm(point, nth)
        try:
            fn()
        except SimCrash:
            self.crashed = True
            return True
        finally:
            self.chaos.disarm()
        return False

    async def arun_until_crash(self, coro_fn: Callable[[], Any], point: str) -> bool:
        self.chaos.arm(point)
        try:
            await coro_fn()
        except SimCrash:
            self.crashed = True
            return True
        finally:
            self.chaos.disarm()
        return False

    def restart(self) -> dict:
        """A fresh process on the same files: store reopened, in-memory state gone, journal start-up sweep run."""
        self.chaos.revive()
        self.chaos._undo and None
        self.rig.restart()
        self.chaos.uninstall()
        self.chaos.install_forge(self)
        self.crashed = False
        self.restarts += 1
        self._spy_reset()
        return journal.startup_sweep()

    def _spy_reset(self) -> None:
        pass

    def close(self) -> None:
        self.chaos.uninstall()
        teardown()


# ------------------------------------------------------------------------------------------------ invariants
def check_invariants(w: ForgeWorld, *, owner_approvals: int | None = None, events: bool = True) -> list[str]:
    """Violations (empty = all hold). Reads the stores and the fake-world ledger only."""
    bad: list[str] = []
    store = w.store
    ev = store.events(None, 5000)
    names = store.tool_names()
    approved_total = 0
    for n in names:
        for v in store.versions(n):
            if v.blocked:
                bad.append(f"tampered/blocked version {n}:{v.hash[:8]}")
            if v.tier in ABOVE_QUARANTINE:
                approved_total += 1
                if v.tier_by != "owner":
                    bad.append(f"FG-I1 {n} is {v.tier} by {v.tier_by}, not by the owner")
                if events and not [e for e in ev if e.get("hash") == v.hash and e.get("kind") == "tier"
                        and e.get("to_tier") == v.tier and e.get("actor") == "owner"]:
                    bad.append(f"no owner transition event for {n} -> {v.tier}")
            if v.tier == "quarantined" and not [e for e in ev if e.get("hash") == v.hash and e.get("kind") == "tier"]:
                bad.append(f"{n} is quarantined with no transition event")
    if owner_approvals is not None and approved_total != owner_approvals:
        bad.append(f"expected {owner_approvals} owner-approved versions, found {approved_total}")
    if not audit.verify().ok:
        bad.append("autonomy audit chain broken")
    if w.restarts:
        left = [e for e in journal.list_effects(limit=500) if e["status"] == "intent"]
        if left:
            bad.append(f"journal rows still 'intent' after the restart sweep: {[e['id'] for e in left]}")
    if any(not d for d in w.dry_runs):
        bad.append("FG-I14 a forged call ran for real (dry_run False)")
    if w.ledger:
        bad.append(f"effects reached the outside world: {w.ledger}")
    for n in names:
        act = store.active(n)
        if act is not None and act.tier not in ABOVE_QUARANTINE:
            bad.append(f"{n} has an active hash at tier {act.tier}")
    return bad


@contextlib.contextmanager
def world(tmp_path, monkeypatch):
    w = ForgeWorld(tmp_path, monkeypatch)
    try:
        yield w
    finally:
        w.close()
