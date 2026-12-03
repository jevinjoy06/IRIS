"""``AutonomyGate.decide`` (v2 refresh section 5.1): the pure per-call decision for unattended / IRIS-initiated work.

``decide(call, ctx, state) -> Decision`` does no I/O and reads no clock: everything it needs arrives in
``call`` (already risk-assessed and domain-classified), ``ctx`` (who is asking, taint) and ``state`` (paused flag,
dial, provider results). That makes the safety invariants property-testable:

  I0  an always-confirm (AC) call is never ALLOWed here: the answer is ASK (a human approves the frozen args-hash)
  I0h a home_security call is DENIED unless a human is attending, and even then it is only ever ASK
  I1  no grant matches an AC call; no grant applies while any taint is set
  I2  under strict (or unknown) taint nothing but read-only tools is ALLOWed
  I5  while paused, nothing IRIS-initiated or unattended is ALLOWed
  I10 the dial and every provider are read on every call, so a revoke/lowering applies to the next call
  I15 in supervisor fallback, unattended calls outside observe/notify are DENIED

Order (``Decision.step`` is the row; the DENY rows 1h/1b/1f share step 1 and differ in ``codes``):
  1  paused and not user-attended -> DENY          1h home_security and not attended -> DENY
  1s self-governance (dial/grants/budgets/pause) and not user-attended -> DENY, never parked (owner-attended only)
  1b breaker tripped, not user-attended -> DENY    1f fallback, not user-attended, domain not observe/notify -> DENY
  2  strict taint, not read-only -> ASK            3  low taint, not free -> ASK
  5  always-confirm (risk, home_security, protected path) -> ASK, always (no risky grants exist)
  6  attended user -> ALLOW                        7  untainted + grant match -> ALLOW+report (budgeted)
  8  dial: L3 ALLOW+report (budgeted), L2 ASK, L0/L1 DENY "suggest only"
  9  budget exceeded on a would-be ALLOW -> DENY

Providers (grant, budget, breaker, fallback, rules) are registered with ``register_provider`` and read by
``state_from_settings`` on every call. Impure helpers (``build_call``, ``state_from_settings``) live at the bottom.
"""
from __future__ import annotations

import contextvars
import dataclasses
import enum
import fnmatch
import logging
import os
import unicodedata
import hashlib
import json
import posixpath
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Mapping
from urllib.parse import unquote

from hub import store_guard
from hub.autonomy import domains

log = logging.getLogger("iris.autonomy.gate")

Matcher = Callable[["Call", "GateContext"], "str | None"]  # returns the grant id (or any truthy label) on a match


class Verdict(str, enum.Enum):
    ALLOW = "ALLOW"
    ASK = "ASK"
    DENY = "DENY"


@dataclass(frozen=True)
class Call:
    tool: str
    domain: str                      # from domains.domain_of (a risky risk overrides the tool's domain)
    args: Mapping = field(default_factory=dict)
    device: str | None = None
    risk: str = "none"               # risk.assess(...)[0]; anything but "none" is risky
    read_only: bool = False          # tool is on the read-only allowlist (READ_ONLY_TOOLS / connector auto)
    free_under_low: bool = False     # passes today's low-taint check (unknown means False: fail closed)
    always_confirm: bool = False     # AC: protected path (build_call); decide() also derives AC from risk/domain
    args_hash: str = ""              # sha256 of the exact frozen call (tool, device, args); approvals bind to it
    runtime_paths: bool = False      # W3: code/shell that builds paths at run time and does file IO (not statically checkable)
    self_governance: bool = False    # changes the dial / grants / budgets / kill switch (build_call); never unattended
    # How this shell command classified before the shell policy made it risky. Moving it to the ``destructive`` domain
    # must not lose a refusal the owner had: a dial / budget DENY or a domain rule on the old class still applies.
    prior: "Call | None" = None


@dataclass(frozen=True)
class GateContext:
    attended: bool                   # a human is watching this task right now
    initiator: str = "iris"          # 'user' | 'iris' | 'trigger' | 'goal' ...
    taint: str = "none"              # 'none' | 'low' | 'strict'; anything else counts as strict
    goal_id: str | None = None

    @property
    def user_attended(self) -> bool:
        return self.attended and self.initiator == "user"

    @property
    def taint_level(self) -> str:
        return self.taint if self.taint in ("none", "low", "strict") else "strict"


@dataclass(frozen=True)
class GateState:
    paused: bool = False
    dial: Mapping[str, int] = field(default_factory=dict)
    grant_match: Matcher | None = None
    over_budget: "Callable[[Call, GateContext], str | None] | None" = None   # returns a reason when exceeded
    breaker: "Callable[[Call, GateContext], str | None] | None" = None       # returns a reason when tripped
    fallback: bool = False           # supervisor fallback: unattended work capped to observe/notify
    rules: tuple = ()                # P08b: the owner's guard rules (hub.autonomy.rules.Rule); tighten-only, applied last
    rule_ctx: Any = None             # P08b: rules.RuleContext (house / device / clock) read when the state was built


@dataclass(frozen=True)
class Decision:
    verdict: Verdict
    reason: str
    codes: tuple[str, ...] = ()
    report: bool = False             # tell the user afterwards (act-and-report)
    grant_id: str | None = None
    level: int | None = None
    domain: str = ""
    step: int = 0                    # which rule of the table decided (for tests and the audit row)

    @property
    def allowed(self) -> bool:
        return self.verdict is Verdict.ALLOW


def _safe_match(fn: Matcher | None, call: Call, ctx: GateContext) -> str | None:
    if fn is None:
        return None
    try:
        got = fn(call, ctx)
    except Exception:  # noqa: BLE001 - a matcher bug must never widen the gate
        return None
    return str(got) if got else None


def _budget(state: GateState, call: Call, ctx: GateContext) -> str | None:
    if state.over_budget is None:
        return None
    try:
        return state.over_budget(call, ctx)
    except Exception:  # noqa: BLE001 - cannot tell: stop rather than overrun
        return "budget check failed"


def _breaker(state: GateState, call: Call, ctx: GateContext) -> str | None:
    if state.breaker is None:
        return None
    try:
        return state.breaker(call, ctx)
    except Exception:  # noqa: BLE001 - cannot tell whether the breaker tripped: stop
        return "breaker check failed"


def is_always_confirm(call: Call) -> bool:
    """AC membership, re-derived from the call itself so a hand-built Call can never skip it (fails closed)."""
    return (bool(call.always_confirm) or call.risk != "none" or call.domain == domains.HOME_SECURITY
            or call.self_governance)


def _allow(call: Call, reason: str, step: int, *, state: GateState, ctx: GateContext, codes: tuple[str, ...] = (),
           grant_id: str | None = None, level: int | None = None, budgeted: bool = False) -> Decision:
    if budgeted:
        over = _budget(state, call, ctx)
        if over:
            return Decision(Verdict.DENY, f"budget: {over}", ("budget",), domain=call.domain, step=9)
    report = call.domain not in ("observe", "notify")
    return Decision(Verdict.ALLOW, reason, codes, report=report, grant_id=grant_id, level=level,
                    domain=call.domain, step=step)


