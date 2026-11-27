"""Forge effective risk (design FG-I3): pure functions, no I/O, no imports of other hub modules at import time.

    effective_risk = declared_risk | inferred_risk | owner-visible raises | observed raises

* Risk is a subset of ``manifest.AC_RISKS`` (destructive, outbound, spend); ``()`` means "none".
* IRIS (and the system) can only RAISE. Only an owner with a valid OwnerApproval can LOWER a *declared* risk, and
  never below ``inferred_risk`` or a system-observed raise (the floor).
* The existing risk classes are reached through a ``RiskClassifier`` the caller passes in (the wiring chunk binds it
  to ``hub.agent.risk``); a tool the classifier cannot resolve counts as ALL THREE risks and as not read-only.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Callable, Iterable

AC_RISKS = ("destructive", "outbound", "spend")
ALL_RISKS = AC_RISKS


class RiskError(ValueError):
    pass


def norm(risks: Iterable[str] | None) -> tuple[str, ...]:
    """Canonical ordered subset; unknown names are refused (never silently dropped)."""
    s = set(risks or ())
    bad = s - set(AC_RISKS)
    if bad:
        raise RiskError(f"unknown risk class: {sorted(bad)}")
    return tuple(r for r in AC_RISKS if r in s)


def union(*sets: Iterable[str]) -> tuple[str, ...]:
    out: set[str] = set()
    for s in sets:
        out |= set(norm(s))
    return norm(out)


@dataclass(frozen=True)
class RiskClassifier:
    """tool_risk(tool) -> iterable of AC risks that tool can carry, or None if unresolvable (-> all three).
    read_only(tool) -> True only for a tool the existing risk classes consider read-only."""
    tool_risk: Callable[[str], Iterable[str] | None]
    read_only: Callable[[str], bool]


def _tool_risk(c: RiskClassifier, tool: str) -> tuple[str, ...]:
    try:
        r = c.tool_risk(tool)
    except Exception:  # noqa: BLE001 - classifier failure fails closed
        r = None
    if r is None:
        return ALL_RISKS
    try:
        return norm(r)
    except RiskError:
        return ALL_RISKS


def tool_is_read_only(c: RiskClassifier, tool: str) -> bool:
    try:
        return bool(c.read_only(tool)) and not _tool_risk(c, tool)
    except Exception:  # noqa: BLE001
        return False


def inferred_risk(manifest, classifier: RiskClassifier) -> tuple[str, ...]:
    """Risk implied by what the manifest is allowed to do (permissions + tools_called classes)."""
    p = manifest.permissions
    out: set[str] = set()
    for t in p.tools:
        out |= set(_tool_risk(classifier, t))
    if p.paths_write:
        out.add("destructive")
    if p.commands:
        out |= set(ALL_RISKS)
    return norm(out)


def effective_risk(declared: Iterable[str], inferred: Iterable[str], *, owner_raise: Iterable[str] = (),
                   observed_raise: Iterable[str] = ()) -> tuple[str, ...]:
    return union(declared, inferred, owner_raise, observed_raise)


def raise_risk(current: Iterable[str], add: Iterable[str], *, principal_kind: str) -> tuple[str, ...]:
    """Add-only. Refused for principals that have no say (edge/voice/phone)."""
    if principal_kind not in ("iris", "agent", "system", "owner"):
        raise RiskError("this principal may not change risk")
    cur = norm(current)
    new = union(cur, add)
    assert set(cur) <= set(new)
    return new


def set_risk(requested: Iterable[str], *, inferred: Iterable[str], system_floor: Iterable[str] = (), principal=None,
             approval=None, name: str = "", hash: str = "", now: float = 0.0) -> tuple[str, ...]:
    """Owner-only, floor-checked. ``requested`` must be a superset of inferred | system_floor. The owner proof is
    verified by ``lifecycle.verify_owner`` (scope ``set_risk``)."""
    from hub.forge import lifecycle   # lazy: lifecycle imports this module
    lifecycle.verify_owner(principal, approval, name=name, hash=hash, scope="set_risk", now=now)
    req = norm(requested)
    floor = union(inferred, system_floor)
    if not set(floor) <= set(req):
        raise RiskError(f"risk may not go below what the tool implies: {list(floor)}")
    return req


def state_from_events(declared: Iterable[str], events: Iterable[dict], *, current_hash: str | None = None,
                      carry: Iterable[str] = ()) -> dict:
    """Fold chronological risk events (oldest first) into {base, extra, system_floor, owner_set} FOR ONE VERSION.

    ``risk_raise`` events carry detail/risks and an actor; system raises are a permanent floor, other raises are
    ``extra``. A ``risk_set`` (owner-approved) applies ONLY to the exact hash it was set on (SA-F1 #6): it replaces the
    base of that hash and clears the raises logged before it. A set recorded for a different hash is ignored, so an
    owner set on v1 can neither replace nor lower a later revision's declared risk. With no ``risk_set`` for this hash
    the base is ``declared | carry`` where ``carry`` is the predecessor's effective risk (FG-62/63: a revision that
    declares less than its predecessor does not lower effective risk). Legacy set events carrying no hash apply to
    every version of the name (the old behaviour) only when ``current_hash`` is None.
    Each event is a dict with ``kind`` (``risk_raise``/``raise`` or ``risk_set``/``set``), ``actor``, ``hash`` and the
    risks in ``risks`` or ``detail`` (dict or JSON string)."""
    base, extra, floor, owner_set = set(norm(declared)) | set(norm(carry)), set(), set(), False
    for e in events:
        kind, d = e.get("kind"), e.get("detail") or {}
        if isinstance(d, str):
            import json
            try:
                d = json.loads(d)
            except ValueError:
                d = {}
        raw = e.get("risks", d.get("risks", ()) if isinstance(d, dict) else ())
        try:
            rs = set(norm(raw))
        except RiskError:
            rs = set(ALL_RISKS)   # unreadable event: fail closed
        if kind in ("risk_raise", "raise"):
            (floor if e.get("actor") == "system" else extra).update(rs)
        elif kind in ("risk_set", "set"):
            h = e.get("hash")
            if (current_hash is None and h is None) or (current_hash is not None and h == current_hash):
                base, extra, owner_set = rs, set(), True
    return {"base": norm(base), "extra": norm(extra), "system_floor": norm(floor), "owner_set": owner_set}


def hop_policy(tier: str, hop_read_only: bool) -> str:
    """How one broker hop is treated: 'deny' (tier cannot run), 'simulate' (quarantined dry-run, non-read-only),
    'ask' (every non-read-only hop asks below trusted), or 'gate' (the normal gate decides)."""
    if tier == "quarantined":
        return "gate" if hop_read_only else "simulate"
    if tier in ("approved_per_call", "approved_for_task"):
        return "gate" if hop_read_only else "ask"
    if tier == "trusted":
        return "gate"
    return "deny"


def call_card(tier: str, effective: Iterable[str]) -> str:
    """Card shown for the CALL itself: 'deny' | 'dry_run' | 'every_call' | 'first_in_task' | 'gated'.
    'first_in_task' (Allow for this task) only when effective risk is none; AC risks always ask every call."""
    eff = norm(effective)
    if tier == "quarantined":
        return "dry_run"
    if tier == "approved_per_call":
        return "every_call"
    if tier == "approved_for_task":
        return "every_call" if eff else "first_in_task"
    if tier == "trusted":
        return "gated"
    return "deny"
