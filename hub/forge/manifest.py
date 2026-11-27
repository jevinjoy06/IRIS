"""Forge manifest: strict schema + validator, canonical JSON and the content hash (design section 6.3).

A manifest is DATA only: strings, ints, bools and lists of those. It carries no executable content, no tier, no
grant, no ``auto_approve``; keys the hub owns are refused. ``provenance`` is written by the hub; a model-supplied
``provenance`` key is dropped, never trusted.
"""
from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from dataclasses import dataclass, field
from typing import Callable, Iterable

SCHEMA_VERSION = 1
NAME = re.compile(r"^[a-z][a-z0-9_]{2,31}$")
AC_RISKS = ("destructive", "outbound", "spend")
MAX_CODE_BYTES, MAX_TEST_BYTES, MAX_MANIFEST_BYTES = 16_384, 32_768, 8_192
MAX_TITLE, MAX_DESC = 60, 400
MAX_ARG_PROPS, MAX_RETURN_PROPS, MAX_STR = 8, 16, 2000
MAX_TOOLS, MAX_PATHS, MAX_HOSTS, MAX_ENUM, MAX_ITEMS = 12, 5, 8, 32, 50
RESERVED_PREFIXES = ("forge__", "skill__", "mcp__", "scene_", "home_", "ext__")
FORBIDDEN_CALLEE_PREFIXES = ("forge__", "skill__", "mcp__", "ext__")   # UD-F8: no forged-calls-forged in v1
HUB_OWNED_KEYS = frozenset({"auto_approve", "risk", "trusted", "grant", "grants", "tier", "approved", "approval",
                            "owner", "hash", "active", "status", "autonomy", "level", "domain"})
TOP_KEYS = frozenset({"schema", "name", "title", "description", "args_schema", "returns", "declared_risk",
                      "permissions", "limits", "egress"})
PERM_KEYS = frozenset({"tools", "paths_read", "paths_write", "hosts", "commands", "devices"})
LIMIT_KEYS = frozenset({"cpu_s", "wall_s", "memory_mb", "broker_calls", "output_kb", "calls_per_day"})
LIMIT_DEFAULTS = {"cpu_s": 5, "wall_s": 20, "memory_mb": 256, "broker_calls": 10, "output_kb": 32, "calls_per_day": 50}
LIMIT_MAX = {"cpu_s": 10, "wall_s": 60, "memory_mb": 512, "broker_calls": 25, "output_kb": 64, "calls_per_day": 200}
SESSION_TAINTS = ("none", "voice", "web", "file", "private")
_SYSTEM_DIRS = {"windows", "program files", "program files (x86)", "programdata", "etc", "usr", "bin", "var", "root",
                "system32", "sys", "proc", "boot"}
_HOME_PARENTS = {"users", "home"}
_PROP = re.compile(r"^[a-z][a-z0-9_]{0,31}$")
_HOST = re.compile(r"^(?=.{4,253}$)([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z][a-z0-9-]{0,61}[a-z0-9]$")
_WORD = re.compile(r"[a-z][a-z0-9_]{2,}")
_CTRL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")


class ManifestError(ValueError):
    """A refused manifest; the message is safe to show the owner."""


@dataclass(frozen=True)
class Permissions:
    tools: tuple[str, ...] = ()
    paths_read: tuple[str, ...] = ()
    paths_write: tuple[str, ...] = ()
    hosts: tuple[str, ...] = ()
    commands: tuple[tuple[str, ...], ...] = ()      # MUST stay empty in v1 (UD-F3)
    devices: tuple[str, ...] = ("hub",)


@dataclass(frozen=True)
class Limits:
    cpu_s: int = 5
    wall_s: int = 20
    memory_mb: int = 256
    broker_calls: int = 10
    output_kb: int = 32
    calls_per_day: int = 50


