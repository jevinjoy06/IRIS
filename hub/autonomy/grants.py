"""Standing grants (v2 refresh section 5 / R03): "IRIS may do X without asking" for NON-risky work only.

A grant is consulted by ``gate.decide`` step 7 through the registered ``grant`` provider (``install()``), and only
when nothing is tainted and the call is not always-confirm (I1). It is read from SQLite on every call, so a revoke
or suspend applies to the very next call (I10).

Safety rules enforced here (each has a test in tests/test_grants.py / tests/test_grants_fuzz.py):
  * creation refuses always-confirm / home_* domains and tools, tainted context, unknown scope kinds, TTL > 90 d;
  * matchers are structured and fail closed: ``argv_prefix`` accepts only a plain ASCII, single-space command with no
    shell metacharacter, quote, or interpreter; ``path_glob`` resolves the real path (symlinks followed), case-folds
    it, rejects ``..``, UNC / device prefixes, ADS, 8.3 names and non-ASCII, and requires it to stay under the root;
    ``host`` is an exact, userinfo-free, ASCII host; ``app_name`` and ``exact`` are exact;
  * a use is counted per day (``max_uses_per_day``) and a day above 3x the 7-day mean auto-suspends the grant;
  * every create / use / revoke / suspend is written to the audit chain.
"""
from __future__ import annotations

import json
import logging
import math
import os
import re
import sqlite3
import uuid
from datetime import datetime, timedelta
from typing import Any, Callable, Mapping
from urllib.parse import urlsplit

from hub import clock as hub_clock
from hub import events, memory
from hub.autonomy import audit, domains, gate

log = logging.getLogger("iris.autonomy.grants")

MAX_TTL_DAYS = 90
DEFAULT_TTL_DAYS = 30
MAX_USES_CAP = 1000
DEFAULT_MAX_USES = 20
ANOMALY_FACTOR = 3.0
SCOPE_KINDS = ("exact", "path_glob", "argv_prefix", "host", "app_name", "mcp_tool")
CREATED_VIA = ("ui", "card_one_tap", "voice_readback")
# P01b: a plan grant ("approve this plan once") lives in its own table, not in `grants`: that table's CHECK
# constraint on scope_kind cannot be altered in place on an existing DB, and a plan grant is task-bound and
# short-lived by construction. PLAN_KIND is what the UI / REST show as its scope kind.
PLAN_KIND = "plan"
PLAN_STEP_KINDS = ("argv_prefix", "path_glob", "host", "app_name", "exact")
PLAN_MAX_STEPS = 20
PLAN_MAX_TTL_MINUTES = 30
PLAN_DEFAULT_MAX_USES = 40
PLAN_MAX_USES_CAP = 200
PLAN_ID_PREFIX = "plg_"

