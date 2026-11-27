"""Forge lifecycle: tier state machine, actor rules, owner approvals (design 6.8, FG-I1/FG-I6/FG-I12, UD-F6/F11).

    draft -> quarantined -> approved_per_call -> approved_for_task -> trusted      (one step up at a time)

* ONLY a principal of kind ``owner`` holding a valid, single-use ``OwnerApproval`` can move a tool up a rung, resume a
  suspended tool, un-retire, or lower a risk. ``iris``/``agent``/``edge``/``voice``/``phone`` principals can never.
  The principal is a typed argument the CALLER (route/CLI code) supplies; nothing here reads it from model input.
* The approval is an opaque object minted from an ``OwnerProof`` (the wiring chunk binds the real typed-title +
  5 s review-age + on-screen flow behind that interface; tests use a fake). ``OwnerApproval.__init__`` needs the
  module-private ``_MINT`` sentinel, which only ``hub/forge/api.py`` (and tests) may reference.
* Any code/test/manifest change is a NEW content hash that starts at ``draft``; the old hash keeps its tier.
* Demotion, suspend, reject and retire never need an approval (tightening is always allowed) but need an allowed principal.
* ``trusted`` only for tools that only read (UD-F6) and never with a non-empty effective risk.

Trust model, stated plainly (SA-F1 I8): ``Principal("owner")`` and the ``_MINT`` sentinel are CONVENTIONS enforced by a
grep test (``tests/test_forge_lifecycle.py::test_sentinel_only_referenced_by_lifecycle_and_api`` and friends, which cover
``hub/``, ``scripts/`` and ``clients/`` python), not isolation: any code running in the hub process could construct
them. The barrier is that no model-reachable code runs in-process (forged code and ``run_python`` run in child
processes) and that the real ``OwnerProof`` binds a typed-title + on-screen flow behind the single-use approval.

SA-F1 additions: the static verdict is produced HERE on the exact stored bytes (``CheckerEvidence``), stored versions
remember the checker version that accepted them and are re-checked when it changes, ``forge_max_tier`` is applied by
``clamp_tier`` wherever a tier is set, and risk state is the materialised, append-only risk tables of the store.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Callable, Protocol

from hub.forge import manifest as mf
from hub.forge import risk as fr
from hub.forge import staticcheck as sc
from hub.forge import store as fs

PRINCIPAL_KINDS = ("owner", "system", "iris", "agent", "edge", "voice", "phone")
LADDER = ("draft", "quarantined", "approved_per_call", "approved_for_task", "trusted")
_MINT = object()          # referenced only by hub/forge/api.py (and tests that mint approvals)
APPROVAL_TTL_S = 300.0
MIN_REVIEW_AGE_S = 5.0    # documented for the real OwnerProof (UD-F11); enforced by that proof, not here
DAY = 86400.0
_EVIDENCE_MINT = object()   # only this module can build a CheckerEvidence
DEFAULT_MAX_TIER = "quarantined"   # fail-closed default when no `forge_max_tier` provider is wired (= the setting default)


def clamp_tier(requested: str, max_tier: str) -> str:
    """``forge_max_tier`` is the highest tier the hub honours: a ladder tier above it is lowered to it; an unknown
    ``max_tier`` fails closed to ``draft``; non-ladder states (suspended, retired, ...) pass through (they are lower)."""
    cap = LADDER.index(max_tier) if max_tier in LADDER else 0
    r = LADDER.index(requested) if requested in LADDER else -1
    if r < 0 or r <= cap:
        return requested
    return LADDER[cap]


class LifecycleError(PermissionError):
    """A refused transition; message is safe to show."""


class TierConflict(LifecycleError):
    """F6-1: another actor moved the version first; the caller's decision was based on a stale tier."""


class ApprovalError(LifecycleError):
    pass


@dataclass(frozen=True)
class Principal:
    kind: str

    def __post_init__(self) -> None:
        if self.kind not in PRINCIPAL_KINDS:
            raise LifecycleError("unknown principal kind")

    @staticmethod
    def owner() -> "Principal": return Principal("owner")
    @staticmethod
    def system() -> "Principal": return Principal("system")
    @staticmethod
    def iris() -> "Principal": return Principal("iris")


class OwnerProof(Protocol):
    def verify(self, *, name: str, hash: str, scope: str, now: float) -> None:
        """Raise ApprovalError unless a real owner approval exists for exactly this (name, hash, scope)."""


