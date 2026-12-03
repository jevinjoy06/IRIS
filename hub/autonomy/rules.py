"""Owner guard rules (synthesis R6 P08a). Pure: no I/O, no clock, no settings.

A rule is ``{id, when:{...}, then: ask|deny|notify}``. The owner writes "never touch Documents/Finance", "nothing outbound
after 11 pm"; a rule can only make IRIS MORE careful:

  * the schema has no ``allow``: ``validate_rule`` rejects any ``then`` but ask/deny/notify, and ``evaluate`` can only
    return ASK, DENY or None ("no opinion"); ``notify`` never changes a verdict (it only shows up in ``hits``);
  * the caller combines with ``stricter(gate_verdict, rule_verdict)`` (DENY > ASK > ALLOW), so the result is never less
    strict than the gate alone, and an empty rule set returns the gate verdict unchanged.

Fail closed: when a rule names a dimension whose value is unknown (no channel, no house, no clock, a path or URL that
cannot be normalised, code that builds paths at run time) the rule FIRES. Tightening on doubt is always safe; the wiring
chunk (P08b) must supply ``RuleContext`` fields so rules do not fire for want of data.

Matchers reuse ``grants.py`` path and host normalisation (confusables, ``..``, UNC, ADS, 8.3 names handled there).
``hub.autonomy.grants`` is imported only for its pure helpers.
"""
from __future__ import annotations

import fnmatch
import re
import unicodedata
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Iterable, Mapping, Sequence

from hub.autonomy import domains, gate, grants

THEN = ("ask", "deny", "notify")
CHANNELS = frozenset({"voice", "chat", "phone", "scheduled", "proactive", "goal"})
WHEN_KEYS = frozenset({"tool", "domain", "path_glob", "host", "device", "channel", "house", "time_window"})
RULE_KEYS = frozenset({"id", "when", "then", "note", "enabled"})
MAX_RULES = 200
_ID_RE = re.compile(r"[A-Za-z0-9_.:-]{1,64}\Z")
_NAME_RE = re.compile(r"[A-Za-z0-9_.:*-]{1,100}\Z")
_HHMM_RE = re.compile(r"([01]\d|2[0-3]):([0-5]\d)\Z")
_ORDER = {gate.Verdict.ALLOW: 0, gate.Verdict.ASK: 1, gate.Verdict.DENY: 2}


class RuleError(ValueError):
    pass


@dataclass(frozen=True)
class RuleContext:
    """What the rules may look at besides the call. Anything left empty/None is 'unknown' and makes rules on it fire."""
    channel: str = ""                 # voice | chat | phone | scheduled | proactive | goal
    house: str = ""                   # which home the owner is at / the device is in
    device: str = ""                  # the device the request came from (the call's own device is also checked)
    now: datetime | None = None       # local wall-clock time (naive = local)


@dataclass(frozen=True)
class Rule:
    id: str
    when: Mapping[str, Any]
    then: str
    note: str = ""
    enabled: bool = True


@dataclass(frozen=True)
class RuleHit:
    rule_id: str
    verdict: str                      # 'ask' | 'deny' | 'notify'


# ---------------------------------------------------------------------------------------------------- validation

def _fold(s: object) -> str:
    return unicodedata.normalize("NFKC", str(s)).translate(domains.CONFUSABLES).casefold().strip()


def _strs(v: Any, name: str, cap: int = 32) -> list[str]:
    items = [v] if isinstance(v, str) else v
    if not isinstance(items, (list, tuple)) or not items or len(items) > cap:
        raise RuleError(f"{name} must be a string or a non-empty list of up to {cap} strings")
    out = []
    for x in items:
        if not isinstance(x, str) or not x.strip() or len(x) > 500:
            raise RuleError(f"{name} entries must be non-empty strings")
        out.append(x.strip())
    return out