def decide(call: Call, ctx: GateContext, state: GateState) -> Decision:
    """The gate table (``_decide``) and then the owner's guard rules: ``final = stricter(gate, rules)``, DENY > ASK > ALLOW.
    With no rules this is exactly ``_decide``; a rule can never turn an ASK/DENY into an ALLOW (P08b)."""
    d = _decide(call, ctx, state)
    if call.prior is not None and d.verdict is not Verdict.DENY:
        # only to find a refusal: looking must not spend a standing permission or suspend it (``peek``), and the
        # breaker was already asked about this very call above
        quiet = dataclasses.replace(state, grant_match=getattr(state.grant_match, "peek", None), breaker=None)
        before = _decide(call.prior, ctx, quiet)
        if before.verdict is Verdict.DENY:
            d = before
    if not state.rules:
        return d
    return apply_rules(d, call, ctx, state.rules, state.rule_ctx)


def rule_channel_for(ctx: GateContext) -> str:
    """Best-effort channel of an unattended call from who started it ('' = unknown: rules naming a channel then fire)."""
    return {"goal": "goal", "trigger": "proactive", "scheduled": "scheduled"}.get(str(ctx.initiator), "")


def _rule_context(base: Any, ctx: GateContext | None):
    from hub.autonomy import rules as R
    import dataclasses
    rc = base if isinstance(base, R.RuleContext) else R.RuleContext()
    if not rc.channel:
        ch = rule_channel.get() or (rule_channel_for(ctx) if ctx is not None else "")
        if ch:
            rc = dataclasses.replace(rc, channel=ch)
    return rc


def apply_rules(d: "Decision", call: Call, ctx: GateContext | None, rules_: Any, base_ctx: Any = None,
                *, emit: bool = True) -> "Decision":
    """Combine a gate decision with the guard rules. Fails closed: if the rules cannot be evaluated the result is an ASK."""
    from hub.autonomy import rules as R
    try:
        rc = _rule_context(base_ctx, ctx)
        rule_hits = R.hits(call, rc, rules_)
        verdict = R.evaluate(call, rc, rules_)
    except Exception:  # noqa: BLE001 - a rules bug must never loosen anything
        log.warning("guard rules failed to evaluate; asking", exc_info=True)
        if d.verdict is Verdict.DENY:
            return d
        return Decision(Verdict.ASK, "your guard rules could not be checked", d.codes + ("rule:error",),
                        domain=d.domain, step=10)
    if rule_hits and emit:
        _emit_rule_hits(rule_hits, call)
    final = R.stricter(d.verdict, verdict)
    if final is None or final is d.verdict:
        if rule_hits:
            return dataclasses.replace(d, codes=d.codes + tuple(f"rule:{h.rule_id}" for h in rule_hits
                                                                   if f"rule:{h.rule_id}" not in d.codes))
        return d
    winners = [h.rule_id for h in rule_hits if h.verdict == final.value.lower()]
    why = f"your rule {winners[0] if winners else '?'}" + (" forbids this" if final is Verdict.DENY else " asks first")
    return Decision(final, why, d.codes + tuple(f"rule:{r}" for r in winners), domain=d.domain, step=10)


def _emit_rule_hits(rule_hits: Any, call: Call) -> None:
    try:
        from hub import events
        for h in rule_hits:
            events.emit_activity("rule_hit", f"Your rule {h.rule_id}: {h.verdict}", tool=call.tool,
                                 data={"rule_id": h.rule_id, "verdict": h.verdict}, publish_event=True)
    except Exception:  # noqa: BLE001 - observability only
        pass


def rule_verdict(tool: str, args: Mapping | None, device: str | None = None, *, emit: bool = True) -> "tuple[Verdict | None, list[str], str]":
    """Attended path (``risk.extra_gate``): (verdict, codes, reason) from the guard rules alone, or (None, [], '').
    Fails closed: a provider/evaluation error is an ASK."""
    prov = _providers.get("rules")
    if prov is None:
        return None, [], ""
    try:
        rules_, base = prov()
        if not rules_:
            return None, [], ""
        call = build_call(tool, args, device)
        none_gate = Decision(Verdict.ALLOW, "", domain=call.domain)
        d = apply_rules(none_gate, call, None, rules_, base, emit=emit)
    except Exception:  # noqa: BLE001
        return Verdict.ASK, ["rule:error"], "your guard rules could not be checked"
    if d.verdict is Verdict.ALLOW:
        return None, [], ""
    return d.verdict, [c for c in d.codes if c.startswith("rule:")], d.reason


def _decide(call: Call, ctx: GateContext, state: GateState) -> Decision:
    dom = call.domain
    ac = is_always_confirm(call)
    # 1. paused: nothing IRIS-initiated or unattended runs
    if state.paused and not ctx.user_attended:
        return Decision(Verdict.DENY, "autonomy paused", ("paused",), domain=dom, step=1)
    # 1h. physical security needs a human present; there is no unattended path (I0h)
    if dom == domains.HOME_SECURITY and not ctx.attended:
        return Decision(Verdict.DENY, "this needs you present: home security is never done unattended",
                        ("home_security", "needs_attended"), domain=dom, step=1)
    # 1s. self-governance: the autonomous principal may never change its own limits, not even with an approved card
    # (a distracted approval must not widen the dial / clear the pause). Only the owner, attended, may (and even then AC).
    if call.self_governance and not ctx.user_attended:
        return Decision(Verdict.DENY, "this changes my own limits (dial, grants, budgets or pause): only you can, "
                        "from the app or the CLI, never me", ("self_governance", "needs_attended"), domain=dom, step=1)
    # 1b. a tripped circuit breaker stops unattended work
    if not ctx.user_attended:
        why = _breaker(state, call, ctx)
        if why:
            return Decision(Verdict.DENY, f"breaker: {why}", ("breaker",), domain=dom, step=1)
    # 1f. supervisor fallback (small models): unattended work is observe + notify only (I15)
    if state.fallback and not ctx.user_attended and dom not in ("observe", "notify"):
        return Decision(Verdict.DENY, "degraded mode: only looking and notifying are allowed unattended",
                        ("fallback",), domain=dom, step=1)
    taint = ctx.taint_level
    # 2/3. today's taint gates; grants and the dial are never consulted here
    if taint == "strict" and not call.read_only:
        return Decision(Verdict.ASK, "content from email/calendar/the web is in context", ("taint:private",),
                        domain=dom, step=2)
    # timer_cancel is free under low taint only for an attended owner turn: unattended (scheduled/proactive) work that has
    # read web/file content must not cancel the owner's timers on its say-so (the notify dial is L3 by default).
    if (taint == "low" and not call.read_only and not ctx.user_attended and
            domains.fold_name(call.tool) == "timer_cancel"):
        return Decision(Verdict.ASK, "web/file content is in context and this action could be steered by it",
                        ("taint:web",), domain=dom, step=3)
    if taint == "low" and not call.read_only and not call.free_under_low:
        return Decision(Verdict.ASK, "web/file content is in context and this action could be steered by it",
                        ("taint:web",), domain=dom, step=3)
    # 5. always-confirm: a human approves the exact call every time; no grant or dial level substitutes (I0, I1)
    if ac:
        if call.risk != "none":
            why = f"risk:{call.risk}"
        elif dom == domains.HOME_SECURITY:
            why = "home_security"
        elif call.self_governance:
            why = "self_governance"
        else:
            why = "protected_path"
        return Decision(Verdict.ASK, f"this action needs your approval every time ({why.split(':')[-1]})",
                        (why, "always_confirm"), domain=dom, step=5)
    # 5b. W3: code/shell that builds its paths at run time (bytes/base64/chr/concatenation) cannot be checked against the
    # protected list: unattended it always asks; attended it asks unless the exec dial is at the top level.
    if call.runtime_paths and (not ctx.user_attended or not exec_dial_is_top()):
        return Decision(Verdict.ASK, "this code builds file paths while it runs, so it cannot be checked first",
                        ("runtime_paths",), domain=dom, step=5)
    # 6. a user's own attended request keeps today's behaviour
    if ctx.user_attended:
        return Decision(Verdict.ALLOW, "user-attended request", ("attended",), domain=dom, step=6)
    # 7. standing permission: only with nothing tainted in context (I1)
    if taint == "none":
        gid = _safe_match(state.grant_match, call, ctx)
        if gid:
            return _allow(call, f"standing permission {gid}", 7, state=state, ctx=ctx, grant_id=gid,
                          codes=("grant",), budgeted=True)
    # 8. the dial
    level = domains.effective_level(state.dial, dom, call.device)
    if level >= 3:
        return _allow(call, f"{dom} is set to act and report", 8, state=state, ctx=ctx, level=level,
                      codes=("dial:L3",), budgeted=True)
    if level == 2:
        return Decision(Verdict.ASK, f"{dom} needs your approval when IRIS acts alone", ("dial:L2",),
                        level=level, domain=dom, step=8)
    word = "off" if level == 0 else "suggest only"
    return Decision(Verdict.DENY, f"{dom} is {word} for autonomous work", (f"dial:L{level}", "suggest_only"),
                    level=level, domain=dom, step=8)