class OwnerApproval:
    """Single-use, short-lived, bound to (name, hash, scope). Mintable only with the private sentinel."""
    __slots__ = ("_proof", "name", "hash", "scope", "issued_at", "_used")

    def __init__(self, proof: OwnerProof, *, name: str, hash: str, scope: str, issued_at: float, _mint: object = None):
        if _mint is not _MINT:
            raise ApprovalError("an OwnerApproval can only be minted by the owner approval route")
        self._proof, self.name, self.hash, self.scope, self.issued_at, self._used = proof, name, hash, scope, issued_at, False

    @property
    def used(self) -> bool:
        return self._used


def verify_owner(principal: object, approval: object, *, name: str, hash: str, scope: str, now: float) -> None:
    """Raise unless an owner principal presents a fresh, unused approval bound to exactly this call; consumes it."""
    if not isinstance(principal, Principal) or principal.kind != "owner":
        raise LifecycleError("only the owner can do this")
    if not isinstance(approval, OwnerApproval):
        raise ApprovalError("an owner approval is required")
    if approval.used:
        raise ApprovalError("this approval was already used")
    if (approval.name, approval.hash, approval.scope) != (name, hash, scope):
        raise ApprovalError("this approval is for something else")
    if now - approval.issued_at > APPROVAL_TTL_S or now < approval.issued_at - 1:
        raise ApprovalError("this approval expired")
    approval._proof.verify(name=name, hash=hash, scope=scope, now=now)   # may raise ApprovalError
    approval._used = True


@dataclass(frozen=True)
class CheckerEvidence:
    """Result of running the static checker on the EXACT bytes stored under ``bundle_hash``. Only this module can mint
    one (``Lifecycle.run_checker``); a caller can never supply a verdict of its own."""
    bundle_hash: str
    checker_version: int
    ok: bool
    rules_digest: str = ""
    _issuer: object = None

    def __post_init__(self) -> None:
        if self._issuer is not _EVIDENCE_MINT:
            raise LifecycleError("checker evidence can only be produced by the lifecycle")


@dataclass(frozen=True)
class UsageStats:
    approved_calls: int = 0
    violations: int = 0
    first_call_at: float | None = None


@dataclass(frozen=True)
class Edge:
    who: frozenset
    approval: bool = False
    min_calls: int = 0
    min_age_s: float = 0.0
    readonly_only: bool = False


_O, _S = frozenset({"owner"}), frozenset({"system"})
_OS = frozenset({"owner", "system"})
_ACTIVE = ("approved_per_call", "approved_for_task", "trusted")
_ALL_LIVE = ("draft", "quarantined") + _ACTIVE + ("suspended",)


def _build() -> dict[tuple[str, str], Edge]:
    t: dict[tuple[str, str], Edge] = {
        ("draft", "quarantined"): Edge(_S),
        ("quarantined", "approved_per_call"): Edge(_O, approval=True),
        ("approved_per_call", "approved_for_task"): Edge(_O, approval=True, min_calls=5, min_age_s=1 * DAY),
        ("approved_for_task", "trusted"): Edge(_O, approval=True, min_calls=20, min_age_s=7 * DAY, readonly_only=True),
        ("trusted", "approved_for_task"): Edge(_OS),
        ("trusted", "approved_per_call"): Edge(_OS),
        ("approved_for_task", "approved_per_call"): Edge(_OS),
        ("suspended", "approved_per_call"): Edge(_O, approval=True),     # Resume (re-confirm the same hash)
        ("suspended", "quarantined"): Edge(_O),
        ("retired", "quarantined"): Edge(_O, approval=True),             # un-retire within 30 days
    }
    for a in _ACTIVE:
        t[(a, "quarantined")] = Edge(_OS)
    for s in _ALL_LIVE:
        if s != "suspended":
            t[(s, "suspended")] = Edge(_OS)
    for s in ("draft", "quarantined", "suspended"):
        t[(s, "rejected")] = Edge(_O)
    for s in _ALL_LIVE + ("rejected", "superseded"):
        t[(s, "retired")] = Edge(_O)
    return t


TRANSITIONS: dict[tuple[str, str], Edge] = _build()


def rank(tier: str) -> int:
    return LADDER.index(tier) if tier in LADDER else -1