@dataclass(frozen=True)
class Provenance:
    """Written by the HUB, never by the model."""
    author: str = "iris"                 # iris | owner | import
    task_id: str | None = None
    session_taint: str = "none"
    proposal_id: int | None = None
    parent_hash: str | None = None
    imported_from: str | None = None
    created_at: str = ""
    exported_at: str = ""                # SA-F3 F-7: when the exporting hub signed the bundle (imports only)
    imported_at: str = ""                # when this hub imported it

    def to_dict(self) -> dict:
        d = {"author": self.author, "task_id": self.task_id, "session_taint": self.session_taint,
             "proposal_id": self.proposal_id, "parent_hash": self.parent_hash,
             "imported_from": self.imported_from, "created_at": self.created_at}
        if self.exported_at:
            d["exported_at"] = self.exported_at
        if self.imported_at:
            d["imported_at"] = self.imported_at
        return d

    @staticmethod
    def from_dict(d: dict) -> "Provenance":
        if d.get("author") not in ("iris", "owner", "import") or d.get("session_taint") not in SESSION_TAINTS:
            raise ManifestError("bad provenance")
        return Provenance(d["author"], d.get("task_id"), d["session_taint"], d.get("proposal_id"),
                          d.get("parent_hash"), d.get("imported_from"), str(d.get("created_at") or ""),
                          str(d.get("exported_at") or ""), str(d.get("imported_at") or ""))


def taint_rank(t: str) -> int:
    return SESSION_TAINTS.index(t) if t in SESSION_TAINTS else len(SESSION_TAINTS)


@dataclass(frozen=True)
class ToolManifest:
    schema: int
    name: str
    title: str
    description: str
    args_schema: dict
    returns: dict
    declared_risk: tuple[str, ...]
    permissions: Permissions
    limits: Limits
    egress: str
    provenance: Provenance = field(default_factory=Provenance, compare=False)

    def to_dict(self, *, with_provenance: bool = False) -> dict:
        p = self.permissions
        d = {"schema": self.schema, "name": self.name, "title": self.title, "description": self.description,
             "args_schema": self.args_schema, "returns": self.returns, "declared_risk": list(self.declared_risk),
             "permissions": {"tools": list(p.tools), "paths_read": list(p.paths_read),
                             "paths_write": list(p.paths_write), "hosts": list(p.hosts),
                             "commands": [list(c) for c in p.commands], "devices": list(p.devices)},
             "limits": {k: getattr(self.limits, k) for k in LIMIT_DEFAULTS}, "egress": self.egress}
        if with_provenance:
            d["provenance"] = self.provenance.to_dict()
        return d


# ---------------------------------------------------------------- helpers
def _nfc(v):
    if isinstance(v, str):
        return unicodedata.normalize("NFC", v)
    if isinstance(v, list):
        return [_nfc(x) for x in v]
    if isinstance(v, dict):
        return {_nfc(k): _nfc(x) for k, x in v.items()}
    return v


def _text(v: object, what: str, limit: int) -> str:
    if not isinstance(v, str):
        raise ManifestError(f"{what} must be text")
    s = unicodedata.normalize("NFC", v).strip()
    if not s or len(s) > limit:
        raise ManifestError(f"{what} must be 1-{limit} characters")
    if _CTRL.search(s) or any(unicodedata.category(c) in ("Cf", "Co", "Cs") for c in s):
        raise ManifestError(f"{what} contains control or invisible characters")
    return s


# --- title rules (SA-F4 F-5): the title is MODEL-AUTHORED display text; it is never the confirmation string.
MIN_TITLE_VISIBLE = 3
_BLANK_LOOKALIKES = frozenset({0x3164, 0x2800, 0x115F, 0x1160, 0xFFA0, 0x17B4, 0x17B5, 0x180E, 0x034F, 0x00AD, 0x200B,
                               0x200C, 0x200D, 0x2060, 0xFEFF, 0x061C, 0x1D159})


def _is_visible(c: str) -> bool:
    if ord(c) in _BLANK_LOOKALIKES:
        return False
    return unicodedata.category(c)[0] in ("L", "N", "P", "S") and unicodedata.category(c) not in ("Cf",)


def title_fold(title: str) -> str:
    """Comparison key: NFKD, accents/marks dropped, lookalike letters folded, case folded, only letters+digits kept."""
    try:
        from hub.autonomy.domains import CONFUSABLES
    except Exception:  # noqa: BLE001 - no fold table: plain fold still applies
        CONFUSABLES = {}
    t = unicodedata.normalize("NFKD", unicodedata.normalize("NFKC", title).translate(CONFUSABLES))
    t = "".join(c for c in t if not unicodedata.category(c).startswith("M")).casefold()
    return "".join(c for c in t if c.isalnum())