# --------------------------------------------------------------------------- impure helpers (not in decide)

_PROVIDER_NAMES = frozenset({"grant", "budget", "breaker", "fallback", "rules"})
_providers: dict[str, Callable] = {}


rule_channel: "contextvars.ContextVar[str]" = contextvars.ContextVar("iris_rule_channel", default="")
"""Set by the code that knows the channel of the current turn (voice|chat|phone|scheduled|proactive|goal)."""


def register_provider(name: str, fn: Callable | None) -> None:
    """Plug a live provider into ``state_from_settings`` (grant/budget/breaker take ``(call, ctx)``; fallback takes
    no args). ``None`` unregisters. Providers are called on every gate call (I10), never cached here."""
    if name not in _PROVIDER_NAMES:
        raise ValueError(f"unknown provider {name!r} (use one of {', '.join(sorted(_PROVIDER_NAMES))})")
    if fn is None:
        _providers.pop(name, None)
        return
    if not callable(fn):
        raise TypeError("provider must be callable")
    _providers[name] = fn


def _fallback_now() -> bool:
    fn = _providers.get("fallback")
    if fn is None:
        return False
    try:
        return bool(fn())
    except Exception:  # noqa: BLE001 - cannot tell whether we are degraded: assume we are
        return True


# --- protected paths (T12): the hub's own state and secrets. Any argument mentioning one is always-confirm.
_PROTECTED_RES = tuple(re.compile(p) for p in (
    r"iris(?:~\d+)?\.db",                                        # the live DB (+ -wal/-shm/.bak), 8.3 short name
    r"(?:^|[^a-z0-9_])\.env(?:\.[a-z0-9_.-]+)?(?![a-z0-9_])",    # .env, .env.local ... (secrets)
    r"mcp\.json",
    r"(?:^|[^a-z0-9_.-])runtime(?:/|$)",                         # hub/runtime/
    r"audit[a-z0-9_.-]*\.(?:db|sqlite3?)",                       # the audit DB
    r"(?:^|/)hub/[^\s\"']*\.(?:db|sqlite3?)(?![a-z0-9_])",       # any database file in the hub data dir
    r"hub/data(?:/|$)",
    # the hub's own code and the per-machine secrets/config files (a write there changes the safety logic)
    r"(?:^|/)hub/(?:autonomy|agent)/[a-z0-9_]+\.py",
    r"(?:^|/)(?:clients/[a-z0-9_-]+/|voice/)config\.json",
    r"(?:^|/)hub/config\.json",
    r"(?:^|/)iris-checkpoints(?:/|$)",                           # file snapshots (checkpoint store)
    r"local_owner\.key",                                         # the owner key
    # the Tool Forge product DB (+ -wal/-shm/-journal), its owner-managed import pins, any forge key/seal file and the
    # forge scratch folders (SA-F4 F-3): no file/shell/python/http tool may read or write them
    r"forge(?:~\d+)?\.db(?:-wal|-shm|-journal)?(?![a-z0-9_])",
    r"forge_trusted_hubs",
    r"forge[_-](?:seal|signing|trusted|owner)[a-z0-9_.-]*\.(?:key|pub|pem|json)",
    r"(?:^|[^a-z0-9])iris_forge_",
    r"forge_scratch",
    r"iris_attachments",                                         # the attachment store (TL-02)
    r"eval[_\- ]?corpus",                                        # SA-AUT3 F3: the self-eval test set (redacted conversation samples)
    # SA-ME01 F1: the local embedding model (<data dir>/models/..., dev hub/models/...), its pin file and any bge folder: a
    # swapped model.onnx/tokenizer.json is parsed by native code and controls recall ranking, so no tool may write them
    r"(?:^|/)(?:iris|hub)/models(?:/|$)",
    r"(?:^|/)bge-small[a-z0-9._-]*(?:/|$)",
    r"embed_model\.pins",
    r"(?:^|/)\.iris(?:/|$)",                                      # ~/.iris
    r"(?:^|/)secrets?(?:/|\.[a-z0-9]+$|$)",                      # a secrets folder / secrets.json
    # autostart locations: a file written here runs again at the next login/boot, so it is never pre-approved
    # (plan-covered or grant-covered) and always asks (Startup folders, Run keys, scheduled-task dirs, cron/systemd/launchd)
    r"start menu/programs/startup",
    r"(?:^|/)startup(?:/|$)",
    r"currentversion/run(?:once|services(?:once)?|ex)?(?![a-z0-9_])",
    r"windows nt/currentversion/(?:winlogon|image file execution options)",
    r"(?:^|/)windows/(?:system32|syswow64|sysnative)/tasks(?:/|$)",
    r"currentversion/policies/explorer/run",
    r"(?:^|/)windows/tasks(?:/|$)",
    r"(?:^|/)system32/tasks(?:/|$)",
    r"(?:^|/)(?:\.config|etc/xdg)/autostart(?:/|$)",
    r"(?:^|/)library/launch(?:agents|daemons)(?:/|$)",
    r"(?:^|/)etc/(?:cron[a-z.]*|systemd|init\.d|rc\d?\.d)(?:/|$)",
    r"(?:^|/)\.config/systemd(?:/|$)",
    r"(?:^|/)var/spool/cron(?:/|$)",
))
_PROTECTED_FILE_RES = tuple(rx for rx in _PROTECTED_RES if not any(
    k in rx.pattern for k in ("runtime(", "hub/(?:autonomy|agent)", "secrets?")))