_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS grants (id TEXT PRIMARY KEY, domain TEXT NOT NULL, tool TEXT NOT NULL,
  device TEXT NOT NULL DEFAULT '*',
  scope_kind TEXT NOT NULL CHECK (scope_kind IN ('exact','path_glob','argv_prefix','host','app_name','mcp_tool')),
  scope_json TEXT NOT NULL, created_via TEXT NOT NULL CHECK (created_via IN ('ui','card_one_tap','voice_readback')),
  created_by TEXT NOT NULL, goal_id TEXT, created_at TEXT NOT NULL, expires_at TEXT NOT NULL,
  max_uses_per_day INTEGER NOT NULL DEFAULT 20, uses_day TEXT, uses_today INTEGER NOT NULL DEFAULT 0,
  last_used_at TEXT, suspended_at TEXT, suspend_reason TEXT, revoked_at TEXT, revoked_by TEXT,
  note TEXT NOT NULL DEFAULT '', provenance_json TEXT NOT NULL DEFAULT '{}')""",
    """CREATE TABLE IF NOT EXISTS grant_uses (id INTEGER PRIMARY KEY AUTOINCREMENT, grant_id TEXT NOT NULL,
  ts TEXT NOT NULL, audit_seq INTEGER, tool TEXT, args_hash TEXT, task_id TEXT, goal_id TEXT)""",
    "CREATE INDEX IF NOT EXISTS idx_grant_uses ON grant_uses(grant_id, ts)",
    """CREATE TABLE IF NOT EXISTS plan_grants (id TEXT PRIMARY KEY, task_id TEXT NOT NULL, steps_json TEXT NOT NULL,
  created_by TEXT NOT NULL, goal_id TEXT, created_at TEXT NOT NULL, expires_at TEXT NOT NULL,
  max_uses INTEGER NOT NULL, uses INTEGER NOT NULL DEFAULT 0, last_used_at TEXT, revoked_at TEXT, revoked_by TEXT,
  note TEXT NOT NULL DEFAULT '', provenance_json TEXT NOT NULL DEFAULT '{}')""",
    "CREATE INDEX IF NOT EXISTS idx_plan_grants_task ON plan_grants(task_id)",
)


class GrantError(ValueError):
    """Bad input for a grant (HTTP 422)."""


class GrantRefused(GrantError):
    """A grant that must never exist (always-confirm / home domain, tainted context). HTTP 403."""


class NotFound(GrantError):
    """No such grant (HTTP 404)."""


def init_tables(conn: sqlite3.Connection) -> None:
    for stmt in _SCHEMA:
        conn.execute(stmt)


def _conn() -> sqlite3.Connection:
    conn = memory._connect()
    init_tables(conn)
    return conn


def _now() -> datetime:
    return hub_clock.get().now()


def _iso(dt: datetime) -> str:
    return dt.isoformat(timespec="seconds")


def _parse(ts: str | None) -> datetime | None:
    try:
        return datetime.fromisoformat(ts) if ts else None
    except ValueError:
        return None


# ------------------------------------------------------------------------------------------------ matchers
_SHELLS = frozenset({
    "cmd", "cmd.exe", "powershell", "powershell.exe", "pwsh", "pwsh.exe", "sh", "bash", "zsh", "fish", "dash",
    "wsl", "wsl.exe", "wscript", "wscript.exe", "cscript", "cscript.exe", "mshta", "mshta.exe", "start", "call",
    "env", "xargs", "sudo", "runas", "rundll32", "rundll32.exe", "regsvr32", "regsvr32.exe", "eval", "exec",
    "invoke-expression", "iex", "invoke-command", "icm", "start-process", "saps", "node", "python", "python3",
    "py", "perl", "ruby", "php", "java", "wmic", "schtasks", "at", "reg", "net", "sc",
})
_EXEC_FLAGS = frozenset({"-c", "/c", "/k", "/r", "-command", "-encodedcommand", "-e", "-ec", "-enc", "-file", "-f",
                         "-exec", "-execute", "-x", "-i", "--exec", "--command", "--upload-pack", "--receive-pack",
                         "--config", "--exec-path", "--ext-diff", "--output", "-o"})
_TOKEN_RE = re.compile(r"[A-Za-z0-9_.:+=,/-]{1,200}\Z")           # prefix tokens (admin-chosen)
_EXTRA_RE = re.compile(r"[A-Za-z0-9_.:,-]{1,200}\Z")               # tokens after the prefix: no flags, no paths
_FIRST_RE = re.compile(r"[A-Za-z0-9_.+-]{1,64}\Z")                 # the executable: a bare name, no separators
_CMD_TOKEN_RE = re.compile(r"[A-Za-z0-9_.:+=,/\\-]+\Z")
MAX_COMMAND = 500


def _plain_tokens(command: object) -> list[str] | None:
    """Split a command into tokens iff it is one plain ASCII, single-space-separated line with no shell syntax."""
    if not isinstance(command, str) or not command or len(command) > MAX_COMMAND:
        return None
    if not command.isascii() or not command.isprintable():
        return None
    if command != command.strip() or "  " in command:
        return None
    toks = command.split(" ")
    if any(not t or not _CMD_TOKEN_RE.match(t) for t in toks):
        return None                                  # quotes, ; & | < > ` $ ( ) % ^ ! { } ~ * ? # ... all fail
    return toks


def validate_argv_prefix(argv: object) -> list[str]:
    """Creation-time check of an ``argv_prefix`` scope's tokens; returns the clean list or raises GrantError."""
    if not isinstance(argv, (list, tuple)) or not argv or len(argv) > 16:
        raise GrantError("argv must be a non-empty list of up to 16 tokens")
    out: list[str] = []
    for i, t in enumerate(argv):
        if not isinstance(t, str) or not _TOKEN_RE.match(t):
            raise GrantError(f"argv token {i} has characters a grant may not contain")
        out.append(t)
    first = out[0]
    if not _FIRST_RE.match(first) or first.casefold() in _SHELLS:
        raise GrantError("the first token must be a plain program name, not a shell or interpreter")
    for t in out[1:]:
        if t.casefold().split("=")[0] in _EXEC_FLAGS:
            raise GrantError("argv contains a flag that runs other code")
    return out


def match_argv_prefix(scope: Mapping, args: Mapping) -> bool:
    try:
        prefix = validate_argv_prefix(scope.get("argv"))
    except GrantError:
        return False
    toks = _plain_tokens(args.get("command"))
    if toks is None or len(toks) < len(prefix):
        return False
    if toks[0].casefold() != prefix[0].casefold() or toks[1:len(prefix)] != prefix[1:]:
        return False
    if toks[0].casefold() in _SHELLS:
        return False
    for extra in toks[len(prefix):]:
        if not _EXTRA_RE.match(extra) or extra.startswith(("-", "/")) or extra.casefold() in _SHELLS:
            return False                              # extra words are plain operands only: no flags, no paths
    want = scope.get("cwd")
    if not want:
        return False
    a, b = _real(args.get("cwd")), _real(want)
    return a is not None and b is not None and a == b


_PATH_KEYS = frozenset({"path", "file", "filename", "src", "dst", "source", "dest", "destination", "target",
                        "from", "to", "dir", "directory", "folder", "cwd"})
_PATHLIKE = re.compile(r"^[A-Za-z]:|[\\/]")


