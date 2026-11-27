"""Forge static checker (chunk F1-b): an ALLOWLIST-first, AST-only gate for forged tool code.

Design: docs/plans/2026-11-21-tool-catalog-and-forge.md sections 6.1, 6.4, 6.5, 6.13.

    check(source, manifest_permissions) -> Verdict

Hard guarantees of this module:
* PURE static analysis. The code under analysis is only ever handed to ``ast.parse`` (which does not execute, import or
  constant-fold anything). It is never compiled, imported or run.
* Pure standard library: no hub imports (``manifest_permissions`` is a plain dict or any object with attributes).
* Cheap on hostile input: size / line / line-length caps are enforced BEFORE ``ast.parse``; ``RecursionError``,
  ``MemoryError``, ``SyntaxError``, ``ValueError`` from the parser become rejections; ``check`` never raises.
* Allowlist first: only the node types in ``ALLOWED_NODES`` and the modules in ``ALLOWED_IMPORTS`` are accepted;
  everything else is a violation. Denylists (builtins, attributes) exist on top for precise error codes and as the
  second layer for things reachable from allowed modules.

This is defence in depth, not the security boundary (see section 6.5 "Honest limit"): the real boundary is the broker
plus the OS-level sandbox.

Entry contract: exactly one top-level ``def run(args, iris=None)`` (``args`` first, optional ``iris`` second, nothing
else), plus imports, constants, pure helper functions and plain classes. Violation severities: ``error`` blocks the
tool, ``warning`` is shown to the owner but does not block.
"""
from __future__ import annotations

import ast
import builtins
import hashlib
import re
import string
import tokenize
import io
import unicodedata
import warnings
from dataclasses import dataclass, field
from typing import Any, Iterable, Optional

from hub.forge.allowlist import (  # pure data module (no hub imports): the per-module ATTRIBUTE allowlist
    MODULE_ATTRS, RE_PATTERN_FUNCS, SAFE_MATCH_CLASSES, SAFE_MATCH_KEYWORDS, SUBMODULES,
)

# ---------------------------------------------------------------------------------------------------------------- limits
MAX_SOURCE_BYTES = 16_384
MAX_LINES = 400
MAX_LINE_LEN = 300
MAX_NODES = 4_000
MAX_DEPTH = 60              # AST depth (expressions included)
MAX_NESTING = 6             # compound-statement nesting inside the module
MAX_FUNC_LINES = 80
MAX_STR_LITERAL = 300
MAX_LITERAL_BYTES = 4_096
MAX_INT_BITS = 4_096
MAX_REPEAT_LEN = 100_000
MAX_REGEX_LEN = 200
MAX_VIOLATIONS = 200
MAX_REGEX_REPEATS = 24     # conservative complexity bound: repeat operators in one pattern

# Bump on EVERY rule change (new check, tightened list, changed allowlist). Stored verdicts remember the version they
# were produced under; a stored non-draft version checked under an older version is re-checked at startup / verify.
CHECKER_VERSION = 2        # 1 = F1-b, 2 = SA-F1 fixes (attribute allowlist, MatchClass, alias tracking, regex semantics)

ERROR = "error"
WARNING = "warning"

# ------------------------------------------------------------------------------------------------------------- allowlists
ALLOWED_IMPORTS = frozenset({
    "math", "cmath", "statistics", "json", "re", "datetime", "calendar", "decimal", "fractions", "itertools",
    "functools", "collections", "string", "textwrap", "unicodedata", "base64", "hashlib", "hmac", "secrets", "random",
    "heapq", "bisect", "operator", "typing", "enum", "uuid", "difflib", "html", "ipaddress", "csv",
    "__future__",
})
ALLOWED_SUBMODULES = frozenset({"collections.abc"})
# Imports that look "nearly allowed" but are deliberately not (kept as documentation and for tests).
NONDETERMINISTIC_IMPORTS = frozenset({"random", "secrets"})

SELF_GOVERNANCE_MODULES = frozenset({"hub", "iris_forge", "iris"})

# Names that can never be referenced, called, bound or shadowed.
FORBIDDEN_BUILTINS = frozenset({
    "eval", "exec", "compile", "__import__", "open", "getattr", "setattr", "delattr", "hasattr", "globals", "locals",
    "vars", "dir", "memoryview", "breakpoint", "input", "help", "exit", "quit", "super", "copyright", "credits",
    "license", "__build_class__", "__builtins__", "__loader__", "__spec__", "execfile", "reload", "classmethod",
    "staticmethod", "property",
})
RESERVED_NAMES = frozenset({"iris", "run"})

BUILTIN_NAMES = frozenset(n for n in dir(builtins) if not n.startswith("_"))

FRAME_ATTRS = frozenset({
    "gi_frame", "gi_code", "gi_yieldfrom", "cr_frame", "cr_code", "cr_await", "cr_origin", "ag_frame", "ag_code",
    "ag_await", "f_back", "f_globals", "f_locals", "f_builtins", "f_code", "f_trace", "tb_frame", "tb_next",
    "tb_lasti", "cell_contents", "func_globals", "func_code", "im_func", "im_self", "co_code", "co_consts", "co_names", "_getframe",
    "_current_frames", "mro",
})
# Attribute names that equal dangerous module names: transitive module access from an allowed module (``typing.sys``).
DANGEROUS_ATTR_MODULES = frozenset({
    "os", "sys", "io", "builtins", "subprocess", "socket", "ctypes", "importlib", "inspect", "gc", "threading",
    "signal", "pickle", "marshal", "shutil", "pathlib", "tempfile", "platform", "codecs", "types", "linecache",
    "weakref", "copyreg", "reprlib", "contextlib", "warnings", "traceback", "atexit", "ast", "dis", "opcode",
    "tokenize", "keyword", "posix", "nt", "pwd", "glob", "fnmatch", "zipimport", "pkgutil", "runpy", "code", "codeop",
    "site", "sysconfig", "webbrowser", "asyncio", "multiprocessing", "sqlite3", "mmap", "select", "ssl", "http",
    "urllib", "encodings", "_io", "_thread", "_ctypes", "_weakref",
})
# Reflective / eval-like helpers reachable from allowed modules (they are getattr / eval in disguise).
FORBIDDEN_ATTRS = frozenset({
    "attrgetter", "methodcaller", "get_type_hints", "ForwardRef", "singledispatch", "singledispatchmethod",
    "Formatter", "vformat", "get_field", "make_dataclass", "get_annotations", "_eval_type", "_make_forward_ref",
})
CLOCK_ATTRS = frozenset({"now", "utcnow", "today", "fromtimestamp", "utcfromtimestamp"})
NONDET_ATTRS = frozenset({"uuid1", "uuid4"})

ALLOWED_DUNDER_DEFS = frozenset({
    "__init__", "__post_init__", "__repr__", "__str__", "__eq__", "__ne__", "__lt__", "__le__", "__gt__", "__ge__",
    "__hash__", "__len__", "__iter__", "__next__", "__contains__", "__getitem__", "__setitem__", "__bool__",
    "__add__", "__sub__", "__mul__", "__neg__", "__abs__", "__radd__", "__rmul__", "__rsub__",
})
ALLOWED_CLASS_BASES = frozenset({
    "object", "Enum", "IntEnum", "StrEnum", "Flag", "IntFlag", "NamedTuple", "TypedDict", "Exception", "ValueError",
    "TypeError", "KeyError", "RuntimeError", "LookupError", "ArithmeticError", "Protocol", "Generic",
})
IRIS_API = frozenset({"call", "now", "random", "log"})
# Tools a forged tool may never request, whatever the manifest says (UD-F3 / UD-F8 and the broker deny list).
DENIED_TOOL_NAMES = frozenset({
    "execute_command", "run_python", "shell", "run_shell", "powershell", "cmd", "set_setting", "forge_submit",
    "forge_promote", "schedule", "grant", "approve",
})
DENIED_TOOL_PREFIXES = ("forge__", "skill__", "mcp__", "forge_", "autonomy_")