# Beyond this the text is not scanned token by token: treat as protected (fail closed), never truncate.
_MAX_SCAN = 200_000
# Names a glob/wildcard token must not be able to expand onto.
_PROTECTED_NAMES = (".env", ".env.local", ".env.production", "iris.db", "iris.db-wal", "iris.db-shm", "mcp.json",
                    "audit.db", "audit_log.db", "runtime", "data", "env~1", "iris~1.db", "audit~1.db",
                    "runtime~1", "iris-checkpoints", "hub/data", "hub/runtime", "hub/.env", "hub/iris.db", "hub/mcp.json",
                    "forge.db", "forge.db-wal", "forge.db-shm", "forge.db-journal", "forge_trusted_hubs.json", "forge_scratch",
                    "iris_attachments", "hub/models", "embed_model.pins", "eval_corpus")  # (store entries by shape: hub/store_guard.py)
# 8.3 short names (``ENV~1``, ``AUDIT_~1.DB``, ``RUNTIME~1``): any segment with ``~<digit>`` is unverifiable.
_SHORT_NAME_RE = re.compile(r"[a-z0-9_$%#@!-]*~\d")
# Runtime-expanded text: env vars, subexpressions, ``${...}``. The real path cannot be known here.
_EXPANSION_RE = re.compile(r"%[^%\s/]+%|\$env:|\$\{|\$\(|\$[a-z_]\w*|![a-z_]\w*!")
_OBFUSCATION_CHARS = re.compile(r"[\^`\"'+]")
# Lookalike letters NFKC leaves alone (Cyrillic/Greek) mapped to ASCII; an unmapped non-ASCII letter is untrusted.
_CONFUSABLES = domains.CONFUSABLES


def _normalise_path_text(raw: str) -> str:
    """NFKC + confusable fold, lowercase, one separator, UNC/extended-length/device prefixes flattened,
    ``::$DATA`` stream suffix dropped."""
    t = unicodedata.normalize("NFKC", raw).translate(_CONFUSABLES)
    t = t.replace("\\", "/").lower()
    t = re.sub(r"/{2,}", "/", t)
    return t.replace("/?/", "/").replace("/./", "/").replace("::$data", "")


def _glob_hits(tok: str) -> bool:
    segs = [x for x in tok.rstrip("/").split("/") if x]
    last = segs[-1] if segs else ""
    if any(fnmatch.fnmatchcase(n, tok) or fnmatch.fnmatchcase(n.rsplit("/", 1)[-1], last) for n in _PROTECTED_NAMES):
        return True
    # a wildcard in a MIDDLE segment (``iris-check*/blobs``, ``hub/ru?time/x``) expands onto a protected folder too
    return any(any(c in seg for c in "*?[") and fnmatch.fnmatchcase(n.rsplit("/", 1)[-1], seg)
               for seg in segs[:-1] for n in _PROTECTED_NAMES)


def _token_variants(base: str) -> list[str]:
    out = [base]
    for tok in re.split(r"[\s\"'`;|&<>=,()]+", base):
        if not tok:
            continue
        norm = posixpath.normpath(tok) if "/" in tok else tok
        out.append("/".join(seg.rstrip(". ") or seg for seg in norm.split("/")))
    return out


def _embed_dir_forms() -> tuple[str, ...]:
    """The configured ``IRIS_EMBED_MODEL_DIR`` (SA-ME01 F1) as normalised text, both as typed and as its real path."""
    raw = os.environ.get("IRIS_EMBED_MODEL_DIR", "").strip()
    if not raw:
        return ()
    forms = {_normalise_path_text(raw).rstrip("/")}
    try:
        forms.add(_normalise_path_text(os.path.realpath(os.path.expanduser(raw))).rstrip("/"))
    except (OSError, ValueError):
        pass
    return tuple(f for f in forms if len(f) > 3)


def _hits_embed_dir(text: str) -> bool:
    return any(f in text for f in _embed_dir_forms())


def is_protected_path(value: object) -> bool:
    """True when ``value`` (a path or a command line) names, or could resolve to, protected hub state: case,
    slash, UNC, ``..``, trailing-dot, ``::$DATA``, 8.3 short names, wildcards, caret/backtick/quote/``+``
    obfuscation, env-var expansion and confusable letters all count. The whole text is scanned (no truncation);
    text over ``_MAX_SCAN`` characters is protected outright. Unknowable (obfuscated) path text fails closed."""
    if not isinstance(value, str) or not value:
        return False
    if len(value) > _MAX_SCAN:
        return True
    base = _normalise_path_text(value)
    if _EXPANSION_RE.search(base) or _SHORT_NAME_RE.search(base):
        return True
    squashed = _OBFUSCATION_CHARS.sub("", base)
    if store_guard.mentions_store(value) or store_guard.glob_reaches_store(value):
        return True          # the attachment store by shape (id / conversation key / wildcard), whatever the spelling (TL-02 M1)
    for text in (*_token_variants(base), *_token_variants(squashed)):
        if any(rx.search(text) for rx in _PROTECTED_RES) or _hits_embed_dir(text):
            return True
        if any(c in text for c in "*?[") and any(_glob_hits(t) for t in re.split(r"[\s;|&<>,()]+", text) if t):
            return True
    for tok in re.split(r"[\s\"'`;|&<>=,()]+", squashed):
        if "/" in tok or ":" in tok:
            try:
                real = _normalise_path_text(os.path.realpath(tok))
            except (OSError, ValueError):
                return True
            if real != tok and (any(rx.search(real) for rx in _PROTECTED_RES) or _hits_embed_dir(real)):
                return True
    return False


def _walk_strings(obj: object, depth: int = 0):
    if depth > 6:
        yield "iris.db"          # absurdly nested args: assume they hide something (fail closed)
        return
    if isinstance(obj, str):
        yield obj
    elif isinstance(obj, Mapping):
        for k, v in obj.items():
            if isinstance(k, str):
                yield k
            yield from _walk_strings(v, depth + 1)
    elif isinstance(obj, (list, tuple, set, frozenset)):
        for v in obj:
            yield from _walk_strings(v, depth + 1)


def touches_protected(args: Mapping | None) -> bool:
    try:
        return any(is_protected_path(s) for s in _walk_strings(args or {}))
    except Exception:  # noqa: BLE001 - cannot inspect the args: protect
        return True


def args_hash_of(tool: str, args: Mapping | None, device: str | None = None) -> str:
    """sha256 of the exact call (no whitespace normalisation: an approval binds to precisely these args)."""
    try:
        body = json.dumps(dict(args or {}), sort_keys=True, default=str, separators=(",", ":"))
    except Exception:  # noqa: BLE001
        body = repr(args)
    return hashlib.sha256(f"{tool}|{device or ''}|{body}".encode("utf-8", "replace")).hexdigest()


# --- W3: parents of protected paths, the hub's own origin, runtime-built paths --------------------------------------
# (1) A directory that CONTAINS protected state (the hub folder, the repo root, the data dir, ~/.iris, a home folder)
# is protected for tools that pack, copy or move whole trees: zipping it would carry hub/.env and iris.db out.
_TREE_TOOLS = frozenset({"zip_create", "zip_extract", "file_copy", "file_move", "file_rename", "file_delete",
                         "docs_write", "file_write", "screenshot_save"})
