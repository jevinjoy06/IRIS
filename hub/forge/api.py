"""Tool Forge owner path: REST (``/api/forge``) and the shared approval core used by the CLI (chunk F4-c).

THE ONLY MODULE that constructs an ``OwnerApproval`` or references ``lifecycle._MINT`` (a grep test enforces it; the CLI
calls ``approve_core`` here instead of minting anything itself).

Who may call (every route, reads that reveal code included): ``require_api_auth`` -> ``require_admin_auth`` -> the forge
is live (Labs ``tool_forge`` AND ``forge.enabled()``, else 404) -> ``owner_gate``: ``api_auth.can_write_autonomy`` (owner
token / dev owner / admin client) AND a credential whose server-side component is not voice / edge / agent / phone.
Voice, phone, edge, agent and plain-client credentials get 403.

Approving a tool (UD-F11), all enforced server side by ``approve_core``:
  1. ``GET /api/forge/tools/{name}?card=1[&to=<tier>]`` issues ONE short-lived review card (the previous open card is
     voided: at most one at a time). It freezes the version hash, the target rung, the principal and ``shown_at``.
  2. ``POST /api/forge/tools/{name}/approve`` ``{hash, to, typed_confirm, shown_at, card}``: the card must exist, be unused,
     unexpired, issued to THIS principal, for this exact hash and rung (frozen hash), at least 5 s old by the SERVER clock
     (the client's ``shown_at`` is only compared, never trusted), the typed title must equal the manifest title (NFC,
     trimmed, otherwise exact), the rung must be exactly the next one the lifecycle allows and not above
     ``forge_max_tier``; ``draft -> quarantined`` also needs a passing, trustworthy hub-side test report; at most 5
     approvals per hour. Only then is the ``OwnerApproval`` minted and ``Lifecycle.transition`` called.
  3. Tightening (reject / retire / demote) needs the owner principal but no typed title and never an approval.

Import uses ``bundle.import_bundle_for_hub`` with keys from ``trusted_keys_provider`` only (this hub's own key plus the
owner-managed ``forge_trusted_hubs.json`` in the data dir); nothing about keys, validation, tier or risk is read from the
request. Audit: store events written by the lifecycle, plus the ``iris.forge.audit`` log line for every attempt.
"""
from __future__ import annotations

import asyncio
import base64
import dataclasses
import difflib
import json
import logging
import os
import re
import secrets
import stat
import threading
import unicodedata
from typing import Any, Callable

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, ConfigDict, Field

from hub import api_auth, auth, text_safety
from hub import forge as forge_pkg
from hub.forge import apistate, bundle, prompts
from hub.forge import lifecycle as lc
from hub.forge import manifest as mf
from hub.forge import store as fs

log = logging.getLogger("iris.forge.api")
audit = logging.getLogger("iris.forge.audit")

MIN_SHOW_S = lc.MIN_REVIEW_AGE_S          # 5 s between the card being shown and an approval (UD-F11)
CARD_TTL_S = 600.0
MAX_WRONG_TITLES = 3                      # then the card is burned and must be fetched (and waited for) again
APPROVALS_PER_HOUR = 5
ATTEMPTS_PER_HOUR = 30
IMPORTS_PER_HOUR = 10
HOUR = 3600.0
MAX_CODE_CHARS = 24_000
MAX_DIFF_CHARS = 16_000
MAX_FIELD_CHARS = 2_000
MAX_LIST = 200
MAX_IMPORT_BYTES = bundle.MAX_ENCRYPTED_BYTES * 2          # JSON/base64 wrapper slack; the real cap is in bundle
DENIED_COMPONENTS = frozenset({"voice", "edge", "agent", "phone"})
NEXT_RUNG = {"draft": "quarantined", "quarantined": "approved_per_call", "approved_per_call": "approved_for_task",
             "approved_for_task": "trusted", "suspended": "approved_per_call", "retired": "quarantined"}
DEMOTE_TO = ("quarantined", "approved_per_call", "approved_for_task", "suspended")
TERMINAL = ("retired", "rejected", "superseded")


# --------------------------------------------------------------------------------------------------- backend seams
_backend: dict[str, Any] = {"store": None, "life": None}
_backend_lock = threading.Lock()


def set_backend(store: fs.Store | None, lifecycle: lc.Lifecycle | None = None) -> None:
    """Wiring / test seam: bind the store (and lifecycle) the owner path works on. ``None`` resets to the default."""
    with _backend_lock:
        _backend["store"], _backend["life"] = store, lifecycle
    reset_state()


def store_bound() -> bool:
    with _backend_lock:
        return _backend["store"] is not None


def get_store() -> fs.Store:
    with _backend_lock:
        if _backend["store"] is None:
            from hub.forge import runtime
            _backend["store"] = runtime.new_store()             # the one factory (<data dir>/forge.db)
        return _backend["store"]


def _max_tier() -> str:
    from hub.forge import runtime
    return runtime._max_tier()


def _tests_per_day() -> int:
    try:
        from hub import settings
        return max(0, int(settings.get("forge_test_runs_per_day")))
    except Exception:  # noqa: BLE001 - unreadable setting: the strict default
        return 30