def _validate_when(when: Any) -> dict:
    if not isinstance(when, Mapping) or not when:
        raise RuleError("when must be a non-empty object (a rule with no condition would match everything)")
    unknown = set(when) - WHEN_KEYS
    if unknown:
        raise RuleError(f"unknown when keys: {sorted(map(str, unknown))}")
    out: dict[str, Any] = {}
    for k, v in when.items():
        if k in ("tool", "device", "house"):
            vals = _strs(v, k)
            if k == "tool" and any(not _NAME_RE.match(x) for x in vals):
                raise RuleError("tool names may contain letters, digits and _.:-* only")
            out[k] = vals
        elif k == "domain":
            vals = [x.lower() for x in _strs(v, k)]
            if any(not domains.valid_domain(x) for x in vals):
                raise RuleError("unknown domain")
            out[k] = vals
        elif k == "channel":
            vals = [x.lower() for x in _strs(v, k)]
            if any(x not in CHANNELS for x in vals):
                raise RuleError(f"channel must be one of {sorted(CHANNELS)}")
            out[k] = vals
        elif k == "path_glob":
            vals = _strs(v, k)
            for p in vals:
                _path_root(p)
            out[k] = vals
        elif k == "host":
            vals = [x.lower() for x in _strs(v, k)]
            if any(not re.fullmatch(r"[a-z0-9](?:[a-z0-9.-]{0,251}[a-z0-9])?", x) for x in vals):
                raise RuleError("host must be a bare host name")
            out[k] = vals
        else:  # time_window
            if not isinstance(v, Mapping) or set(v) - {"start", "end", "days"}:
                raise RuleError("time_window is {start:'HH:MM', end:'HH:MM', days?:[0-6]} (0 = Monday)")
            if not (isinstance(v.get("start"), str) and _HHMM_RE.match(v["start"])
                    and isinstance(v.get("end"), str) and _HHMM_RE.match(v["end"])):
                raise RuleError("time_window start and end must be 'HH:MM'")
            if v["start"] == v["end"]:
                raise RuleError("time_window start and end must differ")
            tw: dict[str, Any] = {"start": v["start"], "end": v["end"]}
            if "days" in v:
                d = v["days"]
                if (not isinstance(d, (list, tuple)) or not d
                        or any(not isinstance(x, int) or isinstance(x, bool) or not 0 <= x <= 6 for x in d)):
                    raise RuleError("days must be a non-empty list of 0..6")
                tw["days"] = sorted(set(d))
            out[k] = tw
    return out


def validate_rule(raw: Any) -> Rule:
    """Raises RuleError. No input can produce an allowing rule: ``then`` is closed over ask/deny/notify."""
    if not isinstance(raw, Mapping):
        raise RuleError("a rule is an object")
    unknown = set(raw) - RULE_KEYS
    if unknown:
        raise RuleError(f"unknown rule keys: {sorted(map(str, unknown))}")
    rid = raw.get("id")
    if not isinstance(rid, str) or not _ID_RE.match(rid):
        raise RuleError("id must be 1-64 characters of letters, digits and _.:-")
    then = raw.get("then")
    if not isinstance(then, str) or then.strip().lower() not in THEN:
        raise RuleError("then must be ask, deny or notify (a rule can only tighten)")
    note = raw.get("note", "")
    if not isinstance(note, str) or len(note) > 300:
        raise RuleError("note must be a string up to 300 characters")
    enabled = raw.get("enabled", True)
    if not isinstance(enabled, bool):
        raise RuleError("enabled must be true or false")
    return Rule(rid, _validate_when(raw.get("when")), then.strip().lower(), note, enabled)


def validate_rules(raws: Iterable[Any]) -> list[Rule]:
    rules = [validate_rule(r) for r in raws]
    if len(rules) > MAX_RULES:
        raise RuleError(f"at most {MAX_RULES} rules")
    ids = [r.id for r in rules]
    if len(ids) != len(set(ids)):
        raise RuleError("duplicate rule id")
    return rules


# ---------------------------------------------------------------------------------------------------- matchers
# Each returns True (matches), False (definitely not) or None (cannot tell: the rule fires, fail closed).