def _clean_path(raw: object) -> str | None:
    """Return a forward-slash absolute path with nothing odd in it, or None (fail closed)."""
    if not isinstance(raw, str) or not raw or len(raw) > 500 or not raw.isascii() or not raw.isprintable():
        return None
    if any(c in raw for c in '<>"|?*'):
        return None
    p = raw.replace("\\", "/")
    if p.startswith("//"):                            # UNC, \\?\ and \\.\ device paths
        return None
    drive = re.match(r"[A-Za-z]:/", p)
    if not (drive or p.startswith("/")):
        return None                                   # relative, or drive-relative (C:foo)
    rest = p[2:] if drive else p
    if ":" in rest:                                   # alternate data stream
        return None
    segs = rest.split("/")[1:]
    if "" in segs[:-1]:
        return None                                   # // inside the path
    for s in segs:
        if s in (".", "..") or (s and (s != s.rstrip(". ") or re.search(r"~\d", s))):
            return None                               # traversal, trailing dot/space, 8.3 short names
    return p


def _real(raw: object) -> str | None:
    p = _clean_path(raw)
    if p is None:
        return None
    try:
        real = os.path.realpath(p).replace("\\", "/")
    except (OSError, ValueError):
        return None
    if real.startswith("//") or real.startswith("/?/"):
        return None                                   # resolved onto a UNC / device path
    return real.rstrip("/").casefold() or "/"


def parse_path_scope(scope: Mapping) -> tuple[str, str]:
    """``{"pattern": "<root>/**" | "<root>/*" | "<file>"}`` -> (root, mode); mode is tree | children | file."""
    pat = scope.get("pattern") if isinstance(scope, Mapping) else None
    if not isinstance(pat, str):
        raise GrantError("path_glob needs a string pattern")
    norm = pat.replace("\\", "/")
    mode = "file"
    if norm.endswith("/**"):
        norm, mode = norm[:-3], "tree"
    elif norm.endswith("/*"):
        norm, mode = norm[:-2], "children"
    if any(c in norm for c in "*?[]"):
        raise GrantError("only a trailing /** or /* wildcard is allowed")
    if _clean_path(norm) is None or _real(norm) is None:
        raise GrantError("pattern must be a plain absolute local path (no .., UNC, relative or odd characters)")
    if len(norm.rstrip("/").split("/")) < (2 if mode == "file" else 3):
        raise GrantError("pattern is too broad (a drive root or top-level folder)")
    return norm, mode


def match_path_glob(scope: Mapping, args: Mapping) -> bool:
    try:
        root_raw, mode = parse_path_scope(scope)
    except GrantError:
        return False
    root = _real(root_raw)
    if root is None:
        return False
    base = root.rstrip("/")
    found = 0
    for key, val in args.items():
        if not isinstance(val, str):
            continue
        if key in _PATH_KEYS:
            found += 1
            real = _real(val)
            if real is None:
                return False
            if mode == "tree":
                ok = real.startswith(base + "/")
            elif mode == "children":
                ok = real.startswith(base + "/") and "/" not in real[len(base) + 1:]
            else:
                ok = real == root
            if not ok:
                return False
        elif _PATHLIKE.search(val):
            return False                              # an unrecognised argument that looks like a path
    return found > 0


_HOST_RE = re.compile(r"[a-z0-9](?:[a-z0-9.-]{0,251}[a-z0-9])?\Z")


def _host_of(url: object) -> str | None:
    if not isinstance(url, str) or not url or len(url) > 2000 or not url.isascii() or not url.isprintable():
        return None
    if "\\" in url or " " in url:
        return None
    try:
        parts = urlsplit(url)
        host, port = parts.hostname, parts.port
    except ValueError:
        return None
    if parts.scheme.lower() not in ("http", "https") or not host or "@" in parts.netloc:
        return None
    if port not in (None, 80, 443) or host.endswith(".") or not _HOST_RE.match(host.lower()):
        return None
    return host.lower()


def match_host(scope: Mapping, args: Mapping) -> bool:
    hosts = scope.get("hosts")
    if not isinstance(hosts, (list, tuple)):
        return False
    h = _host_of(args.get("url"))
    return h is not None and h in {str(x).lower() for x in hosts}


def match_app_name(scope: Mapping, args: Mapping) -> bool:
    names = scope.get("names")
    got = args.get("app") if args.get("app") is not None else args.get("name")
    if not isinstance(names, (list, tuple)) or not isinstance(got, str) or not got.isascii():
        return False
    if re.search(r"[\\/:<>|\"*?]", got):
        return False
    return got.strip().casefold() in {str(n).strip().casefold() for n in names}


def _scope_matches(row: Mapping, call: gate.Call) -> bool:
    try:
        scope = json.loads(row["scope_json"])
    except (TypeError, ValueError):
        return False
    kind = row["scope_kind"]
    args = call.args if isinstance(call.args, Mapping) else {}
    if kind == "exact":
        fp = scope.get("fingerprint")
        return bool(fp) and bool(call.args_hash) and fp == call.args_hash
    if kind == "mcp_tool":
        return call.tool == row["tool"] and call.domain == row["domain"] and call.domain.startswith("mcp:")
    if kind == "argv_prefix":
        return match_argv_prefix(scope, args)
    if kind == "path_glob":
        return match_path_glob(scope, args)
    if kind == "host":
        return match_host(scope, args)
    if kind == "app_name":
        return match_app_name(scope, args)
    return False