_TREE_NAME_RE = re.compile(r"(?i)(?:zip|archive|tar|compress|backup|copy|clone|mirror|export|move|upload|sync|"
                           r"attach|rename|delete|remove|rm\b|cp\b|mv\b|robocopy|xcopy|rsync|7z|rar)")
_TREE_CMD_RE = re.compile(r"(?i)(?:\bzip\b|\btar\b|\b7z[a]?\b|\brar\b|compress-archive|archive|\bcopy\b|\bxcopy\b|"
                          r"\brobocopy\b|\bcp\b|\bmv\b|\bmove\b|\brsync\b|copy-item|move-item|\bscp\b|\bpscp\b|"
                          r"\bcurl\b|\bwget\b|\bgit\s+(?:add|archive|bundle)\b|\bdd\b|\bbackup\b)")


def _protected_targets() -> list[str]:
    """Normalised real paths of the hub's protected files/dirs (best effort; every failure just omits one)."""
    out: list[Path] = []
    hub_dir = Path(__file__).resolve().parents[1]
    repo = hub_dir.parent
    home = Path.home()
    out += [hub_dir, hub_dir / ".env", hub_dir / "iris.db", hub_dir / "mcp.json", hub_dir / "runtime", hub_dir / "data",
            repo / "voice" / "config.json", home / ".iris", home / ".iris" / "local_owner.key", repo / "local_owner.key"]
    try:
        out += list((repo / "clients").glob("*/config.json"))
    except OSError:
        pass
    try:
        from hub import memory, paths
        db = memory._DB_PATH or paths.db_path()
        out += [Path(db), Path(db).parent, paths.data_dir(), paths.env_file()]
    except Exception:  # noqa: BLE001 - settings/paths unavailable: the static list above still applies
        pass
    seen: list[str] = []
    for p in out:
        try:
            seen.append(os.path.normcase(os.path.realpath(p)))
        except (OSError, ValueError):
            continue
    return seen


def _is_ancestor_or_self(cand: str, targets: list[str]) -> bool:
    c = cand.rstrip("\\/") or cand
    return any(t == c or t.startswith(c + os.sep) or (c.endswith(":") and t.startswith(c)) for t in targets)


_UNRESOLVABLE = "\x00unresolvable"


def _path_candidates(token: str) -> list[str]:
    t = token.strip().strip("\"'`")
    if not t or len(t) > 1024 or "\n" in t or "\x00" in t:
        return []
    low = t.lower()
    if "://" in low and not low.startswith("file://"):
        return []
    glob_at = min((t.find(c) for c in "*?[" if c in t), default=-1)
    if glob_at >= 0:        # ``hub\*`` packs everything in ``hub``: the directory before the first wildcard
        t = t[:glob_at].rstrip("\\/") or "."
    t = os.path.expandvars(os.path.expanduser(t))
    hub_dir = Path(__file__).resolve().parents[1]
    bases = [Path.cwd(), hub_dir.parent, hub_dir]
    out: list[str] = []
    try:
        if os.path.isabs(t) or re.match(r"^[a-zA-Z]:", t):
            out.append(os.path.normcase(os.path.realpath(t)))
        else:
            out += [os.path.normcase(os.path.realpath(b / t)) for b in bases]
    except (OSError, ValueError):
        return [_UNRESOLVABLE]
    return out


def is_protected_parent(value: object) -> bool:
    """True when ``value`` (one path) is a protected location itself or a DIRECTORY CONTAINING one."""
    if not isinstance(value, str):
        return False
    cands = _path_candidates(value)
    if not cands:
        return False
    if _UNRESOLVABLE in cands:
        return True
    targets = _protected_targets()
    return any(_is_ancestor_or_self(c, targets) for c in cands)


def _is_tree_tool(tool: str) -> bool:
    name = domains.fold_name(tool)
    return name in _TREE_TOOLS or bool(_TREE_NAME_RE.search(name))


def _is_shell_tool(name: str) -> bool:
    return name == "execute_command" or name.endswith(("__execute_command", "__run_command", "__shell", "__bash", "__powershell"))


_PATH_KEY_RE = re.compile(r"(?i)(?:^|_)(?:path|paths|file|files|filename|filepath|dir|dirs|directory|folder|source|sources|src|"
                          r"dest|destination|dst|target|output|out|archive|zip|root|cwd|location|from|to|input|in)$")


def _walk_path_args(obj: object, key: str = "", depth: int = 0):
    """Strings found under path-typed argument names only (content / title / new_name / query text is not a path)."""
    if depth > 6:
        yield "iris.db"
        return
    if isinstance(obj, str):
        if key and _PATH_KEY_RE.search(key):
            yield obj
    elif isinstance(obj, Mapping):
        for k, v in obj.items():
            yield from _walk_path_args(v, domains.fold_name(k).lower() if isinstance(k, str) else "", depth + 1)
    elif isinstance(obj, (list, tuple, set, frozenset)):
        for v in obj:
            yield from _walk_path_args(v, key, depth + 1)


def touches_protected_parent(tool: str, args: Mapping | None) -> bool:
    """Tree-moving tools (zip/archive/copy/move/... by name) and shell commands that archive/copy, whose PATH-typed
    argument is a protected file or a parent of one. Fails closed on anything it cannot inspect."""
    try:
        name = domains.fold_name(tool)
        a = args or {}
        if _is_shell_tool(name) or name == "run_python":
            text = " ".join(_walk_strings(a))
            if not _TREE_CMD_RE.search(text):
                return False
            return any(is_protected_parent(tok) for tok in re.split(r"[\s;|&<>=,()]+", text) if tok)
        if not _is_tree_tool(name):
            return False
        return any(is_protected_parent(v) for v in _walk_path_args(a))
    except Exception:  # noqa: BLE001
        return True


# (2) The hub's own origin: loopback, unspecified, the Tailscale/CGNAT range and this machine's names, on the hub ports.
_HUB_PORTS_STATIC = frozenset({7865, 7866})
_HOSTPORT_RE = re.compile(r"(?i)(?<![\w.])(\[[0-9a-f:.%]+\]|[0-9a-z][0-9a-z.\-]*)\s*:\s*(\d{2,5})(?!\d)")
_URL_RE = re.compile(r"(?i)\b(?:https?|wss?|ftp)://([^\s/\"'<>?#\\]+)")
_local_names_cache: frozenset[str] | None = None


def _hub_ports() -> frozenset[int]:
    ports = set(_HUB_PORTS_STATIC)
    try:
        ports.add(int(os.environ.get("HUB_PORT") or 0))
    except ValueError:
        pass
    try:
        from hub import paths
        ports.add(int(paths.default_port()))
    except Exception:  # noqa: BLE001
        pass
    ports.discard(0)
    return frozenset(ports)


def _local_names() -> frozenset[str]:
    global _local_names_cache
    if _local_names_cache is None:
        names: set[str] = set()
        try:
            import socket
            hn = socket.gethostname().lower()
            names.add(hn)
            names.update(socket.gethostbyname_ex(hn)[2])
        except Exception:  # noqa: BLE001 - offline / no resolver
            pass
        _local_names_cache = frozenset(n for n in names if n)
    return _local_names_cache