SELF_GOV_TERMS = (
    "hubagent", "hubautonomy", "hubforge", "hubtools", "hubauth", "hubsettings", "hubsandbox", "hubproactive",
    "hubmain", "irisdb", "irisforge", "apiautonomy", "apisettings", "apiapprovals", "apigrants", "apiforge",
    "autonomydial", "killswitch", "adminonly", "toolsregistry", "agentrisk",
)
_ENV_RE = re.compile(r"(?<![a-z0-9])\.env(?![a-z0-9])")

_CONFUSABLES = {ord(k): v for k, v in {
    "а": "a", "е": "e", "о": "o", "р": "p", "с": "c", "х": "x", "у": "y", "і": "i", "ј": "j", "һ": "h", "ѕ": "s",
    "ԁ": "d", "ԛ": "q", "ԝ": "w", "б": "6", "в": "b", "м": "m", "н": "h", "к": "k", "т": "t", "г": "r", "α": "a",
    "ε": "e", "ο": "o", "ρ": "p", "ι": "i", "ν": "v", "κ": "k", "ı": "i", "․": ".", "‧": ".", "∕": "/", "⁄": "/",
    "⧵": "/",
}.items()}


def _names(*classes: str) -> frozenset:
    return frozenset(classes)


_OPS = "Load Store Del And Or Add Sub Mult MatMult Div Mod Pow LShift RShift BitOr BitXor BitAnd FloorDiv Invert Not UAdd USub Eq NotEq Lt LtE Gt GtE Is IsNot In NotIn".split()
ALLOWED_NODES = frozenset(_OPS) | frozenset({
    "Module", "FunctionDef", "ClassDef", "Return", "Delete", "Assign", "AugAssign", "AnnAssign", "For", "While", "If",
    "Raise", "Try", "Assert", "Import", "ImportFrom", "Expr", "Pass", "Break", "Continue", "Match", "match_case",
    "MatchValue", "MatchSingleton", "MatchSequence", "MatchMapping", "MatchClass", "MatchStar", "MatchAs", "MatchOr",
    "BoolOp", "NamedExpr", "BinOp", "UnaryOp", "Lambda", "IfExp", "Dict", "Set", "ListComp", "SetComp", "DictComp",
    "GeneratorExp", "Yield", "YieldFrom", "Compare", "Call", "FormattedValue", "JoinedStr", "Constant", "Attribute",
    "Subscript", "Starred", "Name", "List", "Tuple", "Slice", "ExceptHandler", "arguments", "arg", "keyword", "alias",
    "comprehension",
})
_DISALLOWED_CODES = {
    "AsyncFunctionDef": "async", "Await": "async", "AsyncFor": "async", "AsyncWith": "async",
    "Global": "global_nonlocal", "Nonlocal": "global_nonlocal", "With": "disallowed_node",
    "TryStar": "disallowed_node", "TypeAlias": "disallowed_node", "Interactive": "disallowed_node",
    "Expression": "disallowed_node", "FunctionType": "disallowed_node",
}

_TOP_CALLS = frozenset({
    "re.compile", "frozenset", "tuple", "set", "list", "dict", "range", "collections.namedtuple",
    "collections.OrderedDict", "decimal.Decimal", "fractions.Fraction", "typing.TypeVar", "enum.auto",
    "datetime.timedelta", "datetime.date", "datetime.time", "datetime.timezone", "str", "int", "float", "bytes",
    "len", "sorted", "min", "max", "sum", "abs", "round", "zip", "map", "reversed",
})
_RE_FUNCS = frozenset({"compile", "search", "match", "fullmatch", "split", "findall", "finditer", "sub", "subn"})
_PATH_RE = re.compile(r"^(?:[A-Za-z]:[\\/]|\\\\|~[\\/]|/[A-Za-z0-9_.\-]+/|\.\.[\\/])")
_URL_RE = re.compile(r"\b[a-z][a-z0-9+.\-]*://(?:[^/\s@]*@)?([^/\s:?#]+)")
_CODING_RE = re.compile(r"^[ \t\f]*#.*?coding[:=][ \t]*[-\w.]+")
_DECODE_ATTRS = frozenset({
    "b64decode", "b32decode", "b16decode", "a85decode", "b85decode", "urlsafe_b64decode", "standard_b64decode",
    "fromhex", "unhexlify", "b32hexdecode",
})


def _rules_digest() -> str:
    """SHA-256 over every allowlist / denylist that decides a verdict, so a rule edit that forgets to bump
    CHECKER_VERSION still changes the recorded identity (``checker_id``)."""
    parts = [
        ("modules", sorted(ALLOWED_IMPORTS)), ("submodules", sorted(ALLOWED_SUBMODULES)),
        ("attrs", sorted((k, sorted(v)) for k, v in MODULE_ATTRS.items())),
        ("nodes", sorted(ALLOWED_NODES)), ("builtins", sorted(FORBIDDEN_BUILTINS)), ("frame", sorted(FRAME_ATTRS)),
        ("danger", sorted(DANGEROUS_ATTR_MODULES)), ("forbidden_attrs", sorted(FORBIDDEN_ATTRS)),
        ("dunders", sorted(ALLOWED_DUNDER_DEFS)), ("bases", sorted(ALLOWED_CLASS_BASES)),
        ("deny_tools", sorted(DENIED_TOOL_NAMES)), ("deny_prefixes", list(DENIED_TOOL_PREFIXES)),
        ("match", sorted(SAFE_MATCH_CLASSES)), ("match_kw", sorted((k, sorted(v)) for k, v in SAFE_MATCH_KEYWORDS.items())),
        ("re", sorted(RE_PATTERN_FUNCS)), ("limits", [MAX_SOURCE_BYTES, MAX_LINES, MAX_LINE_LEN, MAX_NODES, MAX_DEPTH,
                                                       MAX_NESTING, MAX_REGEX_REPEATS, MAX_REGEX_LEN]),
    ]
    return hashlib.sha256(repr(parts).encode("utf-8")).hexdigest()


RULES_DIGEST = _rules_digest()


def checker_id() -> str:
    """``<CHECKER_VERSION>:<first 16 hex of RULES_DIGEST>``: the identity recorded with every stored verdict."""
    return "%d:%s" % (CHECKER_VERSION, RULES_DIGEST[:16])


# ------------------------------------------------------------------------------------------------------------ result types
@dataclass(frozen=True)
class Violation:
    code: str
    line: int
    col: int
    message: str
    severity: str = ERROR


@dataclass(frozen=True)
class Verdict:
    accepted: bool
    violations: tuple[Violation, ...] = ()
    hops: tuple[str, ...] = ()           # literal tool names passed to iris.call (feeds risk inference)
    literal_bytes: int = 0
    checker_version: int = CHECKER_VERSION   # the rule set that produced this verdict (see checker_id())
    rules_digest: str = RULES_DIGEST

    @property
    def errors(self) -> tuple[Violation, ...]:
        return tuple(v for v in self.violations if v.severity == ERROR)

    @property
    def warnings(self) -> tuple[Violation, ...]:
        return tuple(v for v in self.violations if v.severity == WARNING)

    @property
    def codes(self) -> frozenset:
        return frozenset(v.code for v in self.violations)

    @property
    def error_codes(self) -> frozenset:
        return frozenset(v.code for v in self.errors)

    @property
    def ok(self) -> bool:
        return self.accepted


# ----------------------------------------------------------------------------------------------------------------- helpers
def _fold(text: str) -> str:
    t = unicodedata.normalize("NFKC", text)
    t = "".join(c for c in t if unicodedata.category(c) not in ("Cf", "Cc"))
    return unicodedata.normalize("NFKC", t.translate(_CONFUSABLES)).lower()


def _norm_path(p: str) -> str:
    return _fold(p).replace("\\", "/").rstrip("/")


def _perm_list(perms: Any, *keys: str) -> tuple[str, ...]:
    out: list[str] = []
    for k in keys:
        if perms is None:
            break
        v = perms.get(k) if isinstance(perms, dict) else getattr(perms, k, None)
        if isinstance(v, (str, bytes)) or v is None:
            continue
        try:
            out.extend(str(x) for x in v)
        except TypeError:
            continue
    return tuple(out)