def _step_matches(step: Mapping, call: gate.Call) -> bool:
    """One plan step vs one call: same tool and the step's own (validated, fail-closed) matcher."""
    if step.get("tool") != call.tool:
        return False
    kind, scope = step.get("scope_kind"), step.get("scope")
    if not isinstance(scope, Mapping):
        return False
    args = call.args if isinstance(call.args, Mapping) else {}
    if kind == "exact":
        fp = scope.get("fingerprint")
        return bool(fp) and bool(call.args_hash) and fp == call.args_hash
    if kind == "argv_prefix":
        return match_argv_prefix(scope, args)
    if kind == "path_glob":
        return match_path_glob(scope, args)
    if kind == "host":
        return match_host(scope, args)
    if kind == "app_name":
        return match_app_name(scope, args)
    return False


def plan_covers(steps: list, plan_task_id: str | None, call_task_id: str | None, call: gate.Call,
                ctx: gate.GateContext) -> int | None:
    """Pure core of the plan grant (P01b). Index of the plan step that covers ``call``, else None.

    I1 holds structurally here, not by convention: an AC / home call, or any taint at all (none|low|strict|unknown),
    never matches, and the call must belong to the very task the plan was approved for."""
    if ctx.taint_level != "none" or gate.is_always_confirm(call):
        return None
    if call.domain in domains.ALWAYS_CONFIRM_DOMAINS or call.domain.startswith("home_") or call.tool.startswith("home_"):
        return None
    if not plan_task_id or not call_task_id or plan_task_id != call_task_id:
        return None
    for i, step in enumerate(steps):
        if isinstance(step, Mapping) and _step_matches(step, call):
            return i
    return None


# ------------------------------------------------------------------------------------------------ creation
def _row(r: sqlite3.Row) -> dict:
    d = dict(r)
    d["scope"] = json.loads(d.pop("scope_json") or "{}")
    d["provenance"] = json.loads(d.pop("provenance_json") or "{}")
    d["status"] = _status(d)
    return d


def _status(d: Mapping) -> str:
    if d.get("revoked_at"):
        return "revoked"
    if d.get("suspended_at"):
        return "suspended"
    exp = _parse(d.get("expires_at"))
    if exp is None or exp <= _now():
        return "expired"
    return "active"