class Lifecycle:
    def __init__(self, store: fs.Store, classifier: fr.RiskClassifier | None = None, *,
                 max_tier: Callable[[], str] | str = DEFAULT_MAX_TIER) -> None:
        self.store = store
        self.classifier = classifier
        self._max_tier = max_tier

    def max_tier(self) -> str:
        """The current ``forge_max_tier`` (a provider so the live setting is read on every decision)."""
        try:
            m = self._max_tier() if callable(self._max_tier) else self._max_tier
        except Exception:  # noqa: BLE001 - a broken provider fails closed
            return "draft"
        return m if m in LADDER else "draft"

    # ------------------------------------------------------------ static checker evidence (SA-F1 #4)
    def run_checker(self, v: fs.Version) -> CheckerEvidence:
        """Run ``staticcheck.check`` on the bytes stored for ``v`` (re-read from the store, never caller-supplied)."""
        fresh = self.store.get_version(v.hash)
        if fresh is None or not fresh.integrity_ok:
            return CheckerEvidence(v.hash, sc.CHECKER_VERSION, False, sc.RULES_DIGEST, _issuer=_EVIDENCE_MINT)
        try:
            verdict = sc.check(fresh.code.decode("utf-8"), fresh.manifest.permissions)
            ok = bool(verdict.accepted)
        except Exception:  # noqa: BLE001 - fail closed
            ok = False
        return CheckerEvidence(fresh.hash, sc.CHECKER_VERSION, ok, sc.RULES_DIGEST, _issuer=_EVIDENCE_MINT)

    def checker_is_stale(self, v: fs.Version) -> bool:
        return (v.checker_version, v.checker_digest) != (sc.CHECKER_VERSION, sc.RULES_DIGEST)

    def verify(self, name: str, hash: str) -> bool:
        """Integrity + checker currency for one version. A live version recorded under an older checker is re-checked
        on its stored bytes; if it now fails it is SUSPENDED (``stale_checker``). True when the version is intact and
        acceptable under the current checker."""
        v = self.store.get_version(hash)
        if v is None or v.name != name or not v.integrity_ok:
            return False
        if v.tier in ("draft", "retired", "rejected", "superseded", "suspended") or not self.checker_is_stale(v):
            return True
        ev = self.run_checker(v)
        if ev.ok:
            self.store._stamp_checker(v.hash, (ev.checker_version, sc.RULES_DIGEST))
            return True
        try:
            self.store._set_tier(v.hash, "suspended", by="system", why="stale_checker: fails the current static checker",
                                 detail={"checker": sc.checker_id()}, expected_tier=v.tier)
        except fs.TierMoved:
            pass                                          # someone else already moved it; never overwrite
        return False

    def verify_all(self) -> dict:
        """Startup sweep: re-check every live version recorded under an older checker. Returns counters."""
        out = {"checked": 0, "suspended": 0}
        for name in self.store.tool_names():
            for v in self.store.versions(name):
                if v.integrity_ok and v.tier in ("quarantined",) + _ACTIVE and self.checker_is_stale(v):
                    out["checked"] += 1
                    if not self.verify(v.name, v.hash):
                        out["suspended"] += 1
        return out

    # ------------------------------------------------------------ drafts
    def create_draft(self, manifest: mf.ToolManifest, code: bytes, tests: bytes, *, principal: Principal) -> fs.Version:
        """IRIS/agent/owner may create or revise a draft. A revision (provenance.parent_hash set) is a NEW hash that
        starts at draft; the parent keeps whatever tier it has (hash pin, FG-I6)."""
        if not isinstance(principal, Principal) or principal.kind not in ("iris", "agent", "owner"):
            raise LifecycleError("this principal may not create tool drafts")
        carry: tuple[str, ...] = ()
        parent = manifest.provenance.parent_hash
        if parent:
            pv = self.store.get_version(parent)
            if pv is not None and pv.name == manifest.name:
                carry = self.effective_risk(pv.name, pv.hash)      # FG-62/63: a revision never lowers its predecessor
        return self.store.put_version(manifest, code, tests, carry_risk=carry)

    revise = create_draft

    # ------------------------------------------------------------ transitions
    def transition(self, name: str, hash: str, to: str, *, principal: Principal,
                   approval: OwnerApproval | None = None, reason: str = "", usage: UsageStats | None = None,
                   checks_ok: bool = False, evidence: CheckerEvidence | None = None, in_txn=None,
                   expected_tier: str | None = None) -> dict:
        """``checks_ok`` is the CALLER's attestation that the tests / hub checks passed. It is necessary but never
        sufficient for draft -> quarantined: the lifecycle also runs the static checker itself on the stored bytes
        (``run_checker``) and records the checker version with the row. A caller-supplied ``evidence`` must equal the
        evidence the lifecycle computes (it can only confirm it, never replace it)."""
        if not isinstance(principal, Principal):
            raise LifecycleError("a typed principal is required")
        v = self.store.get_version(hash)
        if v is None or v.name != name:
            raise LifecycleError("unknown tool version")
        frm = v.tier
        if expected_tier is not None and frm != expected_tier:
            raise TierConflict("the tool changed state; review it again")
        # IRIS/agent: may retire only her own draft; nothing else.
        if principal.kind in ("iris", "agent"):
            if (to, frm) == ("retired", "draft") and v.provenance.author == "iris":
                return self._apply(v, to, principal, reason)
            raise LifecycleError("IRIS cannot move a tool between tiers")
        if principal.kind not in ("owner", "system"):
            raise LifecycleError("this principal cannot change a tool's tier")
        edge = TRANSITIONS.get((frm, to))
        if edge is None:
            raise LifecycleError(f"no path from {frm} to {to}")
        if principal.kind not in edge.who:
            raise LifecycleError(f"{principal.kind} cannot move {frm} to {to}")
        if to in ("approved_per_call", "approved_for_task", "trusted") or frm == "retired":
            if not v.integrity_ok:
                raise LifecycleError("this version failed its integrity check")
        if frm == "retired" and self.store.now() - v.tier_at > fs.RETIRE_UNDO_S:
            raise LifecycleError("retired more than 30 days ago")
        checker = None
        if frm == "draft" and to == "quarantined":
            if not checks_ok:
                raise LifecycleError("static, test and hub checks must pass first")
            ev = self.run_checker(v)
            if evidence is not None and evidence != ev:
                raise LifecycleError("checker evidence does not match the stored bytes")
            if not ev.ok or ev.bundle_hash != v.hash:
                raise LifecycleError("the static checker rejects this version")
            checker = (ev.checker_version, ev.rules_digest)
        if to in LADDER and rank(to) > rank(frm) and rank(to) > rank(self.max_tier()):   # demotions are never clamped
            raise LifecycleError(f"forge_max_tier ({self.max_tier()}) does not allow {to}")
        if to in _ACTIVE and frm in ("quarantined", "suspended") + _ACTIVE and self.checker_is_stale(v):
            if not self.verify(name, hash):
                raise LifecycleError("this version no longer passes the static checker")
            v = self.store.get_version(hash) or v
        if (frm, to) == ("suspended", "approved_per_call") and v.prev_tier not in _ACTIVE:
            raise LifecycleError("only a tool that was approved before can be resumed")
        if edge.min_calls or edge.min_age_s:
            self._check_usage(edge, usage)
        if edge.readonly_only:
            self._check_trusted(v)
        if edge.approval:
            verify_owner(principal, approval, name=name, hash=hash, scope=f"to:{to}", now=self.store.now())
        return self._apply(v, to, principal, reason, checker=checker, in_txn=in_txn)

    def _check_usage(self, edge: Edge, usage: UsageStats | None) -> None:
        if usage is None or usage.first_call_at is None:
            raise LifecycleError("usage history is required for this promotion")
        if usage.violations or usage.approved_calls < edge.min_calls:
            raise LifecycleError("not enough clean approved calls yet")
        if self.store.now() - usage.first_call_at < edge.min_age_s:
            raise LifecycleError("not enough time of clean use yet")

    def _check_trusted(self, v: fs.Version) -> None:
        """UD-F6: trusted only for tools whose every hop only reads and whose effective risk is none."""
        if self.classifier is None:
            raise LifecycleError("cannot verify the tool only reads")
        m = v.manifest
        if m.permissions.paths_write or m.permissions.commands:
            raise LifecycleError("a tool that writes cannot be trusted")
        if not all(fr.tool_is_read_only(self.classifier, t) for t in m.permissions.tools):
            raise LifecycleError("a tool that is not read-only cannot be trusted")
        if self.effective_risk(v.name, v.hash):
            raise LifecycleError("a tool with any risk cannot be trusted")

    def _apply(self, v: fs.Version, to: str, principal: Principal, reason: str, checker=None, in_txn=None) -> dict:
        frm = v.tier
        up = to in _ACTIVE and frm not in _ACTIVE
        if to in LADDER and rank(to) > rank(frm) and clamp_tier(to, self.max_tier()) != to:   # last line of defence
            raise LifecycleError(f"forge_max_tier ({self.max_tier()}) does not allow {to}")
        try:
            nv = self.store._set_tier(v.hash, to, by=principal.kind, why=reason or f"{frm} -> {to}", supersede_others=up,
                                      checker=checker, in_txn=in_txn, expected_tier=frm)
        except fs.TierMoved as e:
            raise TierConflict(str(e)) from e
        return {"name": v.name, "hash": v.hash, "from": frm, "to": nv.tier, "by": principal.kind,
                "at": nv.tier_at, "reason": nv.tier_reason}

    # ------------------------------------------------------------ invocation pin
    def callable_version(self, name: str) -> fs.Version | None:
        """The one version that may run: active hash, approved tier, integrity intact (tamper suspends), checker current
        (a stale-checker version is re-checked here and suspended if it now fails), and a tier the current
        ``forge_max_tier`` honours."""
        v = self.store.active(name)
        if v is None:
            return None
        if self.checker_is_stale(v) and not self.verify(name, v.hash):
            return None
        if clamp_tier(v.tier, self.max_tier()) != v.tier:
            return None
        return self.store.active(name)

    # ------------------------------------------------------------ risk (materialised tables, never truncated)
    def _risk_state(self, v: fs.Version) -> dict:
        """Fold the tool's FULL risk log for exactly this version (no event window): owner sets apply only to the
        hash they were set on, the predecessor's risk is carried, and the permanent floor record is unioned in."""
        st = fr.state_from_events(v.manifest.declared_risk, self.store.risk_log(v.name), current_hash=v.hash,
                                  carry=v.carry_risk)
        st["system_floor"] = fr.union(st["system_floor"], self.store.risk_floor(v.name))
        return st

    def effective_risk(self, name: str, hash: str) -> tuple[str, ...]:
        v = self.store.get_version(hash)
        if v is None or v.name != name or not v.integrity_ok:
            return fr.ALL_RISKS
        m = v.manifest
        inferred = fr.inferred_risk(m, self.classifier) if self.classifier else fr.ALL_RISKS
        st = self._risk_state(v)
        return fr.effective_risk(st["base"], inferred, owner_raise=st["extra"], observed_raise=st["system_floor"])

    def raise_risk(self, name: str, hash: str, risks, *, principal: Principal) -> tuple[str, ...]:
        if not isinstance(principal, Principal):
            raise LifecycleError("a typed principal is required")
        add = fr.raise_risk((), risks, principal_kind=principal.kind)
        if add:
            self.store._risk_raise(name, hash, add, actor=principal.kind)
        return self.effective_risk(name, hash)

    def set_risk(self, name: str, hash: str, risks, *, principal: Principal, approval: OwnerApproval) -> tuple[str, ...]:
        v = self.store.get_version(hash)
        if v is None or v.name != name or not v.integrity_ok:
            raise LifecycleError("unknown tool version")
        inferred = fr.inferred_risk(v.manifest, self.classifier) if self.classifier else fr.ALL_RISKS
        st = self._risk_state(v)
        new = fr.set_risk(risks, inferred=inferred, system_floor=st["system_floor"], principal=principal,
                          approval=approval, name=name, hash=hash, now=self.store.now())
        self.store._risk_set(name, hash, new, actor="owner")
        return self.effective_risk(name, hash)

    def observe_hop(self, name: str, hash: str, hop_risk) -> tuple[str, ...]:
        """System: the broker saw a hop whose risk is outside the effective risk. Add it (floor) and drop the tool
        to approved_per_call if it was higher. Never raises the tier."""
        add = fr.norm(hop_risk)
        before = self.effective_risk(name, hash)
        v = self.store.get_version(hash)
        if v is None or v.name != name:
            raise LifecycleError("unknown tool version")
        floor = self.store.risk_floor(name) if v.integrity_ok else ()
        if set(add) <= set(floor):
            return before
        # an observed level always becomes a permanent floor (the owner can no longer lower below it)
        self.store._risk_raise(name, hash, add, actor="system")
        if not set(add) <= set(before) and v.tier in ("approved_for_task", "trusted"):
            self.transition(name, hash, "approved_per_call", principal=Principal.system(), reason="observed higher risk")
        return self.effective_risk(name, hash)