def _regex_issue(pattern: str) -> Optional[str]:
    """Return a reason when ``pattern`` is a ReDoS shape (or unparsable), else None. Static: only parses."""
    if len(pattern) > MAX_REGEX_LEN:
        return "pattern longer than %d characters" % MAX_REGEX_LEN
    try:
        try:
            from re import _parser as sre_parse  # type: ignore[attr-defined]
        except ImportError:  # pragma: no cover (python < 3.11)
            import sre_parse  # type: ignore[no-redef]
        tree = sre_parse.parse(pattern)
        unbounded = sre_parse.MAXREPEAT
    except Exception as exc:  # re.error, RecursionError, OverflowError, ...
        return "pattern does not parse (%s)" % type(exc).__name__
    reps = {"MAX_REPEAT", "MIN_REPEAT", "POSSESSIVE_REPEAT"}

    def name(op: Any) -> str:
        return getattr(op, "name", str(op))

    def subs(op: str, av: Any) -> list:
        if op in reps:
            return [av[2]]
        if op == "SUBPATTERN":
            return [av[3]]
        if op == "BRANCH":
            return list(av[1])
        if op in ("ASSERT", "ASSERT_NOT"):
            return [av[1]]
        if op == "ATOMIC_GROUP":
            return [av]
        if op == "GROUPREF_EXISTS":
            return [x for x in av[1:] if x is not None]
        return []

    def contains(p: Any, pred, depth=0) -> bool:
        if depth > 60:
            return True
        for op, av in p:
            o = name(op)
            if pred(o, av):
                return True
            for sp in subs(o, av):
                if contains(sp, pred, depth + 1):
                    return True
        return False

    def first_key(p: Any) -> Any:
        for op, av in p:
            o = name(op)
            if o == "LITERAL":
                return ("L", av)
            if o == "IN":
                return ("I", repr(av))
            if o == "SUBPATTERN":
                return first_key(av[3])
            return ("O", o)
        return ("E",)

    def walk(p: Any, in_big: bool, depth=0) -> Optional[str]:
        if depth > 60:
            return "pattern nesting too deep"
        n_unb = 0
        run = 0                      # consecutive unbounded repeats (`\d+\d+\d+`: polynomial blow-up)
        for op, av in p:
            o = name(op)
            if o in reps and av[1] == unbounded:
                run += 1
                if run >= 3:
                    return "three or more adjacent unbounded repeats (polynomial backtracking)"
            else:
                run = 0
            if o in reps:
                lo, hi, body = av
                big = hi == unbounded or hi >= 50
                if hi != unbounded and hi > 1000:
                    return "counted repeat larger than 1000"
                if hi == unbounded:
                    n_unb += 1
                outer_unb = hi == unbounded or hi >= 50
                if (outer_unb and contains(body, lambda x, a: x in reps and (a[1] == unbounded or a[1] > 1))) or (
                        hi >= 8 and contains(body, lambda x, a: x in reps and a[0] != a[1])):
                    return "nested quantifier (catastrophic backtracking)"
                if hi >= 8 and contains(body, lambda x, a: x == "BRANCH" and _overlapping(a[1])):
                    return "overlapping alternation inside a counted repeat"
                if big and contains(body, lambda x, a: x == "GROUPREF"):
                    return "backreference inside an unbounded repeat"
                if big and contains(body, lambda x, a: x == "BRANCH" and _overlapping(a[1])):
                    return "overlapping alternation inside an unbounded repeat"
                r = walk(body, in_big or big, depth + 1)
                if r:
                    return r
            else:
                for sp in subs(o, av):
                    r = walk(sp, in_big, depth + 1)
                    if r:
                        return r
        if n_unb > 3:
            return "more than three unbounded repeats in one sequence"
        return None

    def _overlapping(branches: list) -> bool:
        keys = [first_key(b) for b in branches]
        return len(set(keys)) != len(keys) or any(k[0] in ("O", "E") for k in keys)

    n_reps = [0]

    def count(p: Any, depth=0) -> None:
        if depth > 60:
            n_reps[0] += MAX_REGEX_REPEATS
            return
        for op, av in p:
            o = name(op)
            if o in reps:
                n_reps[0] += 1
            for sp in subs(o, av):
                count(sp, depth + 1)

    count(tree)
    if n_reps[0] > MAX_REGEX_REPEATS:
        return "more than %d repeat operators (complexity bound)" % MAX_REGEX_REPEATS
    return walk(tree, False)


def _fmt_fields(fmt: str, depth: int = 0) -> Optional[str]:
    """Return a problem description if a str.format template does attribute traversal, else None."""
    if depth > 3:
        return "format spec nested too deeply"
    try:
        parsed = list(string.Formatter().parse(fmt))
    except ValueError as exc:
        return "malformed format string (%s)" % exc
    for _lit, fname, spec, _conv in parsed:
        if fname is None:
            continue
        if "." in fname:
            return "attribute traversal in format field %r" % fname
        if spec:
            r = _fmt_fields(spec, depth + 1)
            if r:
                return r
    return None


def _const_int(node: ast.AST, depth: int = 0) -> Optional[int]:
    """Safely evaluate a tiny constant integer expression; never materialises a huge value (returns bits cap marker)."""
    if depth > 12:
        return None
    if isinstance(node, ast.Constant) and type(node.value) is int:
        return node.value
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.USub, ast.UAdd)):
        v = _const_int(node.operand, depth + 1)
        return None if v is None else (-v if isinstance(node.op, ast.USub) else v)
    if isinstance(node, ast.BinOp):
        a, b = _const_int(node.left, depth + 1), _const_int(node.right, depth + 1)
        if a is None or b is None:
            return None
        try:
            if isinstance(node.op, ast.Pow):
                if b < 0:
                    return None
                if abs(a) > 1 and (b * max(abs(a).bit_length(), 1)) > MAX_INT_BITS * 4:
                    return 1 << (MAX_INT_BITS * 8)  # sentinel: far over the cap
                return a ** b
            if isinstance(node.op, ast.LShift):
                if b < 0 or b > MAX_INT_BITS * 4:
                    return 1 << (MAX_INT_BITS * 8)
                return a << b
            if isinstance(node.op, ast.Mult):
                return a * b
            if isinstance(node.op, ast.Add):
                return a + b
            if isinstance(node.op, ast.Sub):
                return a - b
            if isinstance(node.op, ast.FloorDiv) and b != 0:
                return a // b
        except (OverflowError, MemoryError, ValueError):
            return 1 << (MAX_INT_BITS * 8)
    return None