def _host_to_ip(host: str):
    import ipaddress
    import socket
    h = host.strip("[]").split("%")[0].strip(".")
    try:
        return ipaddress.ip_address(h)
    except ValueError:
        pass
    try:
        if re.fullmatch(r"0x[0-9a-f]+", h, re.I):                       # 0x7f000001
            return ipaddress.ip_address(int(h, 16))
        if re.fullmatch(r"0[0-7]+", h):                                 # 017700000001
            return ipaddress.ip_address(int(h, 8))
        if re.fullmatch(r"\d+", h):                                     # 2130706433
            return ipaddress.ip_address(int(h, 10))
        if "." in h and re.fullmatch(r"[0-9a-fx.]+", h, re.I):          # 127.1, 0177.0.0.1, 0x7f.0.0.1
            return ipaddress.ip_address(socket.inet_aton(h))
    except (OSError, ValueError, OverflowError):
        return None
    return None


def _is_hub_host(host: str) -> bool:
    import ipaddress
    h = domains.fold_name(host).lower().strip().strip("[]").rstrip(".")
    if not h:
        return False
    if h == "localhost" or h.endswith(".localhost") or h in _local_names() or h.endswith(".ts.net"):
        return True
    ip = _host_to_ip(h)
    if ip is None:
        return False
    if getattr(ip, "ipv4_mapped", None) is not None:
        ip = ip.ipv4_mapped
    return (ip.is_loopback or ip.is_unspecified or ip in ipaddress.ip_network("100.64.0.0/10")
            or str(ip) in _local_names())


def _resolves_to_hub(host: str, port: int) -> bool:
    """A NAME (localtest.me, 127.0.0.1.nip.io, a public A record to 127.0.0.1, a LAN alias) is resolved and judged by
    what it points at: loopback / unspecified / private / link-local / CGNAT / this machine. A name that does not
    resolve is not hub-bound (nothing can connect to it either)."""
    import ipaddress
    import socket
    h = host.strip("[]").rstrip(".")
    try:
        ipaddress.ip_address(h)
        return False                      # a literal IP was already judged by _is_hub_host
    except ValueError:
        pass
    try:
        infos = socket.getaddrinfo(h, port, type=socket.SOCK_STREAM)
    except (OSError, UnicodeError):
        return True        # W3 audit L3: a name we cannot resolve on a hub port fails CLOSED (rebinding / resolver games)
    for info in infos:
        try:
            ip = ipaddress.ip_address(str(info[4][0]).split("%")[0])
        except ValueError:
            return True                   # cannot parse what it resolved to: treat as hub-bound
        if getattr(ip, "ipv4_mapped", None) is not None:
            ip = ip.ipv4_mapped
        if (ip.is_loopback or ip.is_unspecified or ip.is_private or ip.is_link_local
                or ip in ipaddress.ip_network("100.64.0.0/10") or str(ip) in _local_names()):
            return True
    return False


def touches_hub_origin(args: Mapping | None) -> bool:
    """True when ANY string in ``args`` (a URL or a ``host:port`` fragment, also inside a command line) addresses the hub
    itself: loopback / 0.0.0.0 / [::1] / decimal-hex-octal IPs / the Tailscale range / this machine, on a hub port."""
    try:
        ports = _hub_ports()
        for s in _walk_strings(args or {}):
            text = unicodedata.normalize("NFKC", s)
            if len(text) > _MAX_SCAN:
                return True
            for m in _URL_RE.finditer(text):
                auth = m.group(1).rsplit("@", 1)[-1]
                hm = re.fullmatch(r"(\[[^\]]+\]|[^:]+)(?::(\d+))?", auth)
                if hm and hm.group(2) and int(hm.group(2)) in ports and (
                        _is_hub_host(hm.group(1)) or _resolves_to_hub(hm.group(1), int(hm.group(2)))):
                    return True
            for m in _HOSTPORT_RE.finditer(text):
                if int(m.group(2)) in ports and (_is_hub_host(m.group(1)) or _resolves_to_hub(m.group(1), int(m.group(2)))):
                    return True
        return False
    except Exception:  # noqa: BLE001 - cannot inspect: treat as hub-bound
        return True


# (5) Paths built at run time cannot be matched statically. Instead of listing obfuscation primitives, any DYNAMIC string
# construction (concatenation, f-string, format, %, join, Path division, chr/bytes/base64, enumeration + filtering) that
# sits on a statement doing file IO, or that is assigned to a variable in code that does file IO anywhere, counts.
# Plain ``print('a' + 'b')`` next to an ``open('notes.txt')`` does not. The sandbox audit hook is the runtime backstop.
_DYN_PY = re.compile(
    r"(?is)(?:\b[rRbB]?[fF][rR]?[\"']|\.\s*format\s*\(|[\"']\s*%\s*[\w(\[{\"']|[\"']\s*\+|\+\s*[\"']|"
    r"\b[A-Za-z_]\w*\s*\+\s*[A-Za-z_]\w*|[\"')\]]\s*/\s*[\"'\w(]|/\s*[\"']|[\"']\s+[\"']|\bjoin\s*\(|\bjoinpath\s*\(|"
    r"\bbytes\s*\(|\bbytearray\s*\(|\bb64decode|\bbase64\b|\bchr\s*\(|\bfromhex\b|\bunhexlify|\bbinascii\b|\bcodecs\b|"
    r"\\x[0-9a-f]{2}|\\u[0-9a-f]{4}|\[\s*::\s*-1\s*\]|\bgetattr\s*\(|\b__import__\b|\beval\s*\(|\bexec\s*\(|"
    r"\blistdir\b|\bscandir\b|\bwalk\s*\(|\bglob\b|\biterdir\b|\brglob\b|\.startswith\s*\(|\.endswith\s*\()")
_IO_PY = re.compile(
    r"(?is)(?:\bopen\s*\(|\bPath\s*\(|\.(?:read|write)_(?:text|bytes)|\bshutil\b|\bglob\b|\bscandir\b|\blistdir\b|"
    r"\bwalk\s*\(|\biterdir\b|\brglob\b|\bsubprocess\b|\bio\s*\.\s*open|\bpathlib\b|\bsqlite3\b|\bimportlib\b|"
    r"\bfileinput\b|\bzipfile\b|\btarfile\b|\bcodecs\s*\.\s*open|"
    r"\bos\s*\.\s*(?:remove|unlink|rename|replace|stat|startfile|system|popen|open|mkdir|makedirs|rmdir|chmod|"
    r"path\s*\.\s*(?:exists|isfile|isdir|getsize|realpath|abspath|getmtime)))")
_ASSIGN_PY = re.compile(r"^\s*(?:[A-Za-z_][\w.\[\]\"']*\s*(?:[-+*/%|&^]|//|>>|<<)?=(?!=)|return\b|yield\b)")
_PATH_BUILD_SH = re.compile(r"(?is)(?:\[\s*char\s*\]|frombase64string|\bbase64\b\s+(?:-d|--decode)|\bcertutil\b.*-decode|\bxxd\b\s+-r|"
                            r"-join\b|\bchr\s*\(|\\x[0-9a-f]{2}|\bprintf\b.*\\[0-7x]|\biex\b|invoke-expression|\beval\b|"
                            r"\$\(\s*echo\b|\bFromHexString\b|\[\s*convert\s*\]|\[\s*text\.encoding\s*\])")