def check_title(raw: object, *, other_titles: Iterable[str] = ()) -> str:
    """Strict title for NEW input: NFKC, 3-60 visible characters, plain single spaces only, no blank-looking or invisible
    characters (U+3164, U+2800, zero-width, bidi, ...), no control characters, no stacked combining marks, and not equal
    (case/accent/lookalike-insensitive) to another tool's title."""
    if not isinstance(raw, str):
        raise ManifestError("title must be text")
    s = unicodedata.normalize("NFKC", raw).strip(" ")
    if not s or len(s) > MAX_TITLE:
        raise ManifestError(f"title must be {MIN_TITLE_VISIBLE}-{MAX_TITLE} characters")
    for c in s:
        cat = unicodedata.category(c)
        if cat in ("Cc", "Cf", "Co", "Cs", "Cn") or ord(c) in _BLANK_LOOKALIKES:
            raise ManifestError("title contains control, invisible or blank-looking characters")
        if c != " " and (cat[0] == "Z" or c.isspace()):
            raise ManifestError("title may only contain plain spaces")
    if "  " in s:
        raise ManifestError("title must not contain runs of spaces")
    run = 0
    for c in s:
        run = run + 1 if unicodedata.category(c) in ("Mn", "Me") else 0
        if run > 2:
            raise ManifestError("title has too many stacked combining marks")
    if sum(1 for c in s if _is_visible(c)) < MIN_TITLE_VISIBLE:
        raise ManifestError(f"title needs at least {MIN_TITLE_VISIBLE} visible characters")
    key = title_fold(s)
    if not key:
        raise ManifestError("title needs letters or digits")
    for o in other_titles:
        if isinstance(o, str) and title_fold(o) == key:
            raise ManifestError("another tool already has that title; pick a distinct one")
    return s



def _strict(d: object, allowed: Iterable[str], what: str) -> dict:
    if not isinstance(d, dict):
        raise ManifestError(f"{what} must be an object")
    allowed = set(allowed)
    for k in d:
        if not isinstance(k, str):
            raise ManifestError(f"{what} has a non-text key")
        if k.lower() in HUB_OWNED_KEYS:
            raise ManifestError(f"{what}: '{k}' is owned by the hub and cannot be set in a manifest")
        if k not in allowed:
            raise ManifestError(f"{what}: unknown field '{k}'")
    return d


def _int(v: object, what: str, lo: int, hi: int) -> int:
    if isinstance(v, bool) or not isinstance(v, int) or v < lo:
        raise ManifestError(f"{what} must be an integer >= {lo}")
    return min(v, hi)   # clamped, not refused: the hub caps whatever the manifest says


def _list(v: object, what: str, cap: int) -> list:
    if not isinstance(v, (list, tuple)):
        raise ManifestError(f"{what} must be a list")
    if len(v) > cap:
        raise ManifestError(f"{what} has too many entries (max {cap})")
    return list(v)


def edit_distance_le1(a: str, b: str) -> bool:
    """True when a and b are equal or one insert/delete/substitute/adjacent-swap apart."""
    if a == b:
        return True
    if abs(len(a) - len(b)) > 1:
        return False
    if len(a) == len(b):
        diff = [i for i in range(len(a)) if a[i] != b[i]]
        if len(diff) == 1:
            return True
        return len(diff) == 2 and diff[1] == diff[0] + 1 and a[diff[0]] == b[diff[1]] and a[diff[1]] == b[diff[0]]
    s, lg = (a, b) if len(a) < len(b) else (b, a)
    i = 0
    while i < len(s) and s[i] == lg[i]:
        i += 1
    return s[i:] == lg[i + 1:]


def _fold(name: str) -> str:
    try:   # reuse the hub's confusable folding when importable
        from hub.autonomy.domains import fold_name
        return fold_name(name)
    except Exception:  # noqa: BLE001
        return unicodedata.normalize("NFKC", name)