def _path_root(pattern: str) -> tuple[str, str]:
    """Owner path pattern -> (normalised root, mode). Unlike a grant this may name a top-level folder (a deny can be broad)."""
    norm = pattern.replace("\\", "/")
    mode = "file"
    if norm.endswith("/**"):
        norm, mode = norm[:-3], "tree"
    elif norm.endswith("/*"):
        norm, mode = norm[:-2], "children"
    if any(c in norm for c in "*?[]"):
        raise RuleError("only a trailing /** or /* wildcard is allowed in path_glob")
    if grants._clean_path(norm) is None:
        raise RuleError("path_glob must be a plain absolute local path (no .., UNC, relative or odd characters)")
    root = grants._real(norm)
    if root is None:
        raise RuleError("path_glob must be a plain absolute local path (no .., UNC, relative or odd characters)")
    return root, mode


def _under(real: str, root: str, mode: str) -> bool:
    base = root.rstrip("/")
    if mode == "file":
        return real == root
    if real == base:
        return mode == "tree"
    return real.startswith(base + "/") and (mode == "tree" or "/" not in real[len(base) + 1:])


def _walk(obj: object, key: str = "", depth: int = 0):
    """(key, string) pairs; absurd nesting yields an un-normalisable path-like marker (fail closed)."""
    if depth > 6:
        yield key, "//deep"
    elif isinstance(obj, str):
        yield key, obj
    elif isinstance(obj, Mapping):
        for k, v in obj.items():
            yield from _walk(v, str(k).lower(), depth + 1)
    elif isinstance(obj, (list, tuple, set, frozenset)):
        for v in obj:
            yield from _walk(v, key, depth + 1)


_CMD_KEYS = frozenset({"command", "cmd", "code", "script", "args", "argv", "shell", "commandline", "line"})
_SHELL_INDIRECTION = re.compile(r"[%$~`]|\.\.|(?:cd|chdir|pushd|popd|set-location|sl|subst|mklink)", re.I)


def _m_path(patterns: Sequence[str], call: gate.Call) -> bool | None:
    if call.runtime_paths:
        return None                                   # code that builds paths at run time cannot be checked
    roots = [_path_root(p) for p in patterns]
    unsure = False
    for key, val in _walk(call.args):
        keyed = key in grants._PATH_KEYS
        if not (keyed or key in _CMD_KEYS or grants._PATHLIKE.search(val)):
            continue
        real = grants._real(val)
        if real is not None:
            if any(_under(real, r, m) for r, m in roots):
                return True
            continue
        flat = _fold(val).replace("\\", "/")             # not a plain path: a shell/code string, or something odd
        if len(flat) > 3 and any(r.rstrip("/") + "/" in flat + "/" for r, _ in roots):
            return True
        if keyed or (not any(c.isspace() for c in val) and grants._PATHLIKE.search(val)):
            unsure = True                             # relative / UNC / ADS / 8.3 / traversal: cannot normalise
        elif key in _CMD_KEYS:
            # A shell string can name a folder without its full path (env vars, ~, cd then relative, 8.3, a for-loop).
            # Review fix (synth-w2b-sec M1): a deny on a folder must not be dodged by `type %USERPROFILE%\Documents\X`.
            if any(_fold(r.rstrip("/").rsplit("/", 1)[-1]) in flat for r, _ in roots if r.rstrip("/").rsplit("/", 1)[-1]):
                return True
            if _SHELL_INDIRECTION.search(val):
                unsure = True
    return None if unsure else False


def _m_host(hosts: Sequence[str], call: gate.Call) -> bool | None:
    url = call.args.get("url") if isinstance(call.args, Mapping) else None
    if url is None:
        return False
    h = grants._host_of(url)
    if h is None:
        return None
    h = _fold(h)
    return any(h == x or h.endswith("." + x) for x in hosts)


def _m_tool(names: Sequence[str], call: gate.Call) -> bool:
    t = _fold(domains.fold_name(call.tool))
    return any(fnmatch.fnmatchcase(t, _fold(n)) for n in names)