# ------------------------------------------------------------------------------------------------------------------ checker
class _Checker:
    def __init__(self, perms: Any) -> None:
        self.tools = {_fold(t) for t in _perm_list(perms, "tools", "tools_called")}
        self.tools_raw = set(_perm_list(perms, "tools", "tools_called"))
        self.paths = tuple(_norm_path(p) for p in _perm_list(perms, "paths", "paths_read", "paths_write") if p)
        self.hosts = {_fold(h) for h in _perm_list(perms, "hosts")}
        self.v: list[Violation] = []
        self.hops: list[str] = []
        self.nodes = 0
        self.literal_bytes = 0
        self.aliases: dict[str, str] = {}      # local name -> dotted target (modules and from-imported names)
        self.modules: set[str] = set()         # local names bound to MODULES
        self.modalias: dict[str, str] = {}     # local name -> qualified ALLOWLISTED module (``collections.abc``)
        self.import_origins: dict[str, set] = {}   # local name -> every origin an import binds it to
        self.binds: list[tuple[str, ast.AST]] = []  # non-import bindings (assign/arg/def/except/match/for ...)
        self.bound_names: set[str] = set()
        self.consts: dict[str, str] = {}       # top-level NAME = "string constant"
        self.docstrings: set[int] = set()
        self.func_taint: list[set[str]] = [set()]
        self.func_stack: list[str] = []
        self.run_count = 0
        self.stop = False

    # -- reporting
    def add(self, code: str, node: Any, msg: str, sev: str = ERROR) -> None:
        if len(self.v) >= MAX_VIOLATIONS:
            return
        line = getattr(node, "lineno", 0) or 0
        col = getattr(node, "col_offset", 0) or 0
        self.v.append(Violation(code, int(line), int(col), msg, sev))

    # -- name resolution
    def qual(self, node: ast.AST) -> Optional[str]:
        if isinstance(node, ast.Name):
            return self.aliases.get(node.id, node.id)
        if isinstance(node, ast.Attribute):
            base = self.qual(node.value)
            return None if base is None else base + "." + node.attr
        return None

    # -- prepass
    def prepass(self, tree: ast.Module) -> None:
        for n in ast.walk(tree):
            if isinstance(n, ast.Import):
                for a in n.names:
                    local = a.asname or a.name.split(".")[0]
                    origin = a.name if a.asname else a.name.split(".")[0]
                    self.aliases[local] = origin
                    self.modules.add(local)
                    self.import_origins.setdefault(local, set()).add(origin)
                    if origin in MODULE_ATTRS:
                        self.modalias[local] = origin
            elif isinstance(n, ast.ImportFrom) and n.module and not n.level:
                for a in n.names:
                    if a.name != "*":
                        local, origin = a.asname or a.name, n.module + "." + a.name
                        self.aliases[local] = origin
                        self.import_origins.setdefault(local, set()).add(origin)
                        if origin in SUBMODULES and a.name in MODULE_ATTRS.get(n.module, ()):
                            self.modalias[local] = origin     # `from collections import abc` binds a MODULE
                            self.modules.add(local)
        for st in tree.body:
            if (isinstance(st, ast.Assign) and len(st.targets) == 1 and isinstance(st.targets[0], ast.Name)
                    and isinstance(st.value, ast.Constant) and isinstance(st.value.value, str)):
                self.consts[st.targets[0].id] = st.value.value
        # A const name that is rebound anywhere else (assignment, parameter, loop target, import alias, ...) is no longer
        # a trustworthy literal: `TPL = '{0}'` then `TPL = args['t']; TPL.format(x)` must stay "dynamic".
        stores: dict[str, int] = {}
        for n in ast.walk(tree):
            if isinstance(n, ast.Name) and isinstance(n.ctx, (ast.Store, ast.Del)):
                stores[n.id] = stores.get(n.id, 0) + 1
                self.binds.append((n.id, n))
            elif isinstance(n, ast.arg):
                stores[n.arg] = stores.get(n.arg, 0) + 2
                self.binds.append((n.arg, n))
            elif isinstance(n, (ast.FunctionDef, ast.ClassDef)):
                stores[n.name] = stores.get(n.name, 0) + 2
                self.binds.append((n.name, n))
            elif isinstance(n, ast.ExceptHandler) and n.name:
                stores[n.name] = stores.get(n.name, 0) + 2
                self.binds.append((n.name, n))
            elif isinstance(n, (ast.MatchAs, ast.MatchStar)) and n.name:
                stores[n.name] = stores.get(n.name, 0) + 2
                self.binds.append((n.name, n))
            elif isinstance(n, ast.MatchMapping) and n.rest:
                self.binds.append((n.rest, n))
            elif isinstance(n, ast.alias):
                nm = n.asname or n.name.split(".")[0]
                stores[nm] = stores.get(nm, 0) + 2
        for k in list(self.consts):
            if stores.get(k, 0) != 1:
                del self.consts[k]
        self.bound_names = {nm for nm, _n in self.binds}
        # SA-F1 #3: a name that is bound to a MODULE (or to a pattern-taking ``re`` callable) by an import may never be
        # rebound, re-imported as something else, or shadowed anywhere (flow-insensitive, conservative).
        for nm, bn in self.binds:
            if self.guarded_import_name(nm):
                self.add("module_rebind", bn, "`%s` is an imported module/alias and cannot be rebound or shadowed" % nm)
        for nm, origins in self.import_origins.items():
            if len(origins) > 1 and self.guarded_import_name(nm):
                self.add("module_rebind", tree, "`%s` is imported more than once with different origins" % nm)
        for n in ast.walk(tree):
            if isinstance(n, (ast.Module, ast.FunctionDef, ast.ClassDef)) and n.body:
                f = n.body[0]
                if isinstance(f, ast.Expr) and isinstance(f.value, ast.Constant) and isinstance(f.value.value, str):
                    self.docstrings.add(id(f.value))

    # -- module contract
    def check_module(self, tree: ast.Module) -> None:
        runs = [s for s in tree.body if isinstance(s, ast.FunctionDef) and s.name == "run"]
        for i, st in enumerate(tree.body):
            if isinstance(st, (ast.Import, ast.ImportFrom, ast.FunctionDef, ast.ClassDef)):
                continue
            if isinstance(st, ast.Expr) and i == 0 and isinstance(st.value, ast.Constant) and isinstance(st.value.value, str):
                continue
            if isinstance(st, ast.Pass):
                continue
            if isinstance(st, (ast.Assign, ast.AnnAssign)):
                tgts = st.targets if isinstance(st, ast.Assign) else [st.target]
                value = st.value
                if all(isinstance(t, ast.Name) for t in tgts) and (value is None or self.const_expr(value)):
                    continue
            self.add("top_level_statement", st,
                     "only imports, constants, def and class are allowed at module level (found %s)" % type(st).__name__)
        if not runs:
            self.add("missing_run", tree, "the tool must define exactly one top-level `def run(args, iris=None)`")
        if len(runs) > 1:
            self.add("duplicate_run", runs[1], "`run` is defined more than once")
        for r in runs:
            a = r.args
            names = [x.arg for x in a.posonlyargs + a.args]
            ok = (names in (["args"], ["args", "iris"]) and not a.vararg and not a.kwarg and not a.kwonlyargs
                  and not a.defaults and not a.kw_defaults) or (
                names == ["args", "iris"] and len(a.defaults) == 1 and isinstance(a.defaults[0], ast.Constant)
                and a.defaults[0].value is None and not a.vararg and not a.kwarg and not a.kwonlyargs)
            if not ok:
                self.add("bad_run_signature", r, "`run` must be `def run(args, iris=None)` with no other parameters")
            if r.decorator_list:
                self.add("decorator", r, "`run` must not be decorated")

    def const_expr(self, n: ast.AST, depth: int = 0) -> bool:
        if depth > 20:
            return False
        if isinstance(n, ast.Constant):
            return True
        if isinstance(n, (ast.Tuple, ast.List, ast.Set)):
            return all(self.const_expr(e, depth + 1) for e in n.elts)
        if isinstance(n, ast.Dict):
            return all(k is not None and self.const_expr(k, depth + 1) for k in n.keys) and all(
                self.const_expr(x, depth + 1) for x in n.values)
        if isinstance(n, ast.UnaryOp):
            return self.const_expr(n.operand, depth + 1)
        if isinstance(n, ast.BinOp):
            return self.const_expr(n.left, depth + 1) and self.const_expr(n.right, depth + 1)
        if isinstance(n, ast.Name):
            return isinstance(n.ctx, ast.Load)
        if isinstance(n, ast.Attribute):
            q = self.qual(n)
            return q is not None and isinstance(n.value, (ast.Name, ast.Attribute)) and self.root_is_module(n)
        if isinstance(n, ast.Subscript):
            return self.const_expr(n.value, depth + 1) and self.const_expr(n.slice, depth + 1)
        if isinstance(n, ast.Slice):
            return all(x is None or self.const_expr(x, depth + 1) for x in (n.lower, n.upper, n.step))
        if isinstance(n, ast.Call):
            q = self.qual(n.func)
            return (q in _TOP_CALLS and all(self.const_expr(a, depth + 1) for a in n.args)
                    and all(self.const_expr(k.value, depth + 1) for k in n.keywords if k.arg))
        return False

    def root_is_module(self, n: ast.AST) -> bool:
        while isinstance(n, ast.Attribute):
            n = n.value
        return isinstance(n, ast.Name) and n.id in self.modules

    @staticmethod
    def _is_re_origin(origin: str) -> bool:
        return origin.startswith("re.") and origin[3:] in RE_PATTERN_FUNCS

    def guarded_import_name(self, name: str) -> bool:
        if name in self.modules or name in self.modalias:
            return True
        return any(self._is_re_origin(o) for o in self.import_origins.get(name, ()))

    def module_of(self, n: ast.AST) -> Optional[str]:
        """Qualified allowlisted module an expression statically denotes (``math``, ``collections.abc``), else None."""
        if isinstance(n, ast.Name):
            return self.modalias.get(n.id)
        if isinstance(n, ast.Attribute):
            m = self.module_of(n.value)
            if m is not None and n.attr in MODULE_ATTRS[m] and (m + "." + n.attr) in MODULE_ATTRS:
                return m + "." + n.attr
        return None

    def rooted_in_import(self, n: ast.AST) -> bool:
        while isinstance(n, ast.Attribute):
            n = n.value
        return isinstance(n, ast.Name) and n.id in self.aliases

    # -- main walk
    def walk(self, node: ast.AST, parent: Optional[ast.AST], depth: int, nest: int) -> None:
        if self.stop:
            return
        self.nodes += 1
        if self.nodes > MAX_NODES:
            self.add("too_many_nodes", node, "more than %d syntax nodes" % MAX_NODES)
            self.stop = True
            return
        if depth > MAX_DEPTH:
            self.add("too_deep", node, "syntax tree deeper than %d levels" % MAX_DEPTH)
            self.stop = True
            return
        tname = type(node).__name__
        if tname not in ALLOWED_NODES:
            self.add(_DISALLOWED_CODES.get(tname, "disallowed_node"), node, "%s is not allowed in forged tools" % tname)
            return  # do not descend into constructs we refuse
        handler = getattr(self, "n_" + tname, None)
        child_nest = nest
        if tname in ("If", "For", "While", "Try", "Match", "FunctionDef", "ClassDef"):
            if tname in ("FunctionDef", "ClassDef") and isinstance(parent, ast.Module):
                child_nest = 0
            else:
                child_nest = nest + 1
                if child_nest > MAX_NESTING:
                    self.add("nesting_too_deep", node, "statements nested deeper than %d levels" % MAX_NESTING)
                    return
        if handler is not None:
            skip = handler(node, parent)
            if skip:
                return
        pushed = False
        if tname == "FunctionDef":
            self.func_stack.append(node.name)  # type: ignore[attr-defined]
            self.func_taint.append(self.taint_of(node))
            pushed = True
        for child in ast.iter_child_nodes(node):
            self.walk(child, node, depth + 1, child_nest)
        if pushed:
            self.func_stack.pop()
            self.func_taint.pop()

    def taint_of(self, fn: ast.AST) -> set:
        tainted: set[str] = set()
        for _ in range(2):
            for n in ast.walk(fn):
                if isinstance(n, (ast.Assign, ast.AnnAssign, ast.AugAssign, ast.NamedExpr)):
                    val = n.value
                    if val is None:
                        continue
                    hit = False
                    for s in ast.walk(val):
                        if isinstance(s, ast.Call) and isinstance(s.func, (ast.Attribute, ast.Name)):
                            nm = s.func.attr if isinstance(s.func, ast.Attribute) else s.func.id
                            if nm in _DECODE_ATTRS:
                                hit = True
                        if isinstance(s, ast.Name) and s.id in tainted:
                            hit = True
                    if hit:
                        tgts = n.targets if isinstance(n, ast.Assign) else [n.target]
                        for t in tgts:
                            for s in ast.walk(t):
                                if isinstance(s, ast.Name):
                                    tainted.add(s.id)
        return tainted

    # -- node handlers (return True to skip children)
    def n_Import(self, node: ast.Import, parent: Any) -> None:
        for a in node.names:
            self.check_import(node, a.name)

    def n_ImportFrom(self, node: ast.ImportFrom, parent: Any) -> None:
        if node.level:
            self.add("import_relative", node, "relative imports are not allowed")
            return
        if not node.module:
            self.add("import_forbidden", node, "empty import")
            return
        self.check_import(node, node.module)
        allowed_here = MODULE_ATTRS.get(unicodedata.normalize("NFKC", node.module))
        for a in node.names:
            if a.name != "*" and allowed_here is not None and a.name not in allowed_here:
                self.add("module_attribute", node, "`%s.%s` is not on the attribute allowlist" % (node.module, a.name))
            if a.name == "*":
                self.add("import_star", node, "`from %s import *` is not allowed" % node.module)
            elif a.name in FORBIDDEN_ATTRS or a.name in DANGEROUS_ATTR_MODULES or a.name.startswith("_"):
                self.add("forbidden_attribute", node, "importing `%s` is not allowed" % a.name)
            elif a.name in CLOCK_ATTRS or a.name in NONDET_ATTRS:
                self.add("clock_call", node, "importing `%s` is not allowed (use iris.now / iris.random)" % a.name)

    def check_import(self, node: ast.AST, name: str) -> None:
        folded = unicodedata.normalize("NFKC", name)
        root = folded.split(".")[0]
        if root in SELF_GOVERNANCE_MODULES:
            self.add("import_self_governance", node, "`%s` is part of IRIS itself and can never be imported" % name)
            return
        if root not in ALLOWED_IMPORTS or ("." in folded and folded not in ALLOWED_SUBMODULES):
            self.add("import_forbidden", node, "import of `%s` is not on the allowlist" % name)
            return
        if root in NONDETERMINISTIC_IMPORTS:
            self.add("nondeterminism", node, "`%s` makes results non-reproducible (prefer iris.random)" % root, WARNING)

    def n_Name(self, node: ast.Name, parent: Any) -> None:
        n = node.id
        if n.startswith("__") and n.endswith("__") or (n.startswith("__") and isinstance(node.ctx, ast.Store)):
            self.add("forbidden_name", node, "dunder name `%s` is not allowed" % n)
        elif n in FORBIDDEN_BUILTINS:
            self.add("forbidden_builtin", node, "`%s` is forbidden" % n)
        elif n in RESERVED_NAMES and isinstance(node.ctx, (ast.Store, ast.Del)):
            self.add("shadow_reserved", node, "`%s` cannot be rebound" % n)
        elif n in BUILTIN_NAMES and isinstance(node.ctx, ast.Del):
            self.add("del_builtin", node, "deleting builtin `%s`" % n)
        elif n in BUILTIN_NAMES and isinstance(node.ctx, ast.Store) and n in ("type", "object", "id"):
            self.add("shadow_builtin", node, "`%s` cannot be rebound" % n)
        if n == "type" and isinstance(node.ctx, ast.Load):
            ok = (isinstance(parent, ast.Call) and parent.func is node and len(parent.args) == 1
                  and not parent.keywords and not isinstance(parent.args[0], ast.Starred))
            if not ok:
                self.add("type_three_arg", node, "`type` may only be called with exactly one argument")
        if n in self.modules and isinstance(node.ctx, ast.Load):
            if not (isinstance(parent, ast.Attribute) and parent.value is node):
                self.add("module_reference", node, "module `%s` cannot be used as a value" % n)
        if isinstance(node.ctx, ast.Load) and self._is_re_origin(self.aliases.get(n, "")):
            if not (isinstance(parent, ast.Call) and parent.func is node):
                self.add("regex_alias", node, "`%s` (re) may only be called directly with a literal pattern" % n)
        if n == "iris" and isinstance(node.ctx, ast.Load):
            if not (isinstance(parent, ast.Attribute) and parent.value is node and parent.attr in IRIS_API):
                self.add("bridge_escape", node, "`iris` may only be used as iris.call/now/random/log")
        if n in FORBIDDEN_ATTRS and isinstance(node.ctx, ast.Load):
            self.add("forbidden_attribute", node, "`%s` is not allowed" % n)

    def n_arg(self, node: ast.arg, parent: Any) -> None:
        n = node.arg
        if (n.startswith("__") and n.endswith("__")) or n in FORBIDDEN_BUILTINS:
            self.add("shadow_builtin", node, "parameter `%s` shadows a forbidden name" % n)
        elif n == "run" or (n == "iris" and not self.is_run_params(parent)):
            self.add("shadow_reserved", node, "parameter `%s` is reserved" % n)

    def is_run_params(self, args: Any) -> bool:
        return bool(getattr(args, "_is_run", False))

    def n_Attribute(self, node: ast.Attribute, parent: Any) -> None:
        a = node.attr
        if a.startswith("__") or a.endswith("__"):
            self.add("dunder_attribute", node, "attribute `%s` is not allowed" % a)
        elif a in FRAME_ATTRS:
            self.add("frame_attribute", node, "frame/code introspection attribute `%s` is not allowed" % a)
        elif a in DANGEROUS_ATTR_MODULES and self.root_is_module(node):
            self.add("dangerous_attribute", node, "attribute `%s` can reach a forbidden module" % a)
        elif a in FORBIDDEN_ATTRS and a not in ("format",):
            self.add("forbidden_attribute", node, "`%s` is a reflective helper and is not allowed" % a)
        elif a.startswith("_") and self.root_is_module(node):
            self.add("private_module_attr", node, "private module attribute `%s` is not allowed" % a)
        self.check_module_attr(node, parent)
        if a in NONDET_ATTRS:
            self.add("clock_call", node, "`%s` is non-deterministic (use iris.random)" % a)
        if a in CLOCK_ATTRS and not (isinstance(node.value, ast.Name) and node.value.id == "iris"):
            self.add("clock_call", node, "reading the wall clock (`%s`) is not allowed; use iris.now()" % a)
        if a in ("format", "format_map"):
            self.check_format(node)
        if isinstance(node.value, ast.Name) and node.value.id == "iris" and a == "call":
            if not (isinstance(parent, ast.Call) and parent.func is node):
                self.add("bridge_escape", node, "iris.call may only be called directly")

    def check_module_attr(self, node: ast.Attribute, parent: Any) -> None:
        """SA-F1 #2/#3: attribute access on an allowlisted module is checked against ITS attribute allowlist."""
        a = node.attr
        m = self.module_of(node.value)
        if m is None:
            if not isinstance(node.ctx, ast.Load) and self.rooted_in_import(node.value):
                self.add("module_mutation", node, "assigning to / deleting an attribute of an imported object is not allowed")
            return
        if not isinstance(node.ctx, ast.Load):
            self.add("module_mutation", node, "assigning to / deleting an attribute of module `%s` is not allowed" % m)
        if a not in MODULE_ATTRS[m]:
            self.add("module_attribute", node, "`%s.%s` is not on the attribute allowlist" % (m, a))
            return
        if (m + "." + a) in MODULE_ATTRS and not (isinstance(parent, ast.Attribute) and parent.value is node):
            self.add("module_reference", node, "module `%s.%s` cannot be used as a value" % (m, a))
        if m == "re" and a in RE_PATTERN_FUNCS and not (isinstance(parent, ast.Call) and parent.func is node):
            self.add("regex_alias", node, "re.%s may only be called directly with a literal pattern" % a)

    def check_format(self, node: ast.Attribute) -> None:
        recv = node.value
        text: Optional[str] = None
        if isinstance(recv, ast.Constant) and isinstance(recv.value, str):
            text = recv.value
        elif isinstance(recv, ast.Name) and recv.id in self.consts:
            text = self.consts[recv.id]
        if text is None:
            self.add("dynamic_format", node,
                     "str.%s needs a literal template (dynamic templates allow attribute traversal)" % node.attr)
            return
        problem = _fmt_fields(text)
        if problem:
            self.add("format_traversal", node, problem)

    def n_Constant(self, node: ast.Constant, parent: Any) -> None:
        v = node.value
        if isinstance(v, int) and not isinstance(v, bool):
            try:
                if v.bit_length() > MAX_INT_BITS:
                    self.add("huge_int", node, "integer literal larger than %d bits" % MAX_INT_BITS)
            except Exception:
                self.add("huge_int", node, "integer literal too large")
        elif isinstance(v, (str, bytes)) and id(node) not in self.docstrings:
            size = len(v)
            self.literal_bytes += len(v.encode("utf-8", "replace")) if isinstance(v, str) else size
            if size > MAX_STR_LITERAL:
                self.add("literal_too_long", node, "string literal of %d characters exceeds %d" % (size, MAX_STR_LITERAL))
            if isinstance(v, str) and size <= MAX_STR_LITERAL:
                self.check_string_content(node, v)
            if self.literal_bytes > MAX_LITERAL_BYTES and not any(x.code == "literal_budget" for x in self.v):
                self.add("literal_budget", node, "total literal bytes exceed %d" % MAX_LITERAL_BYTES)

    def check_string_content(self, node: ast.AST, s: str) -> None:
        if len(s) < 4:
            return
        f = _fold(s)
        squashed = re.sub(r"[^a-z0-9]", "", f)
        for t in SELF_GOV_TERMS:
            if t in squashed:
                self.add("self_governance_string", node, "literal mentions IRIS internals (%s)" % t, WARNING)
                break
        else:
            if _ENV_RE.search(f):
                self.add("self_governance_string", node, "literal mentions .env", WARNING)
        for m in _URL_RE.finditer(f):
            host = m.group(1)
            if host not in self.hosts:
                self.add("undeclared_host", node, "URL host `%s` is not in the manifest permissions" % host, WARNING)
        if _PATH_RE.match(s):
            p = _norm_path(s)
            if not any(p == r or p.startswith(r + "/") for r in self.paths):
                self.add("undeclared_path", node, "path literal is outside the declared roots", WARNING)

    def n_BinOp(self, node: ast.BinOp, parent: Any) -> None:
        v = _const_int(node)
        if v is not None and abs(v).bit_length() > MAX_INT_BITS:
            self.add("huge_int", node, "constant expression produces an integer over %d bits" % MAX_INT_BITS)
            return
        if isinstance(node.op, ast.Pow):
            # exponent towers like 9**9**9 or 10**(10**10) with any constant base
            e = _const_int(node.right)
            if e is not None and e > 10_000 and isinstance(node.left, (ast.Constant, ast.UnaryOp)):
                b = _const_int(node.left)
                if b is not None and abs(b) > 1:
                    self.add("huge_int", node, "exponent %d is far too large" % e)
        if isinstance(node.op, ast.Mult):
            for seq, cnt in ((node.left, node.right), (node.right, node.left)):
                if self.is_sequence_literal(seq):
                    n = _const_int(cnt)
                    if n is not None and n > MAX_REPEAT_LEN:
                        self.add("huge_repeat", node, "repeating a literal %d times" % n)
        if isinstance(node.op, ast.LShift):
            n = _const_int(node.right)
            if n is not None and n > MAX_INT_BITS:
                self.add("huge_int", node, "shift by %d bits" % n)

    @staticmethod
    def is_sequence_literal(n: ast.AST) -> bool:
        return (isinstance(n, ast.Constant) and isinstance(n.value, (str, bytes))) or isinstance(
            n, (ast.List, ast.Tuple, ast.JoinedStr))

    def n_FunctionDef(self, node: ast.FunctionDef, parent: Any) -> None:
        n = node.name
        is_top_run = isinstance(parent, ast.Module) and n == "run"
        if is_top_run:
            setattr(node.args, "_is_run", True)
            self.run_count += 1
        elif n == "run" or n == "iris":
            self.add("shadow_reserved", node, "`%s` cannot be redefined" % n)
        if n.startswith("__") and n.endswith("__"):
            if n not in ALLOWED_DUNDER_DEFS:
                self.add("dunder_def", node, "defining `%s` is not allowed (hooks like __getattr__ / __init_subclass__)" % n)
        elif n in FORBIDDEN_BUILTINS or n in BUILTIN_NAMES and n in ("type", "object", "id", "print"):
            self.add("shadow_builtin", node, "function `%s` shadows a builtin" % n)
        for d in node.decorator_list:
            self.check_decorator(d)
        end = getattr(node, "end_lineno", None) or node.lineno
        if end - node.lineno + 1 > MAX_FUNC_LINES:
            self.add("function_too_long", node, "function `%s` is longer than %d lines" % (n, MAX_FUNC_LINES))
        for s in ast.walk(node):
            if (s is not node and isinstance(s, ast.Call) and isinstance(s.func, ast.Name) and s.func.id == n):
                self.add("recursion", node, "`%s` calls itself; make sure it has a depth guard" % n, WARNING)
                break

    def check_decorator(self, d: ast.AST) -> None:
        target = d.func if isinstance(d, ast.Call) else d
        q = self.qual(target)
        if q != "dataclasses.dataclass":
            self.add("decorator", d, "only @dataclass is allowed as a decorator")
            return
        if isinstance(d, ast.Call) and (d.args or any(k.arg is None or not isinstance(k.value, ast.Constant)
                                                      for k in d.keywords)):
            self.add("decorator", d, "@dataclass options must be literal keywords")

    def n_ClassDef(self, node: ast.ClassDef, parent: Any) -> None:
        if node.keywords:
            self.add("metaclass", node, "class keywords / metaclasses are not allowed")
        for b in node.bases:
            q = self.qual(b)
            tail = (q or "").split(".")[-1]
            if isinstance(b, ast.Subscript):
                q = self.qual(b.value)
                tail = (q or "").split(".")[-1]
            if q is None or tail not in ALLOWED_CLASS_BASES or tail in ("type",):
                self.add("class_base", node, "base class is not on the allowlist")
        for d in node.decorator_list:
            self.check_decorator(d)
        if node.name in FORBIDDEN_BUILTINS or node.name in RESERVED_NAMES or (
                node.name.startswith("__") and node.name.endswith("__")):
            self.add("shadow_builtin", node, "class name `%s` is not allowed" % node.name)
        for st in node.body:
            if isinstance(st, (ast.Assign, ast.AnnAssign)):
                for t in (st.targets if isinstance(st, ast.Assign) else [st.target]):
                    if isinstance(t, ast.Name) and t.id.startswith("__"):
                        self.add("forbidden_name", st, "class attribute `%s` is not allowed" % t.id)

    def bind(self, node: ast.AST, name: Optional[str]) -> None:
        """Names bound by statements that are not ast.Name nodes (except-as, match captures, import-as)."""
        if not name:
            return
        if name.startswith("__") or name in FORBIDDEN_BUILTINS or name in RESERVED_NAMES:
            self.add("shadow_reserved" if name in RESERVED_NAMES else "forbidden_name", node,
                     "binding the name `%s` is not allowed" % name)

    def n_MatchAs(self, node: ast.MatchAs, parent: Any) -> None:
        self.bind(node, node.name)

    def n_MatchStar(self, node: ast.MatchStar, parent: Any) -> None:
        self.bind(node, node.name)

    def n_MatchClass(self, node: ast.MatchClass, parent: Any) -> None:
        """SA-F1 #1: ``case C(attr=p)`` is ``getattr(x, "attr")``; keyword names are plain strings, not ast.Attribute.
        Only plain builtin value types may head a class pattern, and no keyword pattern is allowed (``case object(
        __class__=c)`` is the subclass walk)."""
        cls = node.cls
        head = cls.id if isinstance(cls, ast.Name) else ""
        if not (head in SAFE_MATCH_CLASSES and head not in self.bound_names and head not in self.aliases):
            self.add("match_class", node, "a class pattern may only name int/str/float/bool/list/tuple/dict/set/bytes")
        for kw in node.kwd_attrs:
            for code, msg in self.attr_name_problems(kw):
                self.add(code, node, msg)
            if kw not in SAFE_MATCH_KEYWORDS.get(head, frozenset()):
                self.add("match_class_keyword", node, "keyword pattern `%s=` reads an attribute and is not allowed" % kw)

    @staticmethod
    def attr_name_problems(a: str) -> list:
        out = []
        if a.startswith("__") or a.endswith("__"):
            out.append(("dunder_attribute", "attribute `%s` is not allowed" % a))
        if a in FRAME_ATTRS:
            out.append(("frame_attribute", "frame/code introspection attribute `%s` is not allowed" % a))
        if a in FORBIDDEN_ATTRS and a not in ("format",):
            out.append(("forbidden_attribute", "`%s` is a reflective helper and is not allowed" % a))
        return out

    def n_MatchMapping(self, node: ast.MatchMapping, parent: Any) -> None:
        self.bind(node, node.rest)

    def n_ExceptHandler(self, node: ast.ExceptHandler, parent: Any) -> None:
        self.bind(node, node.name)

    def n_alias(self, node: ast.alias, parent: Any) -> None:
        if node.asname:
            self.bind(node, node.asname)

    def n_Try(self, node: ast.Try, parent: Any) -> None:
        for h in node.handlers:
            t = h.type
            if t is None:
                self.add("bare_except", h, "bare `except:` would swallow SystemExit/KeyboardInterrupt")
                continue
            elts = t.elts if isinstance(t, ast.Tuple) else [t]
            for e in elts:
                if isinstance(e, ast.Name) and e.id == "BaseException":
                    self.add("bare_except", h, "`except BaseException` is not allowed")

    def n_While(self, node: ast.While, parent: Any) -> None:
        t = node.test
        if isinstance(t, ast.Constant) and t.value:
            for s in self.body_walk(node.body):
                if isinstance(s, (ast.Break, ast.Return, ast.Raise)):
                    return
            self.add("unbounded_loop", node, "`while True` without break/return/raise; the sandbox must bound it", WARNING)

    @staticmethod
    def body_walk(body: Iterable[ast.stmt]) -> Iterable[ast.AST]:
        stack: list[ast.AST] = list(body)
        while stack:
            n = stack.pop()
            yield n
            if isinstance(n, (ast.FunctionDef, ast.ClassDef, ast.Lambda)):
                continue
            stack.extend(ast.iter_child_nodes(n))

    def n_Call(self, node: ast.Call, parent: Any) -> None:
        f = node.func
        q = self.qual(f)
        if isinstance(f, ast.Name) and f.id == "type" and not isinstance(parent, ast.Compare):
            self.add("type_three_arg", node, "`type(x)` may only be used inside a comparison")
        if isinstance(f, ast.Call) and isinstance(f.func, ast.Name) and f.func.id == "type":
            self.add("type_three_arg", node, "calling the result of type(...) can build classes")
        if isinstance(f, ast.Name) and f.id == "print":
            self.add("print_call", node, "print output is discarded or capped by the sandbox", WARNING)
        # iris bridge
        if isinstance(f, ast.Attribute) and isinstance(f.value, ast.Name) and f.value.id == "iris" and f.attr == "call":
            self.check_bridge_call(node)
        # regex rules
        if q is not None and q.startswith("re.") and q.split(".", 1)[1] in _RE_FUNCS:
            self.check_regex_call(node)
        if q is not None and q.startswith("re.") and q.split(".", 1)[1] in ("Scanner", "template", "_compile"):
            self.add("forbidden_attribute", node, "re.%s is not allowed" % q.split(".", 1)[1])
        # allocation shapes
        name = f.id if isinstance(f, ast.Name) else (f.attr if isinstance(f, ast.Attribute) else "")
        if name in ("bytes", "bytearray", "ljust", "rjust", "center", "zfill", "expandtabs") and node.args:
            n = _const_int(node.args[0])
            if n is not None and n > MAX_REPEAT_LEN * 100:
                self.add("huge_alloc", node, "%s(%d) allocates far too much" % (name, n))
        if name == "range" and node.args:
            n = _const_int(node.args[-1] if len(node.args) < 3 else node.args[1])
            if n is not None and n > 100_000_000:
                self.add("large_range", node, "range over %d items" % n, WARNING)
        if name in ("list", "tuple", "set", "sorted", "sum") and node.args and isinstance(node.args[0], ast.Call):
            inner = node.args[0]
            if isinstance(inner.func, ast.Name) and inner.func.id == "range" and inner.args:
                n = _const_int(inner.args[-1] if len(inner.args) < 3 else inner.args[1])
                if n is not None and n > 10_000_000:
                    self.add("huge_alloc", node, "materialising a range of %d items" % n)

    def check_bridge_call(self, node: ast.Call) -> None:
        if not node.args and not any(k.arg == "tool" for k in node.keywords):
            self.add("bridge_dynamic_tool", node, "iris.call needs a literal tool name")
            return
        first = node.args[0] if node.args else [k.value for k in node.keywords if k.arg == "tool"][0]
        if not (isinstance(first, ast.Constant) and isinstance(first.value, str)):
            self.add("bridge_dynamic_tool", node, "iris.call tool name must be a string literal")
            return
        tool = first.value
        folded = _fold(tool)
        if tool != tool.strip() or folded != tool.lower() or not re.fullmatch(r"[a-z][a-z0-9_]*", tool):
            self.add("bridge_denied_tool", node, "tool name %r is malformed" % tool)
            return
        if tool in DENIED_TOOL_NAMES or tool.startswith(DENIED_TOOL_PREFIXES):
            self.add("bridge_denied_tool", node, "tool `%s` is on the broker deny list" % tool)
            return
        if tool not in self.tools_raw:
            self.add("bridge_undeclared_tool", node, "tool `%s` is not declared in the manifest permissions" % tool)
            return
        self.hops.append(tool)
        tainted = self.func_taint[-1]
        for arg in list(node.args[1:]) + [k.value for k in node.keywords]:
            for s in ast.walk(arg):
                if isinstance(s, ast.Name) and s.id in tainted:
                    self.add("decoded_into_call", node, "decoded data (base64/hex) flows into an iris.call argument")
                    return
                if isinstance(s, ast.Call):
                    nm = s.func.attr if isinstance(s.func, ast.Attribute) else (s.func.id if isinstance(s.func, ast.Name) else "")
                    if nm in _DECODE_ATTRS:
                        self.add("decoded_into_call", node, "decoded data (base64/hex) flows into an iris.call argument")
                        return

    def check_regex_call(self, node: ast.Call) -> None:
        fn = self.qual(node.func) or ""
        if not node.args:
            pat_node = next((k.value for k in node.keywords if k.arg == "pattern"), None)
        else:
            pat_node = node.args[0]
        if pat_node is None:
            return
        pat = self.static_pattern(pat_node)
        if pat is None:
            self.add("dynamic_regex", node, "%s needs a literal pattern (dynamic patterns allow ReDoS)" % fn)
            return
        issue = _regex_issue(pat)
        if issue:
            self.add("regex_unsafe", node, "unsafe regex: %s" % issue)

    def static_pattern(self, n: ast.AST, depth: int = 0) -> Optional[str]:
        if depth > 8:
            return None
        if isinstance(n, ast.Constant) and isinstance(n.value, str):
            return n.value
        if isinstance(n, ast.Name) and n.id in self.consts:
            return self.consts[n.id]
        if isinstance(n, ast.BinOp) and isinstance(n.op, ast.Add):
            a, b = self.static_pattern(n.left, depth + 1), self.static_pattern(n.right, depth + 1)
            return None if a is None or b is None else a + b
        if isinstance(n, ast.Call) and self.qual(n.func) == "re.escape":
            return "x"
        if isinstance(n, ast.JoinedStr):
            out = []
            for p in n.values:
                if isinstance(p, ast.Constant):
                    out.append(str(p.value))
                elif isinstance(p, ast.FormattedValue) and isinstance(p.value, ast.Call) and self.qual(p.value.func) == "re.escape":
                    out.append("x")
                else:
                    return None
            return "".join(out)
        return None