def charge_run_tests(store: fs.Store) -> None:
    """``?run_tests=1`` launches sandbox work: at most ``ceil(forge_test_runs_per_day / 6)`` (min 2) an hour and
    ``forge_test_runs_per_day`` a day, counted in the forge DB (survives restarts). Raises ``Refusal`` 429."""
    now = store.now()
    day = _tests_per_day()
    hour = max(2, -(-day // 6))
    with _S.lock:
        if (day <= 0 or apistate.rate_count(store, "run_tests_d", now, apistate.DAY) >= day
                or apistate.rate_count(store, "run_tests_h", now, HOUR) >= hour):
            raise Refusal("rate_limited", "the hub-side test runs for this hour/day are used up", 429)
        apistate.rate_add(store, "run_tests_d", now)
        apistate.rate_add(store, "run_tests_h", now)


def get_lifecycle() -> lc.Lifecycle:
    store = get_store()
    with _backend_lock:
        if _backend["life"] is None:
            from hub.forge import runtime
            _backend["life"] = runtime.new_lifecycle(store)
        return _backend["life"]


def _signing_key():
    from hub import hub_key
    return hub_key._load()


def trusted_keys_provider() -> dict[str, str]:
    """The ONLY source of import trust: this hub's own signing key (re-import of its own export) plus the owner-managed
    ``forge_trusted_hubs.json`` (``{"label": "<base64 public key>"}``) in the hub data dir. Never the request."""
    out: dict[str, str] = {}
    try:
        from hub import hub_key
        out["this-hub"] = hub_key.public_b64()
    except Exception:  # noqa: BLE001 - no key: this hub trusts nothing of its own
        log.debug("own hub key unavailable", exc_info=True)
    try:
        from hub import paths
        f = paths.data_dir() / "forge_trusted_hubs.json"
        st = os.lstat(f)
        if stat.S_ISREG(st.st_mode):
            data = json.loads(f.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                for k, v in list(data.items())[:32]:
                    if isinstance(k, str) and isinstance(v, str):
                        out[f"pinned:{k[:40]}"] = v
    except (OSError, ValueError):
        pass
    return out


def default_evaluator(manifest_json: str, code: bytes, tests: bytes):
    """Hub-side test quality evaluation through the real sandbox runner; raises ``Refusal`` if it cannot run."""
    from hub.forge import testing
    runner = bundle.default_test_runner()
    if runner is None:
        raise Refusal("evidence_missing", "the hub cannot run the tool's tests here, so it cannot judge them", 409)
    return testing.evaluate(json.loads(manifest_json), code, tests, runner)


_evaluator: Callable[[str, bytes, bytes], Any] = default_evaluator    # tests replace this


def set_evaluator(fn: Callable[[str, bytes, bytes], Any] | None) -> None:
    global _evaluator
    _evaluator = fn or default_evaluator


# --------------------------------------------------------------------------------------------------- errors / text
class Refusal(Exception):
    """A structured refusal: stable ``code``, owner-safe ``reason``, HTTP ``status``."""

    def __init__(self, code: str, reason: str, status: int = 409, **extra: Any) -> None:
        super().__init__(reason)
        self.code, self.reason, self.status, self.extra = code, reason, status, extra

    def body(self) -> dict:
        return {"ok": False, "refused": True, "code": self.code, "reason": safe_text(self.reason, 300), **self.extra}


def refusal_response(r: Refusal) -> JSONResponse:
    return JSONResponse(r.body(), status_code=r.status)


_CTRL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]")


def safe_text(s: object, cap: int = MAX_FIELD_CHARS) -> str:
    """Everything shown to the owner: invisible / bidi / control characters made visible as ``<U+XXXX>``, capped."""
    t = text_safety.escape("" if s is None else str(s))
    t = _CTRL.sub(lambda m: "<U+%04X>" % ord(m.group(0)), t)
    return t if len(t) <= cap else t[:cap] + "..."


def _clean(obj: Any, cap: int = MAX_FIELD_CHARS, depth: int = 0) -> Any:
    if depth > 8:
        return "..."
    if isinstance(obj, str):
        return safe_text(obj, cap)
    if isinstance(obj, dict):
        return {safe_text(k, 100): _clean(v, cap, depth + 1) for k, v in list(obj.items())[:100]}
    if isinstance(obj, (list, tuple)):
        return [_clean(v, cap, depth + 1) for v in list(obj)[:100]]
    return obj if isinstance(obj, (int, float, bool)) or obj is None else safe_text(obj, cap)


def confirm_phrase(name: str, hash_: str) -> str:
    """The string the owner must type: the TOOL NAME plus the first 6 characters of the bundle hash (hub-chosen, ASCII).
    The model-authored title is displayed on the card but is never the confirmation string (SA-F4 F-5)."""
    return f"{name} {str(hash_)[:6]}".lower()


def _norm_typed(s: str) -> str:
    """Typed input: whitespace runs collapsed, trimmed, case-folded. No NFKC: a full-width or lookalike spelling never matches."""
    return re.sub(r"[ \t]+", " ", str(s).strip(" \t\r\n")).casefold()   # ASCII blanks only: NBSP/bidi/zero-width never collapse


def _nfc_trim(s: str) -> str:
    return unicodedata.normalize("NFC", s).strip()


# --------------------------------------------------------------------------------------------------- review cards
@dataclasses.dataclass
class Card:
    nonce: str
    name: str
    hash: str
    to: str
    tier: str
    principal_id: str
    shown_at: float
    expires_at: float
    wrong: int = 0
    used: bool = False
    proof_spent: bool = False


class _State:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.reports: dict[str, dict] = {}


_S = _State()


def reset_state(store: fs.Store | None = None) -> None:
    """In-memory caches only. The open card and the rate limits are persisted in the forge DB (``apistate``) and survive
    this call; pass ``store`` (a test seam) to wipe them there too."""
    global _S
    _S = _State()
    if store is not None:
        apistate.clear(store)


def _hit(store: fs.Store, kind: str, limit: int, now: float, window: float | None = None) -> bool:
    """Record one event in the forge DB; False when the limit for the window is already used (nothing recorded)."""
    return apistate.rate_hit(store, kind, limit, now, HOUR if window is None else window)


def principal_id(p: Any) -> str:
    return f"{getattr(p, 'via', '?')}:{getattr(p, 'grant_id', '') or ''}"


def _card_from(d: dict | None) -> Card | None:
    if d is None:
        return None
    return Card(d["nonce"], d["name"], d["hash"], d["to"], d["tier"], d["principal_id"], d["shown_at"], d["expires_at"],
                d["wrong"], d["used"], d["proof_spent"])


def _card_save(store: fs.Store, c: Card) -> None:
    apistate.card_put(store, {"nonce": c.nonce, "name": c.name, "hash": c.hash, "to": c.to, "tier": c.tier,
                              "principal_id": c.principal_id, "shown_at": c.shown_at, "expires_at": c.expires_at,
                              "wrong": c.wrong, "used": c.used, "proof_spent": c.proof_spent})


def issue_card(store: fs.Store, v: fs.Version, to: str | None, pid: str) -> dict:
    """One open card across all tools (a different one voids the previous). Idempotent: asking again for the SAME tier step
    of the same version by the same principal returns the open card unchanged (a stray GET cannot void it)."""
    tier_to = to or NEXT_RUNG.get(v.tier, "")
    with _S.lock:
        now = store.now()
        cur = _card_from(apistate.card_get(store))
        if (cur is not None and not cur.used and now <= cur.expires_at and cur.principal_id == pid
                and (cur.name, cur.hash, cur.to, cur.tier) == (v.name, v.hash, tier_to, v.tier)):
            card = cur
        else:
            card = Card(secrets.token_urlsafe(18), v.name, v.hash, tier_to, v.tier, pid, now, now + CARD_TTL_S)
            _card_save(store, card)
    return {"card": card.nonce, "shown_at": card.shown_at, "server_now": now, "hash": card.hash, "to": card.to, "from": card.tier,
            "min_wait_s": MIN_SHOW_S, "expires_in_s": CARD_TTL_S,
            "type_to_confirm": confirm_phrase(v.name, v.hash) if v.integrity_ok else "",
            "title": safe_text(v.manifest.title, 200), "title_note": "written by IRIS; shown for reading only, never typed"}


class _CardProof:
    """The ``OwnerProof`` behind every minted approval: re-checks the invariants at transition time (defence in depth)."""

    def __init__(self, card: Card, store: fs.Store | None = None) -> None:
        self.card = card
        self.store = store

    def verify(self, *, name: str, hash: str, scope: str, now: float) -> None:
        c = self.card
        if not c.used or c.proof_spent:
            raise lc.ApprovalError("the review card is not valid for this approval")
        if (c.name, c.hash) != (name, hash) or scope != f"to:{c.to}":
            raise lc.ApprovalError("the review card is for something else")
        if now - c.shown_at < MIN_SHOW_S:
            raise lc.ApprovalError("the review card was shown less than 5 seconds ago")
        c.proof_spent = True
        if self.store is not None:
            _card_save(self.store, c)


# --------------------------------------------------------------------------------------------------- views
def pick_version(store: fs.Store, name: str, hash_: str | None = None) -> fs.Version:
    if hash_:
        v = store.get_version(hash_)
        if v is None or v.name != name:
            raise Refusal("unknown_version", "no such tool version", 404)
        return v
    vs = store.versions(name)
    if not vs:
        raise Refusal("unknown_tool", "no such tool", 404)
    act = store.active(name)
    if act is not None:
        return act
    live = [x for x in vs if x.tier not in TERMINAL]
    return (live or vs)[-1]


def what_it_can_touch(m: mf.ToolManifest, effective: tuple[str, ...]) -> list[str]:
    p = m.permissions
    out: list[str] = []
    if p.tools:
        out.append("It can use these IRIS tools: " + ", ".join(safe_text(t, 60) for t in p.tools) + ".")
    else:
        out.append("It uses no other IRIS tools.")
    if p.paths_read:
        out.append("It can read files under: " + ", ".join(safe_text(x, 120) for x in p.paths_read) + ".")
    if p.paths_write:
        out.append("It can WRITE files under: " + ", ".join(safe_text(x, 120) for x in p.paths_write) + ".")
    if p.hosts:
        out.append("It can contact: " + ", ".join(safe_text(x, 120) for x in p.hosts) + ".")
    if p.commands:
        out.append("It can run commands (this should never appear in v1).")
    out.append("Its data " + ("may leave this machine." if m.egress == "cloud" else "stays on this machine."))
    out.append("Risk if it misbehaves: " + (", ".join(effective) if effective else "none known") + ".")
    out.append(f"Limits: {m.limits.wall_s}s per call, {m.limits.broker_calls} tool calls, {m.limits.calls_per_day} calls a day.")
    return out


def _capped(text: str, cap: int) -> tuple[str, bool]:
    s = safe_text(text, cap + 1)
    return (s[:cap], True) if len(s) > cap else (s, False)


def _diff(prev: fs.Version | None, cur: fs.Version) -> dict | None:
    if prev is None or not prev.integrity_ok or not cur.integrity_ok:
        return None
    a = prev.code.decode("utf-8", "replace").splitlines()
    b = cur.code.decode("utf-8", "replace").splitlines()
    lines = list(difflib.unified_diff(a, b, f"{prev.hash[:8]}", f"{cur.hash[:8]}", lineterm="", n=2))
    ma = prev.manifest_json.splitlines() if prev.manifest_json else []
    mb = cur.manifest_json.splitlines() if cur.manifest_json else []
    mlines = list(difflib.unified_diff(ma, mb, "manifest", "manifest", lineterm="", n=1))
    code_d, c1 = _capped("\n".join(lines), MAX_DIFF_CHARS)
    man_d, c2 = _capped("\n".join(mlines), MAX_DIFF_CHARS // 2)
    return {"against": prev.hash, "code": code_d, "manifest": man_d, "truncated": c1 or c2}


def _previous(store: fs.Store, v: fs.Version) -> fs.Version | None:
    if v.parent_hash:
        p = store.get_version(v.parent_hash)
        if p is not None:
            return p
    older = [x for x in store.versions(v.name) if x.hash != v.hash and x.created_at <= v.created_at]
    return older[-1] if older else None


def tool_summary(store: fs.Store, life: lc.Lifecycle, v: fs.Version) -> dict:
    if not v.integrity_ok:
        return {"name": safe_text(v.name, 64), "tier": "suspended", "hash": v.hash, "effective_risk": list(("destructive", "outbound", "spend")),
                "summary": "this version failed its integrity check", "integrity_ok": False, "session_taint": "unknown",
                "created_by_iris": False}
    m = v.manifest
    return {"name": m.name, "title": safe_text(m.title, 200), "tier": v.tier, "hash": v.hash,
            "effective_risk": list(life.effective_risk(v.name, v.hash)), "summary": safe_text(m.description, 240),
            "integrity_ok": True, "session_taint": safe_text(m.provenance.session_taint, 20),
            "created_by_iris": m.provenance.author == "iris"}


def list_tools(store: fs.Store, life: lc.Lifecycle) -> list[dict]:
    out = []
    for name in store.tool_names()[:MAX_LIST]:
        try:
            out.append(tool_summary(store, life, pick_version(store, name)))
        except Refusal:
            continue
    return out


def tool_detail(store: fs.Store, life: lc.Lifecycle, v: fs.Version, *, report: dict | None = None) -> dict:
    d = tool_summary(store, life, v)
    d.update({"tier_by": safe_text(v.tier_by, 20), "tier_at": v.tier_at, "tier_reason": safe_text(v.tier_reason, 300),
              "created_at": v.created_at,
              "versions": [{"hash": x.hash, "tier": x.tier, "created_at": x.created_at} for x in store.versions(v.name)[-20:]]})
    if not v.integrity_ok:
        d.update({"manifest": None, "code": "", "tests": "", "diff": None, "what_it_can_touch": [], "test_report": None})
        return d
    m = v.manifest
    code, ct = _capped(v.code.decode("utf-8", "replace"), MAX_CODE_CHARS)
    tests, tt = _capped(v.tests.decode("utf-8", "replace"), MAX_CODE_CHARS)
    prov = m.provenance
    d.update({"manifest": _clean(m.to_dict(with_provenance=True)), "code": code, "tests": tests,
              "truncated": ct or tt,
              "what_it_can_touch": what_it_can_touch(m, tuple(d["effective_risk"])),
              "plain_summary": prompts.plain_summary(m, session_taint=prov.session_taint),
              "diff": _diff(_previous(store, v), v),
              "test_report": _clean(report) if report else None,
              "provenance_banner": (f"Imported from {safe_text(prov.imported_from, 40)} - not written on this hub. "
                                    "Read it before approving." if prov.author == "import" else
                                    f"Written by {safe_text(prov.author, 20)}."),
              "next_rung": NEXT_RUNG.get(v.tier)})
    return d


def _report_dict(r: Any) -> dict:
    return {"passed": bool(r.passed), "quality_ok": bool(r.quality_ok), "summary": safe_text(r.summary(), 400),
            "cases_run": int(r.cases_run), "mutants_killed": int(r.mutants_killed), "mutants_total": int(r.mutants_total),
            "reasons": [safe_text(x, 300) for x in list(r.reasons)[:5]], "bundle_hash": r.bundle_hash}


def run_report(store: fs.Store, v: fs.Version) -> dict:
    """Evaluate (and cache per hash) the hub-side test report for a stored version."""
    rep = _evaluator(v.manifest_json, v.code, v.tests)
    d = _report_dict(rep)
    with _S.lock:
        _S.reports[v.hash] = d
    return d


def status_view(store: fs.Store) -> dict:
    from hub import kill, labs
    try:
        killed = kill.status()
    except Exception:  # noqa: BLE001 - the state file is unreadable: say so rather than guess
        killed = {"killed": None}
    out: dict[str, Any] = {"enabled": forge_pkg.enabled(), "labs": labs.enabled(), "kill": _clean(killed), "max_tier": _max_tier()}
    try:
        from hub.forge.budgets import Budgets
        b = Budgets(store)
        out["budgets"] = {"sandbox_s_today": round(b.sandbox_s_today(), 1), "sandbox_s_cap": b._sandbox_cap()}
    except Exception:  # noqa: BLE001 - budgets are advisory in a status view
        out["budgets"] = None
    out["counts"] = store.counts()
    tiers: dict[str, int] = {}
    for n in store.tool_names():
        for x in store.versions(n):
            tiers[x.tier] = tiers.get(x.tier, 0) + 1
    out["versions_by_tier"] = tiers
    return out


def events_view(store: fs.Store, name: str | None, limit: int) -> list[dict]:
    rows = store.events(name, max(1, min(limit, 200)))
    keep = ("id", "ts", "name", "hash", "kind", "actor", "from_tier", "to_tier", "reason")
    return [{k: _clean(r.get(k), 300) for k in keep} for r in rows]


# --------------------------------------------------------------------------------------------------- the approval core
def approve_core(*, store: fs.Store, life: lc.Lifecycle, name: str, hash: str, to: str, typed_confirm: str, card_id: str,
                 shown_at: float | None, pid: str, channel: str) -> dict:
    """The one approval function (REST and the local console). Raises ``Refusal``; otherwise returns the transition.
    ``channel`` is ``rest`` (the route already proved an owner credential) or ``console`` (the CLI on the hub machine)."""
    if channel not in ("rest", "console"):
        raise Refusal("bad_channel", "approvals only come from the owner's screen or the hub console", 403)
    now = store.now()
    with _S.lock:
        if not _hit(store, "attempt", ATTEMPTS_PER_HOUR, now):
            raise Refusal("rate_limited", "too many approval attempts this hour", 429)
        card = _card_from(apistate.card_get(store))
        if card is None or not isinstance(card_id, str) or not secrets.compare_digest(card.nonce, card_id):
            raise Refusal("card_missing", "no matching review card: open the tool's card again", 403)
        if card.used:
            raise Refusal("card_used", "this review card was already used", 403)
        if now > card.expires_at:
            raise Refusal("card_expired", "this review card expired: open it again", 403)
        if card.principal_id != pid:
            raise Refusal("card_not_yours", "this review card was issued to someone else", 403)
        if (card.name, card.to) != (name, to):
            raise Refusal("card_mismatch", "this card was shown for a different tool or step", 409)
        if hash != card.hash:
            raise Refusal("stale_hash", "the version changed since the card was shown: review it again", 409)
        if shown_at is not None and abs(float(shown_at) - card.shown_at) > 0.5:
            raise Refusal("card_mismatch", "shown_at does not match the server's record", 403)
        v = store.get_version(card.hash)
        if v is None or v.name != name:
            raise Refusal("unknown_version", "no such tool version", 404)
        if not v.integrity_ok:
            raise Refusal("tampered", "this version failed its integrity check", 409)
        if v.tier != card.tier:
            raise Refusal("stale_hash", "the tool changed state since the card was shown: review it again", 409)
        wait = MIN_SHOW_S - (now - card.shown_at)
        if wait > 0:
            raise Refusal("too_early", "the card must be on screen for 5 seconds before approving", 425,
                          retry_after_s=round(wait, 1))
        want = confirm_phrase(v.name, v.hash)
        if (not isinstance(typed_confirm, str) or not typed_confirm.strip()
                or not secrets.compare_digest(_norm_typed(typed_confirm).encode(), want.encode())):
            card.wrong += 1
            if card.wrong >= MAX_WRONG_TITLES:
                card.used = True
                _card_save(store, card)
                raise Refusal("title_mismatch", "that is not the confirmation text; the card is void, open it again", 403)
            _card_save(store, card)
            raise Refusal("title_mismatch", "type the confirmation text exactly as shown (tool name and code)", 403)
        if NEXT_RUNG.get(v.tier) != to:
            raise Refusal("bad_transition", f"a tool at {v.tier} can only be approved to {NEXT_RUNG.get(v.tier)}", 409)
        cap = life.max_tier()
        if lc.rank(to) > lc.rank(cap):
            raise Refusal("above_max_tier", f"forge_max_tier is {cap}: raise that setting first to approve {to}", 409)
        if v.tier == "draft":
            rep = _S.reports.get(v.hash)
        else:
            rep = None
        if apistate.rate_count(store, "approval", now, HOUR) >= APPROVALS_PER_HOUR:
            raise Refusal("rate_limited", "at most 5 approvals an hour", 429)
        card.used = True                                  # single use: burned before anything is minted
        _card_save(store, card)
    # --- outside the lock: slow work (test evaluation), then the transition
    try:
        usage = None
        if v.tier == "draft":
            if rep is None:
                rep = run_report(store, v)
            if not (rep.get("passed") and rep.get("quality_ok")) or rep.get("bundle_hash") != v.hash:
                raise Refusal("evidence_failing", "the tool's own checks do not pass or are not trustworthy: "
                              + safe_text((rep.get("reasons") or ["no test report"])[0], 200), 409)
            res = life.transition(name, v.hash, "quarantined", principal=lc.Principal.system(), checks_ok=True,
                                  reason="owner approved the draft for quarantine", expected_tier=v.tier)
        else:
            try:
                from hub.forge.budgets import Budgets
                usage = Budgets(store).usage_stats(name)
            except Exception:  # noqa: BLE001 - no usage = the usage gates refuse
                usage = None
            approval = lc.OwnerApproval(_CardProof(card, store), name=name, hash=v.hash, scope=f"to:{to}", issued_at=store.now(),
                                        _mint=lc._MINT)
            res = life.transition(name, v.hash, to, principal=lc.Principal.owner(), approval=approval, usage=usage,
                                  reason=f"owner approved via {channel}", expected_tier=v.tier)
    except lc.TierConflict as e:
        raise Refusal("conflict", safe_text(e, 300), 409) from e
    except lc.LifecycleError as e:
        audit.warning("forge approve refused name=%s to=%s channel=%s: %s", safe_text(name, 64), to, channel, e)
        raise Refusal("refused", safe_text(e, 300), 409) from e
    apistate.rate_add(store, "approval", store.now())
    from hub.forge import requests as freq
    freq.resolve(store, name, "approved")             # SA-F4 F-2: the model may submit the next tool
    audit.info("forge approve ok name=%s hash=%s to=%s channel=%s", safe_text(name, 64), v.hash[:12], to, channel)
    return res


# --------------------------------------------------------------------------------------------------- tightening
MAX_REASON = 200


def clean_reason(s: object) -> str:
    """The owner's optional note on a reject / retire / demote: NFKC, control / bidi / zero-width characters removed,
    whitespace collapsed, at most 200 characters. Stored in the audit event; always shown as untrusted text."""
    t = unicodedata.normalize("NFKC", "" if s is None else str(s))
    t = text_safety.strip(t)
    t = _CTRL.sub("", t)
    return " ".join(t.split())[:MAX_REASON]


def tighten(life: lc.Lifecycle, store: fs.Store, name: str, hash_: str, to: str, *, channel: str, reason: str = "") -> dict:
    v = store.get_version(hash_)
    if v is None or v.name != name:
        raise Refusal("unknown_version", "no such tool version", 404)
    if to not in ("rejected", "retired") + DEMOTE_TO:
        raise Refusal("bad_transition", "not a tightening step", 422)
    if to in DEMOTE_TO and to != "suspended" and not lc.rank(to) < lc.rank(v.tier):
        raise Refusal("bad_transition", "demote moves a tool down, never up", 409)
    try:
        res = life.transition(name, hash_, to, principal=lc.Principal.owner(), expected_tier=v.tier,
                              reason=f"owner {to} via {channel}" + (f": {clean_reason(reason)}" if clean_reason(reason) else ""))
    except lc.TierConflict as e:
        raise Refusal("conflict", safe_text(e, 300), 409) from e
    except lc.LifecycleError as e:
        raise Refusal("refused", safe_text(e, 300), 409) from e
    if to == "rejected":
        try:
            bundle.tombstone(store, hash_, "rejected by the owner")
        except Exception:  # noqa: BLE001 - the tombstone is belt-and-braces; the rejected tier already blocks re-import
            log.warning("tombstone failed", exc_info=True)
    from hub.forge import requests as freq
    freq.resolve(store, name, to)                      # SA-F4 F-2: reject / retire / demote close the open request
    audit.info("forge %s name=%s hash=%s channel=%s", to, safe_text(name, 64), hash_[:12], channel)
    return res


# --------------------------------------------------------------------------------------------------- export / import
def export_blob(store: fs.Store, name: str, hash_: str, *, include_drafts: bool = False, password: str | None = None) -> bytes:
    try:
        blob = bundle.export_bundle(store, name, hash_, key=_signing_key(), include_drafts=include_drafts)
        return bundle.encrypt_bundle(blob, password) if password else blob
    except bundle.BundleError as e:
        raise Refusal(e.code, str(e), 409) from e


def add_version_phrase(name: str) -> str:
    return f"ADD VERSION {name}"


def import_blob(store: fs.Store, blob: bytes, *, password: str | None, allow_new_version: bool,
                add_version_confirm: str | None = None) -> dict:
    """``allow_new_version`` is only honoured together with ``add_version_confirm == "ADD VERSION <name>"`` (the same typed
    confirmation as the CLI, SA-F4 F-4): the first pass never adds a version; on a name collision the caller is told what to
    type (``confirm_required``) and the import is repeated with consent only when the typed text matches exactly."""
    now = store.now()
    with _S.lock:
        if not _hit(store, "import", IMPORTS_PER_HOUR, now):
            raise Refusal("rate_limited", "too many imports this hour", 429)
    res = bundle.import_bundle_for_hub(blob, store=store, trusted_keys_provider=trusted_keys_provider, password=password,
                                       allow_new_version=False)
    if allow_new_version and res.code == "name_collision" and res.name:
        want = add_version_phrase(res.name)
        typed = add_version_confirm if isinstance(add_version_confirm, str) else ""
        if not typed or not secrets.compare_digest(" ".join(typed.split()).encode(), want.encode()):
            audit.info("forge import needs confirmation name=%s", safe_text(res.name, 64))
            return {"ok": False, "status": "refused", "code": "confirm_required",
                    "reason": "this adds a new version of a tool you already have: type the confirmation text to allow it",
                    "name": safe_text(res.name, 64), "hash": "", "tier": "", "exporter": "", "provenance": "",
                    "warnings": [], "type_to_confirm": want}
        res = bundle.import_bundle_for_hub(blob, store=store, trusted_keys_provider=trusted_keys_provider,
                                           password=password, allow_new_version=True)
    out = {"ok": res.ok, "status": res.status, "code": res.code, "reason": safe_text(res.reason, 300),
           "name": safe_text(res.name, 64), "hash": res.hash, "tier": res.tier, "exporter": safe_text(res.exporter, 40),
           "provenance": safe_text(res.provenance, 200), "warnings": [safe_text(w, 300) for w in res.warnings[:5]]}
    audit.info("forge import code=%s name=%s hash=%s", res.code, safe_text(res.name, 64), (res.hash or "")[:12])
    return out


# --------------------------------------------------------------------------------------------------- REST
def _live() -> None:
    from hub import labs
    if not labs.enabled() or not forge_pkg.enabled():
        raise HTTPException(status_code=404, detail="Not Found")      # a closed door looks like no door
    from hub.forge import runtime
    runtime.lazy_ensure()                                              # Labs/forge switched on after startup: wire now


def owner_ok(principal: Any) -> bool:
    return (api_auth.can_write_autonomy(principal)
            and str(getattr(principal, "component", "") or "").lower() not in DENIED_COMPONENTS)


async def owner_gate(request: Request) -> None:
    if not owner_ok(getattr(request.state, "principal", None)):
        raise HTTPException(status_code=403, detail="only the owner on a trusted screen can use the Tool Forge")


router = APIRouter(prefix="/api/forge", dependencies=[
    Depends(auth.require_api_auth), Depends(api_auth.require_admin_auth), Depends(owner_gate), Depends(_live)])


def _pid(request: Request) -> str:
    return principal_id(getattr(request.state, "principal", None))


async def _run(fn: Callable, *a: Any, **kw: Any):
    return await asyncio.to_thread(fn, *a, **kw)


class _Body(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ApproveBody(_Body):
    hash: str = Field(..., min_length=8, max_length=128)
    to: str = Field(..., min_length=1, max_length=40)
    typed_confirm: str = Field(..., max_length=200)
    shown_at: float | None = None
    card: str = Field(..., min_length=1, max_length=100)


class HashBody(_Body):
    hash: str = Field(..., min_length=8, max_length=128)


class ReasonBody(HashBody):
    reason: str | None = Field(None, max_length=MAX_REASON)     # optional owner note (sanitised by ``clean_reason``)


class DemoteBody(ReasonBody):
    to: str = Field("approved_per_call", max_length=40)


class ExportBody(HashBody):
    include_drafts: bool = False
    password: str | None = Field(None, max_length=bundle.MAX_PASSWORD)


@router.get("/status")
async def get_status() -> JSONResponse:
    return JSONResponse(await _run(status_view, get_store()))


@router.get("/events")
async def get_events(name: str | None = None, limit: int = 100) -> JSONResponse:
    if name is not None and not re.fullmatch(r"[A-Za-z0-9_]{1,64}", name):
        raise HTTPException(422, "bad name")
    return JSONResponse({"events": await _run(events_view, get_store(), name, limit)})


@router.get("/tools")
async def get_tools() -> JSONResponse:
    store = get_store()
    return JSONResponse({"tools": await _run(list_tools, store, get_lifecycle())})


@router.get("/tools/{name}")
async def get_tool(name: str, request: Request, hash: str | None = None, card: int = 0, to: str | None = None,
                   run_tests: int = 0) -> JSONResponse:
    store, life = get_store(), get_lifecycle()
    try:
        v = await _run(pick_version, store, name, hash)
        if to is not None and to not in NEXT_RUNG.values():
            raise Refusal("bad_transition", "unknown target step", 422)
        report = None
        if run_tests and v.integrity_ok:
            await _run(charge_run_tests, store)
            report = await _run(run_report, store, v)
        else:
            report = _S.reports.get(v.hash)
        d = await _run(tool_detail, store, life, v, report=report)
        if card and v.integrity_ok:
            d["card"] = issue_card(store, v, to, _pid(request))
        return JSONResponse(d)
    except Refusal as r:
        return refusal_response(r)


class CardBody(_Body):
    hash: str | None = Field(None, min_length=8, max_length=128)
    to: str | None = Field(None, max_length=40)


@router.post("/tools/{name}/card")
async def post_card(name: str, request: Request, body: CardBody | None = None) -> JSONResponse:
    """Same card as ``GET /tools/{name}?card=1`` (same idempotent rules), minted by a POST so a link prefetch or a stray GET
    cannot be what shows it. The GET form keeps working."""
    b = body or CardBody()
    return await get_tool(name, request, hash=b.hash, card=1, to=b.to, run_tests=0)


@router.post("/tools/{name}/approve")
async def post_approve(name: str, body: ApproveBody, request: Request) -> JSONResponse:
    try:
        res = await _run(approve_core, store=get_store(), life=get_lifecycle(), name=name, hash=body.hash, to=body.to,
                         typed_confirm=body.typed_confirm, card_id=body.card, shown_at=body.shown_at, pid=_pid(request),
                         channel="rest")
        return JSONResponse({"ok": True, **_clean(res)})
    except Refusal as r:
        return refusal_response(r)


@router.post("/tools/{name}/reject")
async def post_reject(name: str, body: ReasonBody) -> JSONResponse:
    try:
        res = await _run(tighten, get_lifecycle(), get_store(), name, body.hash, "rejected", channel="rest", reason=body.reason or "")
        return JSONResponse({"ok": True, **_clean(res)})
    except Refusal as r:
        return refusal_response(r)


@router.post("/tools/{name}/retire")
async def post_retire(name: str, body: ReasonBody) -> JSONResponse:
    try:
        res = await _run(tighten, get_lifecycle(), get_store(), name, body.hash, "retired", channel="rest", reason=body.reason or "")
        return JSONResponse({"ok": True, **_clean(res)})
    except Refusal as r:
        return refusal_response(r)


@router.post("/tools/{name}/demote")
async def post_demote(name: str, body: DemoteBody) -> JSONResponse:
    try:
        res = await _run(tighten, get_lifecycle(), get_store(), name, body.hash, body.to, channel="rest", reason=body.reason or "")
        return JSONResponse({"ok": True, **_clean(res)})
    except Refusal as r:
        return refusal_response(r)


@router.post("/tools/{name}/export")
async def post_export(name: str, body: ExportBody):
    try:
        blob = await _run(export_blob, get_store(), name, body.hash, include_drafts=body.include_drafts,
                          password=body.password)
    except Refusal as r:
        return refusal_response(r)
    fname = f"{re.sub(r'[^A-Za-z0-9_]', '', name)[:40]}-{body.hash[:8]}.irisforge"
    return Response(blob, media_type="application/octet-stream",
                    headers={"Content-Disposition": f'attachment; filename="{fname}"', "Cache-Control": "no-store"})


class DecideBody(_Body):
    decision: str = Field(..., pattern="^(accepted|declined|dismissed)$")


@router.get("/proposals")
async def get_proposals() -> JSONResponse:
    from hub.forge import runtime
    return JSONResponse({"proposals": _clean(await _run(runtime.pending_proposals))})


@router.post("/proposals/{card_id}/decide")
async def post_decide(card_id: str, body: DecideBody) -> JSONResponse:
    """Owner decision on a tool proposal. Accepting only QUEUES an authoring request; the author task picks it up on the
    next attended, typed, clean turn (never autonomously)."""
    from hub.forge import runtime
    if not re.fullmatch(r"fp_[0-9a-f]{12}", card_id):
        raise HTTPException(422, "bad proposal id")
    try:
        out = await _run(runtime.decide_proposal, card_id, body.decision)
    except KeyError:
        return refusal_response(Refusal("not_found", "no such proposal", 404))
    except ValueError as e:
        return refusal_response(Refusal("not_pending", safe_text(e, 200), 409))
    audit.info("forge proposal %s %s", card_id, body.decision)
    return JSONResponse({"ok": True, **_clean(out)})


@router.post("/import")
async def post_import(request: Request) -> JSONResponse:
    """Raw body (the bundle bytes) or JSON ``{"bundle": str | "bundle_b64": str, "password"?, "allow_new_version"?}``.
    Any other field (keys, validation switches, tier, risk, approval) is ignored."""
    declared = request.headers.get("content-length")
    if declared and declared.isdigit() and int(declared) > MAX_IMPORT_BYTES:
        return refusal_response(Refusal("too_large", "bundle too large", 413))
    raw = b""
    async for chunk in request.stream():
        raw += chunk
        if len(raw) > MAX_IMPORT_BYTES:
            return refusal_response(Refusal("too_large", "bundle too large", 413))
    password, allow_new, add_confirm = None, False, None
    blob = raw
    if "json" in (request.headers.get("content-type") or "").lower():
        try:
            doc = json.loads(raw.decode("utf-8"))
            if not isinstance(doc, dict):
                raise ValueError("not an object")
            if isinstance(doc.get("bundle_b64"), str):
                blob = base64.b64decode(doc["bundle_b64"], validate=True)
            elif isinstance(doc.get("bundle"), str):
                blob = doc["bundle"].encode("utf-8")
            else:
                raise ValueError("no bundle")
            password = doc.get("password") if isinstance(doc.get("password"), str) else None
            allow_new = doc.get("allow_new_version") is True
            add_confirm = doc.get("add_version_confirm") if isinstance(doc.get("add_version_confirm"), str) else None
        except (ValueError, UnicodeDecodeError):
            return refusal_response(Refusal("bad_request", "send the bundle as raw bytes or as JSON with a bundle field", 422))
    if not blob or len(blob) > MAX_IMPORT_BYTES:
        return refusal_response(Refusal("bad_request", "empty or oversized bundle", 422))
    try:
        out = await _run(import_blob, get_store(), blob, password=password, allow_new_version=allow_new,
                         add_version_confirm=add_confirm)
    except Refusal as r:
        return refusal_response(r)
    return JSONResponse(out, status_code=200 if out["ok"] else (409 if out.get("code") == "confirm_required" else 422))