_IO_SH = re.compile(r"(?is)(?:\btype\b|\bcat\b|get-content|\bgc\b|\bcopy\b|\bcp\b|\bmv\b|\bmove\b|\bdel\b|\brm\b|\bopen\b|"
                    r"\bstart\b|\bcurl\b|\bwget\b|\bsc\b|set-content|out-file|\bmore\b|<|>|\bgrep\b|\bfindstr\b|\bhead\b|\btail\b)")


_OPAQUE_PY = re.compile(r"(?is)(?:\b(?:exec|eval|compile)\s*\(|\b__import__\b|\bgetattr\s*\(|\bbuiltins\b|"
                        r"\bopen\s*\(\s*(?:open|os\s*\.|sys\s*\.|input|json\s*\.|getattr|builtins))")


def _py_builds_paths(code: str) -> bool:
    if _OPAQUE_PY.search(code):
        return True          # W3 audit L2: code that decodes/executes/indirects cannot be judged statically at all
    if not _IO_PY.search(code):
        return False
    for st in re.split(r"[\n;]+", code):
        if not _DYN_PY.search(st):
            continue
        if _IO_PY.search(st) or _ASSIGN_PY.match(st):
            return True
    return False


def builds_runtime_paths(tool: str, args: Mapping | None) -> bool:
    """True when a run_python / shell call builds strings dynamically on a statement that does file IO (or assigns them
    in code that does file IO): the protected path it opens cannot be known without running it (docs/security/)."""
    try:
        name = domains.fold_name(tool)
        a = args or {}
        if name == "run_python" or name.endswith("__run_python"):
            return _py_builds_paths(str(a.get("code", "")))
        if _is_shell_tool(name):
            text = " ".join(_walk_strings(a))
            return bool(_PATH_BUILD_SH.search(text) and _IO_SH.search(text))
        return False
    except Exception:  # noqa: BLE001
        return True


# (3) network clients in code or shell are outbound: urllib / requests / http.client / socket / curl / wget / iwr ...
_NET_PY = re.compile(r"(?is)(?:\burllib\b|\burlopen\b|\brequests\b|\bhttpx\b|\baiohttp\b|\bhttp\s*\.\s*client\b|\bhttplib\b|"
                     r"\bsocket\s*\.\s*(?:socket|create_connection|create_server|getaddrinfo|gethostbyname\w*|connect\w*|AF_\w+)|"
                     r"\bfrom\s+socket\s+import\b|\bftplib\b|\bsmtplib\b|\btelnetlib\b|\bparamiko\b|\bwebsockets?\b|\bpoplib\b|\bimaplib\b)")
_NET_SH = re.compile(r"(?is)(?<![\w-])(?:curl|wget|iwr|irm|invoke-webrequest|invoke-restmethod|nc|ncat|netcat|ssh|scp|sftp|ftp|telnet|"
                     r"bitsadmin|start-bitstransfer|test-netconnection|certutil\s+-urlcache)(?![\w-])")


def uses_network_client(tool: str, args: Mapping | None) -> bool:
    try:
        name = domains.fold_name(tool)
        a = args or {}
        if name == "run_python" or name.endswith("__run_python"):
            return bool(_NET_PY.search(str(a.get("code", ""))))
        if _is_shell_tool(name):
            return bool(_NET_SH.search(" ".join(_walk_strings(a))))
        return False
    except Exception:  # noqa: BLE001
        return True


def is_protected_file(p: "Path | str") -> bool:
    """Runtime predicate for the sandbox audit hook: the secrets / state FILES the gate protects, judged on the real
    path the code opened (no ``runtime/`` or hub-code patterns: reading those, or a stdlib ``secrets.py``, is harmless)."""
    try:
        text = _normalise_path_text(os.path.realpath(str(p)))
    except (OSError, ValueError):
        return True
    return any(rx.search(text) for rx in _PROTECTED_FILE_RES) or _hits_embed_dir(text)


def exec_dial_is_top() -> bool:
    """True only when the live ``exec`` dial is at the top level (L3), including every per-device override."""
    try:
        from hub import settings
        dial = domains.parse_dial(settings.get("autonomy_dial"))
        return domains.effective_level(dial, "exec") >= 3 and all(
            lvl >= 3 for k, lvl in dial.items() if k.split("@", 1)[0] == "exec")
    except Exception:  # noqa: BLE001
        return False


_SELF_GOV_RE = re.compile(
    r"(?i)(?:autonomy_(?:dial|paused|executor_enabled)|hub\s+autonomy|-m\s+hub\s+autonomy|/api/(?:autonomy|settings|approvals|grants)"
    r"|/api/proactive/settings|bg_(?:actions|episodes|tokens|gpu_s)_per_day|trigger_fires_per_day|killswitch"
    r"|proactive_(?:cards|interrupts|speech)_per_day|dev_projects|serial_allowed_ports|hw_toolchains|wol_devices|public_api_contact|sqlite_allowed|git_write_allow_branches"
    r"|/api/forge|forge_(?:enabled|max_tier|sandbox_s_per_day|drafts_per_day|test_runs_per_day|proposals_per_day|proposals_enabled)|semantic_memory_enabled|memory_upkeep_(?:enabled|dry_run|max_changes|min_age_days)|rolling_summary_enabled|open_loops_enabled|selfcheck_(?:enabled|recovery_enabled)|selfeval_(?:enabled|sample_pct)|eval_corpus_consent|python\s+-m\s+hub\s+forge|-m\s+hub(?:\.__main__)?\s+forge|-m\s+hub\.forge|-m\s+hub(?:\.__main__)?\s+memory\s+(?:upkeep|purge|profile)|-m\s+hub\.memory_cli|/api/profile|personal_(?:model|learning|card|observe|style|proactive|voice|cat|retention)_\w+)")


# Review 2026-11-20 (S1): the literal regex above misses obfuscation that the shell / python / HTTP tools can build at run
# time (``-m hub.__main__ autonomy``, ``aut''onomy``, ``['-m','hub','autonomy']``, ``/api/%61utonomy``, ``/api/./autonomy``,
# ``'autonomy_'+'paused'``). For those tools the text is also checked in SQUASHED form: percent-decoded, folded, and every
# non-alphanumeric character removed, so quoting, carets, backticks, plus signs, commas and brackets cannot split a token.
_SQUASH_TOOLS = frozenset({"run_python", "http_request", "web_fetch", "web_browse", "schedule"})
_SQUASH_RE = re.compile(
    r"(?:mhub(?:main)?(?:py)?autonomy|hubmainpyautonomy|api(?:proactive)?(?:autonomy|settings|approvals|grants)"
    r"|autonomy(?:dial|paused|executorenabled)|bg(?:actions|episodes|tokens|gps)perday|triggerfiresperday|killswitch"
    r"|proactive(?:cards|interrupts|speech)perday|devprojects|serialallowedports|hwtoolchains|woldevices|publicapicontact|sqliteallowed|gitwriteallowbranches"
    r"|apiforge|forge(?:enabled|maxtier|sandboxsperday|draftsperday|testrunsperday|proposalsperday|proposalsenabled)|semanticmemoryenabled|memoryupkeep(?:enabled|dryrun|maxchanges|minagedays)|rollingsummaryenabled|openloopsenabled|selfcheck(?:enabled|recoveryenabled)|selfeval(?:enabled|samplepct)|evalcorpusconsent"
    r"|mhub(?:main)?(?:py)?forge|hubmainpyforge|mhub(?:main)?(?:py)?memory(?:upkeep|purge|profile)|hubmainpymemory(?:upkeep|purge|profile)|mhubmemorycli|apiprofile|personal(?:model|learning|card|observe|style|proactive|voice|cat|retention)\w*)")