def _m_time(tw: Mapping, now: datetime | None) -> bool | None:
    if now is None:
        return None
    mins = now.hour * 60 + now.minute
    s = int(tw["start"][:2]) * 60 + int(tw["start"][3:])
    e = int(tw["end"][:2]) * 60 + int(tw["end"][3:])
    wd = now.weekday()
    if s < e:
        inside = s <= mins < e
        day = wd
    else:                                             # wraps midnight: the window belongs to the day it STARTED
        inside = mins >= s or mins < e
        day = wd if mins >= s else (wd - 1) % 7
    if not inside:
        return False
    days = tw.get("days")
    return True if days is None else day in days


def _m_one(value: str, wanted: Sequence[str]) -> bool | None:
    if not value:
        return None
    return _fold(value) in {_fold(x) for x in wanted}


def matches(rule: Rule, call: gate.Call, ctx: RuleContext) -> bool:
    """True when every named dimension matches or is unknown (so one definite miss is enough to not fire)."""
    for k, v in rule.when.items():
        if k == "tool":
            r: bool | None = _m_tool(v, call)
        elif k == "domain":
            r = call.domain.lower() in v or (call.prior is not None and call.prior.domain.lower() in v)
        elif k == "path_glob":
            r = _m_path(v, call)
        elif k == "host":
            r = _m_host(v, call)
        elif k == "device":
            seen = [d for d in (call.device, ctx.device) if d]
            r = None if not seen else any(_m_one(d, v) for d in seen)
        elif k == "channel":
            r = _m_one(ctx.channel, v)
        elif k == "house":
            r = _m_one(ctx.house, v)
        else:
            r = _m_time(v, ctx.now)
        if r is False:
            return False
    return True


# ---------------------------------------------------------------------------------------------------- evaluation

def stricter(a: gate.Verdict | None, b: gate.Verdict | None) -> gate.Verdict | None:
    """DENY > ASK > ALLOW; None (no opinion) loses to anything."""
    if a is None:
        return b
    if b is None:
        return a
    return a if _ORDER[a] >= _ORDER[b] else b


def _is_stop_control(call: gate.Call) -> bool:
    """Stopping things is never rule-gated (a deny on '*' must not lock the owner out of pausing or cancelling a goal).
    The normal gate still applies to the call."""
    a = call.args if isinstance(call.args, Mapping) else {}
    return call.tool == "goal_control" and str(a.get("action", "")).strip().lower() in ("pause", "cancel")


def hits(call: gate.Call, ctx: RuleContext, rules: Sequence[Rule]) -> list[RuleHit]:
    """Every enabled rule that fires, in rule order (for the ``rule_hit`` activity event)."""
    out: list[RuleHit] = []
    if _is_stop_control(call):
        return out    # review fix (synth-w2b-sec M2): a rule never gets between the owner and "pause/cancel that goal"
    for r in rules or ():
        try:
            if r.enabled and matches(r, call, ctx):
                out.append(RuleHit(r.id, r.then))
        except Exception:                             # a broken rule must not loosen anything: treat as an ask
            out.append(RuleHit(r.id, "ask"))
    return out


def evaluate(call: gate.Call, ctx: RuleContext, rules: Sequence[Rule]) -> gate.Verdict | None:
    """The strictest verdict any firing rule asks for, or None. Never ALLOW; ``notify`` rules give no verdict."""
    v: gate.Verdict | None = None
    for h in hits(call, ctx, rules):
        if h.verdict == "deny":
            return gate.Verdict.DENY
        if h.verdict == "ask":
            v = gate.Verdict.ASK
    return v


def combine(gate_verdict: gate.Verdict, call: gate.Call, ctx: RuleContext, rules: Sequence[Rule]
            ) -> tuple[gate.Verdict, list[RuleHit]]:
    """``final = stricter(gate_verdict, rule_verdict)`` plus the hits to log. The only way callers should apply rules."""
    final = stricter(gate_verdict, evaluate(call, ctx, rules))
    return (final if final is not None else gate_verdict), hits(call, ctx, rules)