def create(domain: str, tool: str, scope_kind: str, scope: Mapping, *, created_via: str = "ui",
           created_by: str = "owner", ttl_days: float = DEFAULT_TTL_DAYS, max_uses_per_day: int = DEFAULT_MAX_USES,
           device: str = "*", taint: str = "none", goal_id: str | None = None, note: str = "",
           provenance: Mapping | None = None) -> dict:
    """Create a standing grant. Raises GrantRefused / GrantError; nothing is stored on a refusal."""
    if taint != "none":
        raise GrantRefused("a grant cannot be created while content from outside is in context")
    if not isinstance(domain, str) or not isinstance(tool, str) or not tool or len(tool) > 100:
        raise GrantError("domain and tool are required")
    if domain in domains.ALWAYS_CONFIRM_DOMAINS or domain.startswith("home_") or tool.startswith("home_"):
        raise GrantRefused(f"{domain}/{tool} is confirmed every time and can never be granted")
    if not (domains.valid_domain(domain) or re.fullmatch(r"mcp:[A-Za-z0-9_.\-]{1,64}", domain)):
        raise GrantError(f"unknown domain {domain!r}")
    if domain in ("observe", "notify"):
        raise GrantError("observe/notify never need a grant")
    if domains.is_classified(tool) and not domain.startswith("mcp:"):
        home = domains.domain_of(tool, {}, "none")
        split_ok = tool in domains._PATH_SPLIT_TOOLS and domain in ("files_scratch", "files_user")
        if home != domain and not split_ok:
            raise GrantError(f"{tool} belongs to the {home} domain")
    if created_via not in CREATED_VIA:
        raise GrantError(f"created_via must be one of {', '.join(CREATED_VIA)}")
    if scope_kind not in SCOPE_KINDS:
        raise GrantError(f"scope_kind must be one of {', '.join(SCOPE_KINDS)}")
    if not isinstance(scope, Mapping):
        raise GrantError("scope must be an object")
    if device != "*" and not re.fullmatch(r"[A-Za-z0-9_.\-]{1,64}", str(device)):
        raise GrantError("bad device")
    try:
        ttl = float(ttl_days)
    except (TypeError, ValueError) as e:
        raise GrantError("ttl_days must be a number") from e
    if not 0 < ttl <= MAX_TTL_DAYS:
        raise GrantError(f"ttl_days must be > 0 and <= {MAX_TTL_DAYS}")
    if (not isinstance(max_uses_per_day, int) or isinstance(max_uses_per_day, bool)
            or not 1 <= max_uses_per_day <= MAX_USES_CAP):
        raise GrantError(f"max_uses_per_day must be 1..{MAX_USES_CAP}")
    clean = _validate_scope(scope_kind, scope, tool, domain)
    now = _now()
    gid = "gr_" + uuid.uuid4().hex[:12]
    expires = _iso(now + timedelta(days=ttl))
    audit.record("user", "grant.create", "grant", gid, source=created_via, taint="none",
                 detail={"domain": domain, "tool": tool, "scope_kind": scope_kind, "scope": clean,
                         "expires_at": expires, "max_uses_per_day": max_uses_per_day, "by": str(created_by)[:80]})
    conn = _conn()
    try:
        conn.execute("""INSERT INTO grants (id, domain, tool, device, scope_kind, scope_json, created_via, created_by,
                        goal_id, created_at, expires_at, max_uses_per_day, note, provenance_json)
                        VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                     (gid, domain, tool, device, scope_kind, json.dumps(clean, sort_keys=True), created_via,
                      str(created_by)[:80], goal_id, _iso(now), expires, max_uses_per_day, str(note)[:300],
                      json.dumps(dict(provenance or {}), default=str, sort_keys=True)[:2000]))
        conn.commit()
    finally:
        conn.close()
    return get(gid)


def _validate_scope(kind: str, scope: Mapping, tool: str, domain: str) -> dict:
    if kind == "argv_prefix":
        argv = validate_argv_prefix(scope.get("argv"))
        cwd = scope.get("cwd")
        if _clean_path(cwd) is None or _real(cwd) is None:
            raise GrantError("argv_prefix needs a plain absolute cwd")
        if domain != "exec" or tool != "execute_command":
            raise GrantError("argv_prefix applies to execute_command in the exec domain")
        return {"argv": argv, "cwd": str(cwd)}
    if kind == "path_glob":
        parse_path_scope(scope)
        return {"pattern": str(scope["pattern"])}
    if kind == "host":
        hosts = scope.get("hosts")
        if not isinstance(hosts, (list, tuple)) or not hosts or len(hosts) > 20:
            raise GrantError("hosts must be a list of 1-20 exact hostnames")
        clean = []
        for h in hosts:
            if not isinstance(h, str) or not h.isascii() or "*" in h or not _HOST_RE.match(h.lower()):
                raise GrantError(f"bad host {h!r}: exact ASCII hostnames only")
            clean.append(h.lower())
        return {"hosts": sorted(set(clean))}
    if kind == "app_name":
        names = scope.get("names")
        if (not isinstance(names, (list, tuple)) or not names or len(names) > 20
                or any(not isinstance(n, str) or not re.fullmatch(r"[A-Za-z0-9 ._+-]{1,60}", n) for n in names)):
            raise GrantError("names must be a list of 1-20 plain app names")
        return {"names": [n.strip() for n in names]}
    if kind == "exact":
        fp = scope.get("fingerprint")
        if not isinstance(fp, str) or not re.fullmatch(r"[0-9a-f]{64}", fp):
            raise GrantError("exact needs the sha256 fingerprint of the call")
        return {"fingerprint": fp}
    if kind == "mcp_tool":
        if not domain.startswith("mcp:"):
            raise GrantError("mcp_tool grants need an mcp:<server> domain")
        return {}
    raise GrantError("unknown scope_kind")


def create_from_call(call: gate.Call, ctx: gate.GateContext, *, created_via: str = "card_one_tap",
                     created_by: str = "owner", ttl_days: float = 7, max_uses_per_day: int = 5,
                     note: str = "") -> dict:
    """One-tap "always allow this exact call": an ``exact`` grant bound to the call's args-hash. Refused for an
    always-confirm call or when anything tainted is in context."""
    if ctx.taint_level != "none":
        raise GrantRefused("a grant cannot be created while content from outside is in context")
    if gate.is_always_confirm(call):
        raise GrantRefused("this action is confirmed every time and can never be granted")
    return create(call.domain, call.tool, "exact", {"fingerprint": call.args_hash}, created_via=created_via,
                  created_by=created_by, ttl_days=ttl_days, max_uses_per_day=max_uses_per_day,
                  device=call.device or "*", taint=ctx.taint_level, goal_id=ctx.goal_id, note=note,
                  provenance={"args_hash": call.args_hash})


# ------------------------------------------------------------------------------------------------ queries
def get(grant_id: str) -> dict:
    if isinstance(grant_id, str) and grant_id.startswith(PLAN_ID_PREFIX):
        return get_plan(grant_id)
    conn = _conn()
    try:
        r = conn.execute("SELECT * FROM grants WHERE id=?", (grant_id,)).fetchone()
    finally:
        conn.close()
    if r is None:
        raise NotFound(f"no grant {grant_id}")
    return _row(r)


def list_grants(include_inactive: bool = False) -> list[dict]:
    conn = _conn()
    try:
        rows = conn.execute("SELECT * FROM grants ORDER BY created_at DESC, id").fetchall()
    finally:
        conn.close()
    out = [_row(r) for r in rows]
    conn = _conn()
    try:
        out += [_plan_row(r) for r in conn.execute("SELECT * FROM plan_grants ORDER BY created_at DESC, id")]
    finally:
        conn.close()
    out.sort(key=lambda g: g["created_at"], reverse=True)
    return out if include_inactive else [g for g in out if g["status"] == "active"]


def uses(grant_id: str) -> list[dict]:
    conn = _conn()
    try:
        return [dict(r) for r in conn.execute("SELECT * FROM grant_uses WHERE grant_id=? ORDER BY id", (grant_id,))]
    finally:
        conn.close()


def revoke(grant_id: str, by: str = "owner") -> dict:
    """Revoke at once (I10: the very next gate call sees it). Idempotent for an already revoked grant."""
    g = get(grant_id)
    if g["status"] == "revoked":
        return g
    audit.record("user", "grant.revoke", "grant", grant_id, detail={"by": str(by)[:80], "was": g["status"]})
    conn = _conn()
    table = "plan_grants" if grant_id.startswith(PLAN_ID_PREFIX) else "grants"
    try:
        conn.execute(f"UPDATE {table} SET revoked_at=?, revoked_by=? WHERE id=? AND revoked_at IS NULL",
                     (_iso(_now()), str(by)[:80], grant_id))
        conn.commit()
    finally:
        conn.close()
    _publish("grant_revoked", grant_id)
    return get(grant_id)


def suspend(grant_id: str, reason: str) -> None:
    conn = _conn()
    try:
        cur = conn.execute("UPDATE grants SET suspended_at=?, suspend_reason=? WHERE id=? AND suspended_at IS NULL "
                           "AND revoked_at IS NULL", (_iso(_now()), reason[:200], grant_id))
        conn.commit()
        changed = cur.rowcount > 0
    finally:
        conn.close()
    if changed:
        try:
            audit.record("system", "grant.suspend", "grant", grant_id, detail={"reason": reason[:200]})
        except Exception:  # noqa: BLE001 - the suspend itself already took effect (fail safe)
            log.exception("audit of grant suspend failed")
        _publish("grant_suspended", grant_id, reason=reason)


def _publish(kind: str, grant_id: str, **extra: Any) -> None:
    try:
        events.publish("autonomy", {"kind": kind, "grant_id": grant_id, **extra})
    except Exception:  # noqa: BLE001 - a UI nudge must never break the gate
        log.debug("grant event publish failed", exc_info=True)


# ------------------------------------------------------------------------------------------------ the provider
def match(call: gate.Call, ctx: gate.GateContext) -> str | None:
    """The gate ``grant`` provider: the id of a live grant covering this call, or None. Counts the use."""
    return _match(call, ctx, _consume, _consume_plan)


def peek(call: gate.Call, ctx: gate.GateContext) -> str | None:
    """What ``match`` would answer, counting and suspending nothing."""
    return _match(call, ctx, _could_consume, lambda *_a: True)      # plan rows are filtered on expiry and uses


def _match(call: gate.Call, ctx: gate.GateContext, take: Callable, take_plan: Callable) -> str | None:
    try:
        if ctx.taint_level != "none" or gate.is_always_confirm(call) or call.domain in domains.ALWAYS_CONFIRM_DOMAINS:
            return None
        if call.tool.startswith("home_") or call.domain.startswith("home_"):
            return None
        conn = _conn()
        try:
            rows = conn.execute("SELECT * FROM grants WHERE tool=? AND domain=? AND revoked_at IS NULL "
                                "AND suspended_at IS NULL", (call.tool, call.domain)).fetchall()
        finally:
            conn.close()
        now = _now()
        for r in rows:
            exp = _parse(r["expires_at"])
            if exp is None or exp <= now:
                continue
            if r["device"] != "*" and r["device"] != (call.device or ""):
                continue
            if not _scope_matches(r, call):
                continue
            if take(r["id"], call, ctx):
                return r["id"]
        return _match_plan(call, ctx, take_plan)
    except Exception:  # noqa: BLE001 - any doubt means no grant, so the dial / an approval decides
        log.exception("grant match failed")
        return None


def _next_use(conn: sqlite3.Connection, grant_id: str, now: datetime) -> "tuple[int | None, str | None]":
    """(today's count after one more use, None) when the grant may be used now; (None, why) when that use would suspend
    it; (None, None) when it cannot be used. Reads only."""
    today = now.date().isoformat()
    r = conn.execute("SELECT * FROM grants WHERE id=?", (grant_id,)).fetchone()
    exp = _parse(r["expires_at"]) if r else None
    if r is None or r["revoked_at"] or r["suspended_at"] or exp is None or exp <= now:
        return None, None
    used = r["uses_today"] if r["uses_day"] == today else 0
    if used >= r["max_uses_per_day"]:
        return None, None
    start = datetime.fromisoformat(today + "T00:00:00").replace(tzinfo=now.tzinfo)
    prior = conn.execute("SELECT COUNT(*) FROM grant_uses WHERE grant_id=? AND ts>=? AND ts<?",
                         (grant_id, _iso(start - timedelta(days=7)), _iso(start))).fetchone()[0]
    created = _parse(r["created_at"]) or now
    days = min(7, max(1, math.ceil((start - created).total_seconds() / 86400)))
    mean = prior / days
    if used + 1 > ANOMALY_FACTOR * max(mean, 1.0):      # W3 audit L4: a new/dormant grant has no free burst
        return None, f"use spike: {used + 1} today vs 7-day mean {mean:.1f}"
    return used + 1, None


def _could_consume(grant_id: str, _call: gate.Call, _ctx: gate.GateContext) -> bool:
    conn = _conn()
    try:
        return _next_use(conn, grant_id, _now())[0] is not None
    finally:
        conn.close()


def _consume(grant_id: str, call: gate.Call, ctx: gate.GateContext) -> bool:
    now = _now()
    today = now.date().isoformat()
    conn = _conn()
    suspend_reason = None
    use_id = None
    try:
        conn.execute("BEGIN IMMEDIATE")
        used, suspend_reason = _next_use(conn, grant_id, now)
        if used is None:
            conn.rollback()
            if not suspend_reason:
                return False
        else:
            conn.execute("UPDATE grants SET uses_day=?, uses_today=?, last_used_at=? WHERE id=?",
                         (today, used, _iso(now), grant_id))
            cur = conn.execute("INSERT INTO grant_uses (grant_id, ts, tool, args_hash, goal_id) VALUES (?,?,?,?,?)",
                               (grant_id, _iso(now), call.tool, call.args_hash, ctx.goal_id))
            use_id = cur.lastrowid
            conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    if suspend_reason:
        suspend(grant_id, suspend_reason)
        return False
    seq = audit.record("iris", "grant.use", "grant", grant_id, initiator=ctx.initiator, taint=ctx.taint_level,
                       decision="ALLOW", grant_id=grant_id,
                       detail={"tool": call.tool, "args_hash": call.args_hash, "goal_id": ctx.goal_id})
    c2 = _conn()
    try:
        c2.execute("UPDATE grant_uses SET audit_seq=? WHERE id=?", (seq, use_id))
        c2.commit()
    finally:
        c2.close()
    return True


# ------------------------------------------------------------------------------------------------ plan grants
def _plan_status(d: Mapping) -> str:
    if d.get("revoked_at"):
        return "revoked"
    exp = _parse(d.get("expires_at"))
    if exp is None or exp <= _now():
        return "expired"
    if d.get("uses", 0) >= d.get("max_uses", 0):
        return "exhausted"
    return "active"


def _plan_row(r: sqlite3.Row) -> dict:
    d = dict(r)
    d["steps"] = json.loads(d.pop("steps_json") or "[]")
    d["provenance"] = json.loads(d.pop("provenance_json") or "{}")
    d["scope_kind"] = PLAN_KIND
    d["domain"] = "plan"
    d["tool"] = "*"
    d["status"] = _plan_status(d)
    return d


def get_plan(grant_id: str) -> dict:
    conn = _conn()
    try:
        r = conn.execute("SELECT * FROM plan_grants WHERE id=?", (grant_id,)).fetchone()
    finally:
        conn.close()
    if r is None:
        raise NotFound(f"no grant {grant_id}")
    return _plan_row(r)


def _validate_plan_step(i: int, step: object) -> dict:
    if not isinstance(step, Mapping):
        raise GrantError(f"step {i + 1} must be an object")
    if set(step) - {"tool", "scope_kind", "scope"}:
        raise GrantError(f"step {i + 1} has unknown keys")        # no smuggled flags like auto_approve / risk / grant
    tool, kind, scope = step.get("tool"), step.get("scope_kind"), step.get("scope")
    if not isinstance(tool, str) or not re.fullmatch(r"[A-Za-z0-9_.\-]{1,100}", tool):
        raise GrantError(f"step {i + 1}: unknown tool")
    if domains.fold_name(tool) != tool:
        raise GrantError(f"step {i + 1}: unknown tool")
    if tool.lower().startswith(("home_", "home-")):
        raise GrantRefused(f"{tool} is home security/control: confirmed every time, never covered by a plan")
    dom = domains.domain_of(tool, {}, "none")
    if dom in domains.ALWAYS_CONFIRM_DOMAINS or dom.startswith("home_"):
        raise GrantRefused(f"{tool} is confirmed every time and can never be covered by a plan")
    if kind not in PLAN_STEP_KINDS:
        raise GrantError(f"step {i + 1}: scope_kind must be one of {', '.join(PLAN_STEP_KINDS)}")
    if not isinstance(scope, Mapping):
        raise GrantError(f"step {i + 1}: scope must be an object")
    return {"tool": tool, "scope_kind": kind, "scope": _validate_scope(kind, scope, tool, dom)}


def create_plan(task_id: str, steps: object, *, created_by: str = "owner", ttl_minutes: float = PLAN_MAX_TTL_MINUTES,
                max_uses: int = PLAN_DEFAULT_MAX_USES, taint: str = "none", goal_id: str | None = None,
                note: str = "", provenance: Mapping | None = None) -> dict:
    """Mint a plan grant: the owner approved this list of steps for ONE task. Only a human action calls this (I3: the
    REST route is admin-only). Raises GrantRefused / GrantError; nothing is stored on a refusal."""
    if taint != "none":
        raise GrantRefused("a plan grant cannot be created while content from outside is in context")
    if not isinstance(task_id, str) or not re.fullmatch(r"[A-Za-z0-9_.:\-]{1,100}", task_id):
        raise GrantError("task_id is required")
    if not isinstance(steps, (list, tuple)) or not 1 <= len(steps) <= PLAN_MAX_STEPS:
        raise GrantError(f"a plan has 1-{PLAN_MAX_STEPS} steps")
    clean = [_validate_plan_step(i, st) for i, st in enumerate(steps)]
    try:
        ttl = float(ttl_minutes)
    except (TypeError, ValueError) as e:
        raise GrantError("ttl_minutes must be a number") from e
    if not 0 < ttl <= PLAN_MAX_TTL_MINUTES:
        raise GrantError(f"ttl_minutes must be > 0 and <= {PLAN_MAX_TTL_MINUTES}")
    if not isinstance(max_uses, int) or isinstance(max_uses, bool) or not 1 <= max_uses <= PLAN_MAX_USES_CAP:
        raise GrantError(f"max_uses must be 1..{PLAN_MAX_USES_CAP}")
    now = _now()
    gid = PLAN_ID_PREFIX + uuid.uuid4().hex[:12]
    expires = _iso(now + timedelta(minutes=ttl))
    audit.record("user", "grant.create", "grant", gid, source="ui", taint="none",
                 detail={"scope_kind": PLAN_KIND, "task_id": task_id, "steps": clean, "expires_at": expires,
                         "max_uses": max_uses, "by": str(created_by)[:80]})
    conn = _conn()
    try:
        conn.execute("""INSERT INTO plan_grants (id, task_id, steps_json, created_by, goal_id, created_at, expires_at,
                        max_uses, note, provenance_json) VALUES (?,?,?,?,?,?,?,?,?,?)""",
                     (gid, task_id, json.dumps(clean, sort_keys=True), str(created_by)[:80], goal_id, _iso(now),
                      expires, max_uses, str(note)[:300],
                      json.dumps(dict(provenance or {}), default=str, sort_keys=True)[:2000]))
        conn.commit()
    finally:
        conn.close()
    return get_plan(gid)


def _current_task_id() -> str | None:
    try:
        from hub.agent import risk
        sc = risk.current_scope()
        return getattr(sc, "task_id", None) if sc is not None else None
    except Exception:  # noqa: BLE001 - cannot tell which task this is: no plan coverage
        return None


def _match_plan(call: gate.Call, ctx: gate.GateContext, take: "Callable | None" = None) -> str | None:
    task_id = _current_task_id()
    if not task_id:
        return None
    conn = _conn()
    try:
        rows = conn.execute("SELECT * FROM plan_grants WHERE task_id=? AND revoked_at IS NULL", (task_id,)).fetchall()
    finally:
        conn.close()
    now = _now()
    for r in rows:
        exp = _parse(r["expires_at"])
        if exp is None or exp <= now or r["uses"] >= r["max_uses"]:
            continue
        try:
            steps = json.loads(r["steps_json"])
        except (TypeError, ValueError):
            continue
        idx = plan_covers(steps, r["task_id"], task_id, call, ctx)
        if idx is not None and (take or _consume_plan)(r["id"], idx, call, ctx):
            return r["id"]
    return None


def _consume_plan(grant_id: str, step_index: int, call: gate.Call, ctx: gate.GateContext) -> bool:
    now = _now()
    conn = _conn()
    use_id = None
    try:
        conn.execute("BEGIN IMMEDIATE")
        r = conn.execute("SELECT * FROM plan_grants WHERE id=?", (grant_id,)).fetchone()
        exp = _parse(r["expires_at"]) if r else None
        if r is None or r["revoked_at"] or exp is None or exp <= now or r["uses"] >= r["max_uses"]:
            conn.rollback()
            return False
        conn.execute("UPDATE plan_grants SET uses=uses+1, last_used_at=? WHERE id=?", (_iso(now), grant_id))
        use_id = conn.execute("INSERT INTO grant_uses (grant_id, ts, tool, args_hash, task_id, goal_id) VALUES (?,?,?,?,?,?)",
                              (grant_id, _iso(now), call.tool, call.args_hash, r["task_id"], ctx.goal_id)).lastrowid
        conn.commit()
        task_id = r["task_id"]
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    seq = audit.record("iris", "grant.use", "grant", grant_id, initiator=ctx.initiator, taint=ctx.taint_level,
                       decision="ALLOW", grant_id=grant_id,
                       detail={"tool": call.tool, "args_hash": call.args_hash, "plan_step": step_index + 1,
                               "task_id": task_id})
    c2 = _conn()
    try:
        c2.execute("UPDATE grant_uses SET audit_seq=? WHERE id=?", (seq, use_id))
        c2.commit()
    finally:
        c2.close()
    return True


match.peek = peek          # the gate looks through this when it must not count a use


def install() -> None:
    """Register ``match`` as the gate's ``grant`` provider (the integrator calls this once at startup)."""
    gate.register_provider("grant", match)


COMPONENT = {"name": "grants", "init_tables": init_tables}