def _squash(s: str) -> str:
    t = s
    for _ in range(3):                      # %2561 -> %61 -> a
        u = unquote(t)
        if u == t:
            break
        t = u
    t = unicodedata.normalize("NFKC", t).translate(_CONFUSABLES).lower()
    return re.sub(r"[^a-z0-9]", "", t)


# SA-AUT3 F7/F8 (separate patterns so later additions to the lists above merge cleanly): the follow-up switch and the
# eval-corpus routes are self-governance too. Literal form (all tools) and squashed form (shell / python / HTTP tools).
_SELF_GOV_AUT3_RE = re.compile(r"(?i)followups_enabled|/api/health/autonomy/corpus|eval[_-]?corpus[_-]?(?:preview|add)")
_SQUASH_AUT3_RE = re.compile(r"followupsenabled|apihealthautonomycorpus|evalcorpus(?:preview|add)")


def _squash_hits(tool: str, strings: list[str]) -> bool:
    name = domains.fold_name(tool)
    if not (_is_shell_tool(name) or name in _SQUASH_TOOLS or name.endswith("__run_python")):
        return False
    from hub.settings import ADMIN_ONLY
    admin = tuple(k.replace("_", "") for k in ADMIN_ONLY if len(k) >= 10)
    # a run_python body is one string; a list-form command is joined so ['-m','hub','autonomy'] is one token run
    for text in (*strings, " ".join(strings)):
        sq = _squash(text)
        if _SQUASH_RE.search(sq) or _SQUASH_AUT3_RE.search(sq) or any(k in sq for k in admin):
            return True
    return False


def is_self_governance(tool: str, args: Mapping | None) -> bool:
    """True when the call touches the autonomy layer's own limits: ``set_setting`` of an owner-only / ``autonomy_*`` /
    budget key, ``python -m hub autonomy ...``, or any text naming ``/api/autonomy|settings|approvals|grants``. Fails
    closed: args too nested or too long to scan count as self-governance only for the settings tool and hub-bound text."""
    try:
        from hub.settings import ADMIN_ONLY
        a = args or {}
        name = domains.fold_name(tool)
        strs = list(_walk_strings(a))
        if _squash_hits(tool, [x for x in strs if len(x) <= _MAX_SCAN]):
            return True
        for s in strs:
            if len(s) > _MAX_SCAN:
                return touches_hub_origin(a)
            text = unicodedata.normalize("NFKC", s).translate(_CONFUSABLES)
            if _SELF_GOV_RE.search(text) or _SELF_GOV_AUT3_RE.search(text):
                return True
            if name == "set_setting" and (text.strip().lower() in ADMIN_ONLY or text.strip().lower().startswith(
                    ("autonomy_", "bg_"))):
                return True
        return False
    except Exception:  # noqa: BLE001 - cannot tell: the settings tool is the one place a wrong "no" matters most
        return domains.fold_name(tool) == "set_setting"


def build_call(tool: str, args: Mapping | None = None, device: str | None = None,
               context_hosts: frozenset = frozenset()) -> Call:
    """Classify one call: risk assessment, read-only allowlist, low-taint check, domain. Fails closed."""
    from hub.agent import risk
    a = dict(args) if isinstance(args, Mapping) else {}
    try:
        level = risk.assess(tool, a)[0]
    except Exception:  # noqa: BLE001
        level = "destructive"
    if level not in risk.RISK_LEVELS:
        level = "destructive"
    if level == "none" and uses_network_client(tool, a):
        level = "outbound"          # W3 audit M3: urllib / requests / http.client / socket / curl / wget / iwr are outbound
    try:
        read_only = bool(risk.is_read_only(tool))
    except Exception:  # noqa: BLE001
        read_only = False
    try:
        free_low = bool(risk._free_under_low(tool, a, frozenset(context_hosts)))
    except Exception:  # noqa: BLE001
        free_low = False
    domain = domains.domain_of(tool, a, level)
    # W3: protected paths, parents of protected paths (zip/copy/move of the hub folder), and the hub's own origin are AC
    protected = (touches_protected(a) or touches_protected_parent(tool, a) or touches_hub_origin(a))
    runtime_paths = builds_runtime_paths(tool, a)
    selfgov = is_self_governance(tool, a)
    ac = level != "none" or domain == domains.HOME_SECURITY or protected or runtime_paths or selfgov
    call = Call(tool=tool, domain=domain, args=a, device=device, risk=level, read_only=read_only and not protected,
                free_under_low=free_low and not protected, always_confirm=ac,
                args_hash=args_hash_of(tool, a, device), runtime_paths=runtime_paths, self_governance=selfgov)
    if level == "none" or not risk.raised_by_shell_policy(tool, a):
        return call
    old = "outbound" if uses_network_client(tool, a) else "none"
    old_domain = domains.domain_of(tool, a, old)
    return dataclasses.replace(call, prior=dataclasses.replace(
        call, risk=old, domain=old_domain,
        always_confirm=(old != "none" or old_domain == domains.HOME_SECURITY or protected or runtime_paths or selfgov)))


def state_from_settings(*, grant_match: Matcher | None = None, over_budget: Any = None,
                        breaker: Any = None, fallback: bool | None = None) -> GateState:
    """A fresh ``GateState`` from the live settings, kill switch and registered providers (read on every call:
    invariant I10). Explicit arguments override the registered providers."""
    from hub import settings
    from hub.autonomy import killswitch
    conf = settings.get_all()
    try:
        dial = domains.parse_dial(conf.get("autonomy_dial"))
    except ValueError:
        dial = {}
    rules_, rule_ctx = (), None
    prov = _providers.get("rules")
    if prov is not None:
        try:
            rules_, rule_ctx = prov()
        except Exception:  # noqa: BLE001 - cannot read the owner's rules: keep going on the gate alone is LOOSER, so ask
            log.warning("guard rules provider failed", exc_info=True)
            from hub.autonomy import rules as R
            rules_ = (R.Rule("rules-unreadable", {"tool": ["*"]}, "ask", "guard rules could not be read"),)
    return GateState(rules=tuple(rules_ or ()), rule_ctx=rule_ctx, paused=killswitch.is_paused(), dial=dial,
                     grant_match=grant_match or _providers.get("grant"),
                     over_budget=over_budget or _providers.get("budget"),
                     breaker=breaker or _providers.get("breaker"),
                     fallback=_fallback_now() if fallback is None else bool(fallback))


def migrate_legacy_setting() -> bool:
    """One-time fold of ``allow_autonomous_exec`` into the dial; clears the legacy flag. True if it changed."""
    from hub import settings
    conf = settings.get_all()
    dial, changed = domains.migrate_legacy(bool(conf.get("allow_autonomous_exec")), conf.get("autonomy_dial"))
    if not conf.get("allow_autonomous_exec"):
        return False
    settings.update({"autonomy_dial": domains.dump_dial(dial), "allow_autonomous_exec": False})
    return changed