# ------------------------------------------------------------------------------------------------------- source level checks
def _scan_source(source: str, out: list[Violation]) -> None:
    for i, ln in enumerate(source.splitlines()[:MAX_LINES + 1], 1):
        if len(ln) > MAX_LINE_LEN:
            out.append(Violation("line_too_long", i, 0, "line longer than %d characters" % MAX_LINE_LEN))
    for i, ln in enumerate(source.split("\n")[:MAX_LINES + 1], 1):
        if i <= 2 and _CODING_RE.match(ln):
            out.append(Violation("encoding_cookie", i, 0, "encoding declarations are not allowed"))
        for j, ch in enumerate(ln):
            if ch in ("\t", "\r", "\f"):
                continue
            cat = unicodedata.category(ch)
            if cat in ("Cf", "Cc", "Cs", "Co", "Zl", "Zp") or ch == " ":
                out.append(Violation("invisible_char", i, j, "invisible / control / bidi character U+%04X" % ord(ch)))
                break


def _scan_identifiers(source: str, out: list[Violation]) -> None:
    if source.isascii():
        return
    try:
        for tok in tokenize.generate_tokens(io.StringIO(source).readline):
            if tok.type == tokenize.NAME and not tok.string.isascii():
                out.append(Violation("non_ascii_identifier", tok.start[0], tok.start[1],
                                     "non-ASCII identifier %r (confusables and NFKC tricks)" % tok.string))
                if len(out) > 20:
                    return
    except (tokenize.TokenError, SyntaxError, IndentationError, ValueError, RecursionError):
        return