def check_name(name: object, *, shadow_names: Iterable[str] = (), other_forged: Iterable[str] = ()) -> str:
    """Name rules + shadowing refusal (6.7). ``shadow_names``: inventory tool names (prefixes stripped); the caller
    passes them. ``other_forged``: names of OTHER forged tools (typosquat check); the tool's own name is not in it."""
    if not isinstance(name, str) or not NAME.match(name):
        raise ManifestError("name must be 3-32 chars: lowercase letters, digits, underscore, starting with a letter")
    if _fold(name) != name:
        raise ManifestError("name contains lookalike characters")
    if name.startswith(RESERVED_PREFIXES):
        raise ManifestError("name uses a reserved prefix")
    padded = f"_{name}_"
    for raw in shadow_names:
        s = _fold(str(raw)).lower().strip("_")
        if not s:
            continue
        if name == s or edit_distance_le1(name, s) or f"_{s}_" in padded:
            raise ManifestError(f"name '{name}' is too close to the existing tool '{s}'")
    for o in other_forged:
        if o != name and edit_distance_le1(name, str(o)):
            raise ManifestError(f"name '{name}' is too close to the forged tool '{o}'")
    return name


_SCALARS = ("string", "integer", "number", "boolean")


def _scalar(spec: object, what: str, *, strict_strings: bool) -> dict:
    s = _strict(spec, {"type", "description", "maxLength", "enum", "minimum", "maximum"}, what)
    t = s.get("type")
    if t not in _SCALARS:
        raise ManifestError(f"{what}: type must be one of {list(_SCALARS)}")
    out: dict = {"type": t}
    if "description" in s:
        out["description"] = _text(s["description"], f"{what} description", 200)
    if t == "string":
        ml = s.get("maxLength")
        if ml is None:
            if strict_strings:
                raise ManifestError(f"{what}: every string needs maxLength <= {MAX_STR}")
            ml = MAX_STR
        out["maxLength"] = _int(ml, f"{what} maxLength", 0, MAX_STR)
        if "enum" in s:
            en = _list(s["enum"], f"{what} enum", MAX_ENUM)
            out["enum"] = [_text(e, f"{what} enum value", MAX_STR) for e in en]
            if not out["enum"]:
                raise ManifestError(f"{what}: enum may not be empty")
    elif "enum" in s or "maxLength" in s:
        raise ManifestError(f"{what}: enum/maxLength only apply to strings")
    if t in ("integer", "number"):
        for k in ("minimum", "maximum"):
            if k in s:
                v = s[k]
                if isinstance(v, bool) or not isinstance(v, (int, float)) or abs(v) > 10**12:
                    raise ManifestError(f"{what} {k} out of range")
                out[k] = v
    elif "minimum" in s or "maximum" in s:
        raise ManifestError(f"{what}: minimum/maximum only apply to numbers")
    return out


def _schema(raw: object, what: str, max_props: int, *, strict_strings: bool) -> dict:
    s = _strict(raw, {"type", "properties", "required", "additionalProperties"}, what)
    if s.get("type") != "object":
        raise ManifestError(f"{what} must have type 'object'")
    if s.get("additionalProperties", False) is not False:
        raise ManifestError(f"{what}: additionalProperties must be false")
    props = s.get("properties", {})
    if not isinstance(props, dict) or len(props) > max_props:
        raise ManifestError(f"{what}: at most {max_props} properties")
    out_props: dict = {}
    for pname, spec in props.items():
        if not isinstance(pname, str) or not _PROP.match(pname):
            raise ManifestError(f"{what}: bad property name {pname!r}")
        w = f"{what}.{pname}"
        if isinstance(spec, dict) and spec.get("type") == "array":
            a = _strict(spec, {"type", "items", "maxItems", "description"}, w)
            ent = {"type": "array", "items": _scalar(a.get("items"), f"{w}.items", strict_strings=strict_strings),
                   "maxItems": _int(a.get("maxItems", MAX_ITEMS), f"{w} maxItems", 0, MAX_ITEMS)}
            if "description" in a:
                ent["description"] = _text(a["description"], f"{w} description", 200)
            out_props[pname] = ent
        else:
            out_props[pname] = _scalar(spec, w, strict_strings=strict_strings)
    req = [_text(r, f"{what} required", 32) for r in _list(s.get("required", []), f"{what} required", max_props)]
    for r in req:
        if r not in out_props:
            raise ManifestError(f"{what}: required '{r}' is not a property")
    return {"type": "object", "properties": out_props, "required": sorted(set(req)), "additionalProperties": False}


def _canon_path(raw: str) -> list[str] | None:
    if "\x00" in raw or ".." in re.split(r"[\\/]", raw) or raw.startswith(("~", "\\\\", "//")):
        return None
    if not re.match(r"^([A-Za-z]:[\\/]|/)", raw):
        return None
    parts = [p.lower() for p in re.split(r"[\\/]+", raw) if p not in ("", ".")]
    return parts or None


def _root(raw: object, what: str) -> tuple[str, list[str]]:
    r = _text(raw, what, 260)
    parts = _canon_path(r)
    if parts is None:
        raise ManifestError(f"{what} {r!r} must be an absolute folder with no '..'")
    body = [x for x in parts if not x.endswith(":")]
    if not body or body[0] in _SYSTEM_DIRS or (body[0] in _HOME_PARENTS and len(body) < 3):
        raise ManifestError(f"{what} {r!r} is too broad: name a specific folder")
    return r, parts


def _permissions(raw: object, *, known_tools, deny_tools) -> Permissions:
    p = _strict(raw, PERM_KEYS, "permissions")
    tools = tuple(dict.fromkeys(_text(t, "tool name", 64) for t in _list(p.get("tools", []), "permissions.tools", MAX_TOOLS)))
    for t in tools:
        if t.startswith(FORBIDDEN_CALLEE_PREFIXES):
            raise ManifestError(f"a forged tool may not call '{t}' in v1")
        if any(c in t for c in "*?[]"):
            raise ManifestError("tool names must be exact (no patterns)")
        if t in deny_tools:
            raise ManifestError(f"tool '{t}' is on the broker deny list")
        if known_tools is not None and t not in known_tools:
            raise ManifestError(f"unknown tool '{t}'")
    reads, rparts = [], []
    for x in _list(p.get("paths_read", []), "paths_read", MAX_PATHS):
        s, parts = _root(x, "paths_read")
        reads.append(s)
        rparts.append(parts)
    writes = []
    for x in _list(p.get("paths_write", []), "paths_write", MAX_PATHS):
        s, parts = _root(x, "paths_write")
        if not any(parts[:len(r)] == r for r in rparts):
            raise ManifestError("paths_write must be inside paths_read")
        writes.append(s)
    hosts = []
    for h in _list(p.get("hosts", []), "hosts", MAX_HOSTS):
        h = _text(h, "host", 253)
        if (h != h.lower() or not h.isascii() or not _HOST.match(h) or re.match(r"^[\d.]+$", h)
                or h.endswith((".local", ".internal", ".localhost"))):
            raise ManifestError(f"host {h!r} must be a lowercase ASCII (punycode) public hostname")
        hosts.append(h)
    if _list(p.get("commands", []), "commands", 64):
        raise ManifestError("commands are not allowed in v1")
    devs = tuple(_text(d, "device", 64) for d in _list(p.get("devices", ["hub"]), "devices", 8)) or ("hub",)
    return Permissions(tools, tuple(reads), tuple(writes), tuple(dict.fromkeys(hosts)), (), devs)