def _reject(code: str, msg: str, line: int = 0, col: int = 0) -> Verdict:
    return Verdict(False, (Violation(code, line, col, msg),))


def check(source: str, manifest_permissions: Any = None) -> Verdict:
    """Statically check forged tool source. Never raises, never executes ``source``.

    ``manifest_permissions`` may be None, a dict, or any object with ``tools`` / ``paths_read`` / ``paths_write`` /
    ``hosts`` attributes (``tools_called`` and ``paths`` are accepted aliases).
    """
    try:
        return _check(source, manifest_permissions)
    except RecursionError:
        return _reject("parse_limit", "source nests too deeply to analyse")
    except MemoryError:
        return _reject("parse_limit", "source is too large to analyse")
    except Exception as exc:  # fail closed: an internal error is a rejection, never an accept
        return _reject("checker_error", "internal checker error (%s)" % type(exc).__name__)


def _check(source: Any, perms: Any) -> Verdict:
    if not isinstance(source, str):
        return _reject("invalid_input", "source must be text")
    if len(source) > MAX_SOURCE_BYTES:                 # cheap bound BEFORE encode / parse
        return _reject("too_large", "source is larger than %d bytes" % MAX_SOURCE_BYTES)
    try:
        raw = source.encode("utf-8")
    except UnicodeEncodeError:
        return _reject("invisible_char", "source contains lone surrogates")
    if len(raw) > MAX_SOURCE_BYTES:
        return _reject("too_large", "source is larger than %d bytes" % MAX_SOURCE_BYTES)
    if "\x00" in source:
        return _reject("null_byte", "NUL byte in source", source.count("\n", 0, source.index("\x00")) + 1)
    # every Python line terminator counts (\r, \r\n, \x0b, \x0c, \x1c-\x1e, \x85, \u2028, \u2029), not just \n
    if max(source.count("\n") + 1, len(source.splitlines())) > MAX_LINES:
        return _reject("too_many_lines", "more than %d lines" % MAX_LINES)
    pre: list[Violation] = []
    _scan_source(source, pre)
    if pre:
        return Verdict(False, tuple(pre[:MAX_VIOLATIONS]))
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            tree = ast.parse(source, filename="<forge>", mode="exec")
    except SyntaxError as exc:
        msg = str(exc.msg) if getattr(exc, "msg", None) else "syntax error"
        code = "huge_int" if "digits" in msg else "syntax_error"
        return _reject(code, msg, exc.lineno or 0, exc.offset or 0)
    except (RecursionError, MemoryError, OverflowError, SystemError):
        return _reject("parse_limit", "source nests too deeply or is too complex to parse")
    except ValueError as exc:
        return _reject("syntax_error", "source cannot be parsed (%s)" % type(exc).__name__)

    ck = _Checker(perms)
    if _perm_list(perms, "commands"):
        ck.v.append(Violation("commands_declared", 0, 0, "manifest permissions.commands must be empty in v1 (UD-F3)"))
    _scan_identifiers(source, ck.v)
    ck.prepass(tree)
    ck.check_module(tree)
    ck.walk(tree, None, 0, 0)
    ck.v.sort(key=lambda x: (x.line, x.col, x.code))
    seen: set = set()
    uniq: list[Violation] = []
    for x in ck.v:
        k = (x.code, x.line, x.col)
        if k not in seen:
            seen.add(k)
            uniq.append(x)
    accepted = not any(x.severity == ERROR for x in uniq)
    return Verdict(accepted, tuple(uniq), tuple(ck.hops), ck.literal_bytes)


__all__ = ["check", "Verdict", "Violation", "ALLOWED_IMPORTS", "ALLOWED_NODES", "FORBIDDEN_BUILTINS",
           "MAX_SOURCE_BYTES", "ERROR", "WARNING", "MODULE_ATTRS", "CHECKER_VERSION", "RULES_DIGEST", "checker_id"]