def validate(raw: object, *, provenance: Provenance, known_tools: frozenset[str] | None = frozenset(),
             deny_tools: frozenset[str] = frozenset(), shadow_names: Iterable[str] = (),
             other_forged: Iterable[str] = (), other_titles: Iterable[str] = (),
             egress_of: Callable[[str], str] | None = None) -> ToolManifest:
    """Strict validation. ``known_tools``: the existing tool inventory (None skips the check: stored-row rebuilds
    only; never pass None for new input). ``shadow_names``/``other_forged``: see ``check_name``. ``egress_of``:
    tool -> 'local'|'cloud'; the manifest egress may not be lower than any permitted tool's (or than hosts imply)."""
    if not isinstance(raw, dict):
        raise ManifestError("manifest must be an object")
    raw = {k: v for k, v in raw.items() if k != "provenance"}   # hub-written: model values dropped
    try:
        size = len(json.dumps(raw, ensure_ascii=False, sort_keys=True).encode())
    except (TypeError, ValueError) as e:
        raise ManifestError("manifest must be plain JSON data") from e
    if size > MAX_MANIFEST_BYTES * 2:
        raise ManifestError("manifest too large")
    _strict(raw, TOP_KEYS, "manifest")
    required = {"name", "title", "description", "args_schema", "returns", "permissions"}
    if required - set(raw):
        raise ManifestError(f"manifest missing: {', '.join(sorted(required - set(raw)))}")
    if raw.get("schema", SCHEMA_VERSION) != SCHEMA_VERSION:
        raise ManifestError("unsupported schema version")
    name = check_name(raw["name"], shadow_names=shadow_names, other_forged=other_forged)
    title = _text(raw["title"], "title", MAX_TITLE)
    if known_tools is not None:                              # NEW input only; stored rows are rebuilt leniently
        title = check_title(title, other_titles=other_titles)
    desc = _text(raw["description"], "description", MAX_DESC)
    perms = _permissions(raw["permissions"], known_tools=known_tools, deny_tools=deny_tools)
    if known_tools:
        for w in set(_WORD.findall(_fold(desc).lower())):
            if w in known_tools and w not in perms.tools:
                raise ManifestError(f"description names the tool '{w}' which is not in permissions.tools")
    args = _schema(raw["args_schema"], "args_schema", MAX_ARG_PROPS, strict_strings=True)
    returns = _schema(raw["returns"], "returns", MAX_RETURN_PROPS, strict_strings=False)
    dr = _list(raw.get("declared_risk", []), "declared_risk", 3)
    for r in dr:
        if r not in AC_RISKS:
            raise ManifestError(f"declared_risk entries must be from {AC_RISKS}")
    declared = tuple(r for r in AC_RISKS if r in dr)
    lim = _strict(raw.get("limits", {}), LIMIT_KEYS, "limits")
    limits = Limits(**{k: _int(lim.get(k, LIMIT_DEFAULTS[k]), f"limits.{k}", 1, LIMIT_MAX[k]) for k in LIMIT_DEFAULTS})
    egress = raw.get("egress", "cloud")
    if egress not in ("local", "cloud"):
        raise ManifestError("egress must be 'local' or 'cloud'")
    if egress == "local":
        if perms.hosts or (perms.tools and egress_of is None) or (
                egress_of is not None and any(egress_of(t) != "local" for t in perms.tools)):
            raise ManifestError("egress 'local' is lower than what the permitted tools/hosts do")
    if provenance.session_taint not in SESSION_TAINTS:
        raise ManifestError("bad provenance taint")
    m = ToolManifest(SCHEMA_VERSION, name, title, desc, args, returns, declared, perms, limits, egress, provenance)
    if len(canonical_json(m)) > MAX_MANIFEST_BYTES:
        raise ManifestError(f"manifest exceeds {MAX_MANIFEST_BYTES} bytes")
    return m


def canonical_json(m: ToolManifest) -> bytes:
    """Sorted keys, no whitespace, NFC strings, provenance EXCLUDED."""
    return json.dumps(_nfc(m.to_dict()), sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def _len8(b: bytes) -> bytes:
    return len(b).to_bytes(8, "big")


def hash_parts(manifest_json: bytes, code: bytes, tests: bytes) -> str:
    return hashlib.sha256(b"iris-forge-v1\0" + _len8(manifest_json) + manifest_json + _len8(code) + code
                          + _len8(tests) + tests).hexdigest()


def check_bundle_sizes(code: bytes, tests: bytes) -> None:
    if not isinstance(code, bytes) or not isinstance(tests, bytes):
        raise ManifestError("code and tests must be bytes")
    if len(code) > MAX_CODE_BYTES or len(tests) > MAX_TEST_BYTES:
        raise ManifestError("code or tests too large")
    for b, what in ((code, "code"), (tests, "tests")):
        if b"\x00" in b:
            raise ManifestError(f"{what} contains NUL bytes")
        try:
            b.decode("utf-8")
        except UnicodeDecodeError as e:
            raise ManifestError(f"{what} is not valid UTF-8") from e


def bundle_hash(manifest: ToolManifest, code: bytes, tests: bytes) -> str:
    check_bundle_sizes(code, tests)
    return hash_parts(canonical_json(manifest), code, tests)


def from_stored(manifest_json: bytes | str, provenance: Provenance) -> ToolManifest:
    """Rebuild a manifest from its canonical JSON (store reads). Structural validation only (no inventory)."""
    raw = json.loads(manifest_json)
    return validate(raw, provenance=provenance, known_tools=None, deny_tools=frozenset(), shadow_names=(),
                    other_forged=(), egress_of=lambda _t: "local")  # re-check skipped: already validated
