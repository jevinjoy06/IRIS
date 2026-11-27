"""Hub-side judgement of forged-tool test QUALITY (design 6.12, chunk F2-b).

IRIS writes both a tool and its tests, so a lazy model or an injected prompt can write tests that always pass. The hub
therefore never trusts "the tests pass": it judges the tests itself, deterministically, before a tool may leave draft.

* Tests are DATA, not code: a JSON document of cases ``{name, args, expect}`` (no executable test code, so no
  trojaned-test surface). ``parse_tests`` validates it strictly.
* Cases run through the sandbox PROTOCOL (``SandboxLike``): this module imports no sandbox and starts no process. The
  wiring chunk adapts the real ``hub.forge.sandbox_runner`` to ``SandboxLike``.
* Gates (all computed here): case count, schema coverage with varied/edge values, one failing-input case per declared
  validation rule, a MUTATION check (the hub mutates the tool's source TEXT with ``ast.parse``/``ast.unparse`` only,
  never compiles or executes it; mutants run through the runner and the tests must kill enough of them and must kill
  every obviously broken mutant), and determinism (the suite runs twice with the same injected seed and clock).
* Evidence: ``evidence_digest(report, bundle_hash)`` binds the verdict to the exact manifest+code+tests hash, and is an
  HMAC when the hub supplies a key.

Nothing here has import-time I/O. This module must never call compile/exec/eval (a test asserts it).
"""
from __future__ import annotations

import ast
import hashlib
import hmac
import json
import re
import time
from dataclasses import asdict, dataclass, field
from typing import Any, Callable, Protocol

from hub.forge import manifest as mf

# ------------------------------------------------------------------ thresholds (see report in the chunk summary)
MIN_CASES = 5            # fewer cases cannot cover happy path + edges + failures
MAX_CASES = 40           # resource limit: cases * (2 + mutants) runs must stay bounded
MAX_ARGS_BYTES = 8_192   # per case (JSON); schema strings are <= 2000 chars each
MAX_TOTAL_ARGS_BYTES = 65_536
MIN_STRONG_CASES = 3     # cases with a real assertion on the output (not just "ok")
MIN_KILL_RATIO = 0.60    # share of sampled natural mutants the tests must kill (design 6.12)
MAX_MUTANTS = 30         # natural mutants run (evenly spaced sample of the deterministic enumeration)
WALL_BUDGET_S = 120.0    # whole-evaluation wall budget (injectable clock)
DEFAULT_SEED = 1
FIXED_NOW = "2026-01-01T00:00:00+00:00"   # the injected ``iris.now`` for every run
MAX_REGEX_LEN = 80
MAX_MATCH_TEXT = 4_096
SCHEMA = 1

_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 _.\-]{0,63}$")
_SUCCESS_KEYS = ("equals", "contains", "matches", "keys", "ok")
_ERROR_KEYS = ("error", "error_contains")
_STRONG_KEYS = ("equals", "contains", "matches", "keys", "error", "error_contains")
_EXPECT_KEYS = frozenset(_SUCCESS_KEYS + _ERROR_KEYS)

BROKEN_MUTANTS: tuple[tuple[str, str], ...] = (
    ("always returns {}", "return {}"),
    ("always reports failure", 'return {"ok": False, "error": "mutant"}'),
    ("always raises", 'raise RuntimeError("mutant")'),
)


# ------------------------------------------------------------------ sandbox protocol (duck types)
@dataclass(frozen=True)
class SandboxOutcome:
    """What one run of forged code produced. ``value`` is the JSON the tool returned (when ``ok``)."""
    ok: bool
    value: Any = None
    error: str = ""
    exit_reason: str = "ok"
    calls_made: int = 0
    wall_ms: float = 0.0


class SandboxLike(Protocol):
    """The runner seam. The real sandbox (hub/forge/sandbox_runner.py) is adapted to this by the wiring chunk.

    ``entry_args`` is ``{"args": {...}, "seed": int, "now": str}``: time and randomness are injected, never ambient.
    ``limits`` carries wall_s/cpu_s/memory_mb/output_kb/broker_calls. ``bridge`` answers broker hops from canned data.
    """

    def run_forged(self, code: str, entry_args: dict, *, limits: dict, bridge: Any) -> SandboxOutcome: ...


class CannedBridge:
    """Hop bridge for tests: answers only from the case's canned responses; records every hop."""

    def __init__(self, fake: list[dict], declared: frozenset[str]) -> None:
        self._fake = fake
        self._declared = declared
        self.calls: list[tuple[str, dict]] = []
        self.undeclared: list[str] = []

    def call(self, tool: str, args: dict | None = None) -> dict:
        args = args or {}
        self.calls.append((tool, args))
        if tool not in self._declared:
            self.undeclared.append(tool)
            return {"ok": False, "error": "hop not declared in the manifest"}
        for f in self._fake:
            if f["tool"] == tool and (f.get("args") is None or _canon(f["args"]) == _canon(args)):
                return f["returns"]
        return {"ok": False, "error": "no canned response"}


# ------------------------------------------------------------------ test document
class TestsError(ValueError):
    """The tests document is malformed (plain-language message)."""
    __test__ = False


@dataclass(frozen=True)
class Case:
    name: str
    args: dict
    expect: dict
    fake: tuple = ()


@dataclass(frozen=True)
class TestSuite:
    __test__ = False
    seed: int
    cases: tuple[Case, ...]


def _canon(v: Any) -> str:
    return json.dumps(v, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)


def _no_dups(pairs: list) -> dict:
    d: dict = {}
    for k, v in pairs:
        if k in d:
            raise TestsError(f"duplicate key '{k}' in tests")
        d[k] = v
    return d


def _bad_const(name: str):
    raise TestsError(f"{name} is not allowed in tests")


def _safe_regex(p: Any, what: str) -> str:
    if not isinstance(p, str) or not 1 <= len(p) <= MAX_REGEX_LEN:
        raise TestsError(f"{what}: pattern must be 1..{MAX_REGEX_LEN} characters")
    if re.search(r"\\[1-9]|\(\?[=!<P]|\)[*+{?]|\(\?[a-zA-Z]*\)", p):
        raise TestsError(f"{what}: backreferences, lookarounds and repeated groups are not allowed")
    if len(re.findall(r"(?<!\\)(?:[*+]|\{\d+,\d*\})", p)) > 2:
        raise TestsError(f"{what}: at most two open-ended repeats")
    try:
        rx = re.compile(p)
    except re.error as e:
        raise TestsError(f"{what}: bad pattern ({e})") from e
    if rx.search(""):
        raise TestsError(f"{what}: pattern matches empty text, so it asserts nothing")
    return p


def _strict_keys(d: Any, allowed: frozenset | set, what: str) -> dict:
    if not isinstance(d, dict):
        raise TestsError(f"{what} must be an object")
    extra = set(d) - set(allowed)
    if extra:
        raise TestsError(f"{what}: unknown field(s) {sorted(map(str, extra))}")
    return d


def _check_expect(e: Any, what: str) -> dict:
    _strict_keys(e, _EXPECT_KEYS, what)
    if not e:
        raise TestsError(f"{what}: expect is empty, so it asserts nothing")
    if any(k in e for k in _ERROR_KEYS) and any(k in e for k in _SUCCESS_KEYS):
        raise TestsError(f"{what}: cannot expect both success and an error")
    if "error" in e and e["error"] is not True:
        raise TestsError(f"{what}: 'error' must be true")
    if "ok" in e and e["ok"] is not True:
        raise TestsError(f"{what}: 'ok' must be true")
    if "error_contains" in e and (not isinstance(e["error_contains"], str) or not e["error_contains"].strip()):
        raise TestsError(f"{what}: error_contains must be non-empty text")
    if "equals" in e:
        try:
            _canon(e["equals"])
        except (TypeError, ValueError) as ex:
            raise TestsError(f"{what}: equals must be plain JSON") from ex
    if "contains" in e:
        c = e["contains"]
        if not isinstance(c, dict) or not c:
            raise TestsError(f"{what}: contains must be a non-empty object of key -> needle")
        for k, v in c.items():
            if isinstance(v, str) and not v:
                raise TestsError(f"{what}: contains needle for '{k}' is empty")
    if "matches" in e:
        m = e["matches"]
        if not isinstance(m, dict) or not m:
            raise TestsError(f"{what}: matches must be a non-empty object of key -> pattern")
        for k, p in m.items():
            _safe_regex(p, f"{what}.matches.{k}")
    if "keys" in e:
        ks = e["keys"]
        if not isinstance(ks, list) or not ks or not all(isinstance(k, str) and k for k in ks):
            raise TestsError(f"{what}: keys must be a non-empty list of names")
    return e


def parse_tests(tests: bytes | str) -> TestSuite:
    """Strict parse of the data-driven tests document. Raises TestsError. Never executes anything."""
    raw = tests.decode("utf-8") if isinstance(tests, (bytes, bytearray)) else tests
    if not isinstance(raw, str):
        raise TestsError("tests must be text")
    if len(raw.encode("utf-8")) > mf.MAX_TEST_BYTES:
        raise TestsError("tests too large")
    try:
        doc = json.loads(raw, object_pairs_hook=_no_dups, parse_constant=_bad_const)
    except (ValueError, RecursionError) as e:
        if isinstance(e, TestsError):
            raise
        raise TestsError(f"tests are not valid JSON: {e}") from e
    _strict_keys(doc, {"schema", "seed", "cases"}, "tests")
    if doc.get("schema") != SCHEMA:
        raise TestsError(f"tests schema must be {SCHEMA}")
    seed = doc.get("seed", DEFAULT_SEED)
    if isinstance(seed, bool) or not isinstance(seed, int) or not 0 <= seed < 2**31:
        raise TestsError("seed must be an integer 0..2^31")
    cases_raw = doc.get("cases")
    if not isinstance(cases_raw, list):
        raise TestsError("cases must be a list")
    if len(cases_raw) > MAX_CASES:
        raise TestsError(f"at most {MAX_CASES} cases")
    names: set[str] = set()
    cases: list[Case] = []
    total = 0
    for i, c in enumerate(cases_raw):
        what = f"case {i + 1}"
        _strict_keys(c, {"name", "args", "expect", "fake"}, what)
        name = c.get("name")
        if not isinstance(name, str) or not _NAME.match(name):
            raise TestsError(f"{what}: bad name")
        if name in names:
            raise TestsError(f"{what}: duplicate case name '{name}'")
        names.add(name)
        args = c.get("args")
        if not isinstance(args, dict):
            raise TestsError(f"{what}: args must be an object")
        try:
            blob = _canon(args)
        except (TypeError, ValueError) as e:
            raise TestsError(f"{what}: args must be plain JSON") from e
        if len(blob.encode("utf-8")) > MAX_ARGS_BYTES:
            raise TestsError(f"{what}: args larger than {MAX_ARGS_BYTES} bytes")
        total += len(blob)
        expect = _check_expect(c.get("expect"), f"{what} expect")
        fake = c.get("fake", [])
        if not isinstance(fake, list) or len(fake) > 10:
            raise TestsError(f"{what}: fake must be a list of at most 10 canned hop responses")
        for f in fake:
            _strict_keys(f, {"tool", "args", "returns"}, f"{what} fake")
            if not isinstance(f.get("tool"), str) or "returns" not in f:
                raise TestsError(f"{what}: fake needs tool and returns")
            if "args" in f and not isinstance(f["args"], dict):
                raise TestsError(f"{what}: fake args must be an object")
            try:
                _canon(f["returns"])
            except (TypeError, ValueError) as e:
                raise TestsError(f"{what}: fake returns must be plain JSON") from e
        cases.append(Case(name, args, expect, tuple(fake)))
    if total > MAX_TOTAL_ARGS_BYTES:
        raise TestsError("tests args too large in total")
    return TestSuite(seed, tuple(cases))


# ------------------------------------------------------------------ schema rules / coverage
def _declared_rules(schema: dict) -> set[str]:
    rules: set[str] = set()
    props = schema.get("properties", {})
    for r in schema.get("required", []):
        rules.add(f"required:{r}")
    for p, s in props.items():
        if s.get("type") == "string":
            rules.add(f"maxLength:{p}")
            if "enum" in s:
                rules.add(f"enum:{p}")
        if s.get("type") in ("integer", "number"):
            for k in ("minimum", "maximum"):
                if k in s:
                    rules.add(f"{k}:{p}")
        if s.get("type") == "array":
            rules.add(f"maxItems:{p}")
    return rules


def _type_ok(spec: dict, v: Any) -> bool:
    t = spec.get("type")
    if t == "string":
        return isinstance(v, str)
    if t == "boolean":
        return isinstance(v, bool)
    if t == "integer":
        return isinstance(v, int) and not isinstance(v, bool)
    if t == "number":
        return isinstance(v, (int, float)) and not isinstance(v, bool)
    if t == "array":
        return isinstance(v, list)
    return False


def _violations(schema: dict, args: dict) -> set[str]:
    out: set[str] = set()
    props = schema.get("properties", {})
    for r in schema.get("required", []):
        if r not in args:
            out.add(f"required:{r}")
    for k, v in args.items():
        spec = props.get(k)
        if spec is None:
            out.add(f"unknown:{k}")
            continue
        if not _type_ok(spec, v):
            out.add(f"type:{k}")
            continue
        t = spec["type"]
        if t == "string":
            if len(v) > spec.get("maxLength", mf.MAX_STR):
                out.add(f"maxLength:{k}")
            if "enum" in spec and v not in spec["enum"]:
                out.add(f"enum:{k}")
        elif t in ("integer", "number"):
            if "minimum" in spec and v < spec["minimum"]:
                out.add(f"minimum:{k}")
            if "maximum" in spec and v > spec["maximum"]:
                out.add(f"maximum:{k}")
        elif t == "array":
            if len(v) > spec.get("maxItems", mf.MAX_ITEMS):
                out.add(f"maxItems:{k}")
            item = spec.get("items", {})
            if any(not _type_ok(item, x) for x in v):
                out.add(f"type:{k}")
    return out


def _is_edge(spec: dict, v: Any) -> bool:
    t = spec.get("type")
    if t == "string" and isinstance(v, str):
        return (v == "" or not v.strip() or len(v) >= spec.get("maxLength", mf.MAX_STR)
                or any(ord(ch) > 127 for ch in v))
    if t in ("integer", "number") and isinstance(v, (int, float)) and not isinstance(v, bool):
        return (v == 0 or v < 0 or v == spec.get("minimum") or v == spec.get("maximum")
                or ("minimum" in spec and v < spec["minimum"]) or ("maximum" in spec and v > spec["maximum"]))
    if t == "array" and isinstance(v, list):
        return len(v) == 0 or len(v) >= spec.get("maxItems", mf.MAX_ITEMS)
    return t == "boolean"      # booleans: variety (both values) is the edge


def _quality_static(manifest: mf.ToolManifest, suite: TestSuite) -> tuple[list[str], dict]:
    reasons: list[str] = []
    schema = manifest.args_schema
    cases = suite.cases
    n = len(cases)
    if n < MIN_CASES:
        reasons.append(f"Too few checks: {n} written, at least {MIN_CASES} are needed.")
    strong = [c for c in cases if any(k in c.expect for k in _STRONG_KEYS)]
    if len(strong) < MIN_STRONG_CASES:
        reasons.append(f"Only {len(strong)} checks actually look at the result; at least {MIN_STRONG_CASES} must.")
    happy = [c for c in cases if not _violations(schema, c.args) and any(k in c.expect for k in _SUCCESS_KEYS[:4])]
    if not happy:
        reasons.append("No check expects a successful, specific result.")
    elif len(happy) >= 2 and len({_canon(c.expect) for c in happy}) < 2:
        reasons.append("Every success check expects the same thing, so a constant tool would pass.")
    # schema-invalid args must expect an error (the tool must refuse them); valid args may not be refused by schema
    covered_rules: set[str] = set()
    for c in cases:
        v = _violations(schema, c.args)
        if v:
            if not any(k in c.expect for k in _ERROR_KEYS):
                reasons.append(f"Check '{c.name}' passes inputs the schema forbids ({sorted(v)[0]}) "
                               "but does not expect an error.")
            else:
                covered_rules |= v
    for rule in sorted(_declared_rules(schema) - covered_rules):
        reasons.append(f"No failing-input check for the rule '{rule}'.")
    for p, spec in sorted(schema.get("properties", {}).items()):
        vals = [c.args[p] for c in cases if p in c.args]
        if not vals:
            reasons.append(f"Argument '{p}' never appears in any check.")
            continue
        if len({_canon(v) for v in vals}) < 2:
            reasons.append(f"Argument '{p}' is never tried with different values.")
        if not any(_is_edge(spec, v) for v in vals) and not (
                "enum" in spec and len({_canon(v) for v in vals if v in spec["enum"]}) >= 2):
            reasons.append(f"Argument '{p}' is never tried with an edge value (empty, boundary, unusual).")
    return reasons, {"strong_cases": len(strong), "rules_declared": len(_declared_rules(schema)),
                     "rules_covered": len(_declared_rules(schema) & covered_rules)}


# ------------------------------------------------------------------ judging one outcome
def _is_failure_value(v: Any) -> bool:
    return isinstance(v, dict) and v.get("ok") is False


def _judge(case: Case, o: SandboxOutcome) -> str | None:
    """None when the outcome satisfies the case, else a short reason."""
    if not isinstance(o, SandboxOutcome) and not hasattr(o, "ok"):
        return "runner returned a non-outcome"
    if not o.ok or o.exit_reason not in ("ok", ""):
        return f"tool did not complete ({o.exit_reason or 'error'})"
    try:
        _canon(o.value)
    except (TypeError, ValueError):
        return "tool result is not plain JSON"
    v, e = o.value, case.expect
    if any(k in e for k in _ERROR_KEYS):
        if not (_is_failure_value(v) and isinstance(v.get("error"), str) and v["error"].strip()):
            return "expected the tool to refuse with an error, it did not"
        if "error_contains" in e and e["error_contains"].lower() not in v["error"].lower():
            return "error text did not contain the expected words"
        return None
    if _is_failure_value(v):
        return "tool reported failure"
    if not isinstance(v, dict):
        return "tool result is not an object"
    if "equals" in e and _canon(v) != _canon(e["equals"]):
        return "result differs from the expected value"
    if "keys" in e and any(k not in v for k in e["keys"]):
        return "result is missing expected keys"
    for k, needle in (e.get("contains") or {}).items():
        if k not in v:
            return f"result has no '{k}'"
        have = v[k]
        if isinstance(needle, str) and isinstance(have, str):
            ok = needle in have
        elif isinstance(have, list):
            ok = any(_canon(x) == _canon(needle) for x in have)
        else:
            ok = _canon(have) == _canon(needle)
        if not ok:
            return f"'{k}' does not contain the expected value"
    for k, pat in (e.get("matches") or {}).items():
        if k not in v or not re.search(pat, str(v[k])[:MAX_MATCH_TEXT]):
            return f"'{k}' does not match the expected pattern"
    return None


# ------------------------------------------------------------------ mutation (text -> text, never executed)
@dataclass(frozen=True)
class Mutant:
    kind: str
    line: int
    description: str
    source: str


_CMP = {ast.Eq: ast.NotEq, ast.NotEq: ast.Eq, ast.Lt: ast.GtE, ast.LtE: ast.Gt, ast.Gt: ast.LtE, ast.GtE: ast.Lt,
        ast.Is: ast.IsNot, ast.IsNot: ast.Is, ast.In: ast.NotIn, ast.NotIn: ast.In}
_ARITH = {ast.Add: ast.Sub, ast.Sub: ast.Add, ast.Mult: ast.Add, ast.Div: ast.Mult, ast.FloorDiv: ast.Mult,
          ast.Mod: ast.Mult}


class _Mutator(ast.NodeTransformer):
    """Counts mutation sites per kind; rewrites exactly the one site named by ``target = (kind, index)``."""

    def __init__(self, target: tuple[str, int] | None) -> None:
        self.target = target
        self.counts: dict[str, int] = {}
        self.sites: list[tuple[str, int, int]] = []     # (kind, index, line)
        self.applied_line = 0
        self._skip: set[int] = set()

    def _hit(self, kind: str, node: ast.AST) -> bool:
        i = self.counts.get(kind, 0)
        self.counts[kind] = i + 1
        self.sites.append((kind, i, getattr(node, "lineno", 0)))
        if self.target == (kind, i):
            self.applied_line = getattr(node, "lineno", 0)
            return True
        return False

    def visit_Compare(self, node: ast.Compare):
        self.generic_visit(node)
        for idx, op in enumerate(node.ops):
            new = _CMP.get(type(op))
            if new and self._hit("cmp", node):
                node.ops[idx] = new()
        return node

    def visit_BoolOp(self, node: ast.BoolOp):
        self.generic_visit(node)
        if self._hit("bool", node):
            node.op = ast.Or() if isinstance(node.op, ast.And) else ast.And()
        return node

    def visit_BinOp(self, node: ast.BinOp):
        self.generic_visit(node)
        new = _ARITH.get(type(node.op))
        if new and self._hit("arith", node):
            node.op = new()
        return node

    def visit_UnaryOp(self, node: ast.UnaryOp):
        self.generic_visit(node)
        if isinstance(node.op, ast.Not) and self._hit("not", node):
            return node.operand
        return node

    def visit_If(self, node: ast.If):
        self.generic_visit(node)
        if self._hit("ifneg", node):
            node.test = ast.UnaryOp(op=ast.Not(), operand=node.test)
        return node

    def visit_JoinedStr(self, node: ast.JoinedStr):
        return node            # no mutation inside f-strings

    def visit_Dict(self, node: ast.Dict):
        for i, k in enumerate(node.keys):
            if isinstance(k, ast.Constant):
                self._skip.add(id(k))          # keys are structure, mutating them is a trivial kill
        self.generic_visit(node)
        return node

    def visit_Subscript(self, node: ast.Subscript):
        if isinstance(node.slice, ast.Constant):
            self._skip.add(id(node.slice))
        self.generic_visit(node)
        return node

    def visit_Constant(self, node: ast.Constant):
        if id(node) in self._skip or node.value is None or node.value is Ellipsis:
            return node
        v = node.value
        if isinstance(v, bool):
            new: Any = not v
        elif isinstance(v, int):
            new = v + 1
        elif isinstance(v, float):
            new = v + 1.0
        elif isinstance(v, str):
            new = "x" if v == "" else v + "x"
        else:
            return node
        if self._hit("const", node):
            return ast.copy_location(ast.Constant(value=new), node)
        return node

    def visit_Return(self, node: ast.Return):
        self.generic_visit(node)
        if node.value is not None and self._hit("ret", node):
            node.value = ast.Dict(keys=[], values=[])
        return node

    def _stmt(self, node: ast.stmt):
        self.generic_visit(node)
        if self._hit("del", node):
            return ast.copy_location(ast.Pass(), node)
        return node

    visit_Assign = _stmt
    visit_AugAssign = _stmt

    def visit_Expr(self, node: ast.Expr):
        if isinstance(node.value, ast.Constant):
            return node        # docstrings and bare constants
        return self._stmt(node)


def _unparse(tree: ast.AST) -> str:
    return ast.unparse(ast.fix_missing_locations(tree))


def _broken_source(code: str, body_src: str) -> str | None:
    """Replace the body of the top-level ``run`` with ``body_src``. Text-only (ast.parse / ast.unparse)."""
    try:
        tree = ast.parse(code)
        stmt = ast.parse(body_src).body[0]
    except (SyntaxError, ValueError, RecursionError):
        return None
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == "run":
            node.body = [stmt]
            return _unparse(tree)
    return None


def broken_mutants(code: str) -> list[Mutant]:
    out = []
    for desc, body in BROKEN_MUTANTS:
        src = _broken_source(code, body)
        if src is not None:
            out.append(Mutant("broken", 0, desc, src))
    return out


def generate_mutants(code: str, *, limit: int = MAX_MUTANTS) -> list[Mutant]:
    """Deterministic natural mutants of ``code`` (flipped comparisons, changed constants, swapped returns, deleted
    statements, ...). Only ``ast.parse`` and ``ast.unparse`` are used: the code is never compiled or run."""
    try:
        base = _unparse(ast.parse(code))
        counter = _Mutator(None)
        counter.visit(ast.parse(code))
    except (SyntaxError, ValueError, RecursionError):
        return []
    seen = {base}
    found: list[Mutant] = []
    for kind, idx, line in counter.sites:
        try:
            m = _Mutator((kind, idx))
            src = _unparse(m.visit(ast.parse(code)))
            ast.parse(src)                          # a mutant must still be valid text
        except (SyntaxError, ValueError, RecursionError):
            continue
        if src in seen:
            continue
        seen.add(src)
        found.append(Mutant(kind, line, f"{kind} at line {line}", src))
    if len(found) > limit:
        found = [found[(i * len(found)) // limit] for i in range(limit)]
    return found


# ------------------------------------------------------------------ report + evidence
@dataclass(frozen=True)
class TestReport:
    __test__ = False
    passed: bool = False             # every case passed on the original tool, deterministically
    quality_ok: bool = False         # the tests are meaningful (all gates)
    killed_ratio: float = 0.0
    cases_run: int = 0
    reasons: tuple[str, ...] = ()
    bundle_hash: str = ""
    mutants_total: int = 0
    mutants_killed: int = 0
    survivors: tuple[str, ...] = ()
    deterministic: bool = False
    seed: int = DEFAULT_SEED
    detail: dict = field(default_factory=dict, compare=False)

    def to_dict(self) -> dict:
        d = asdict(self)
        d["reasons"] = list(self.reasons)
        d["survivors"] = list(self.survivors)
        return d

    def summary(self) -> str:
        if not self.passed:
            return "IRIS's own checks do not pass: " + (self.reasons[0] if self.reasons else "unknown")
        if not self.quality_ok:
            return "IRIS's checks pass but are not trustworthy: " + (self.reasons[0] if self.reasons else "unknown")
        return (f"{self.cases_run} checks by IRIS passed. They noticed {self.mutants_killed} of {self.mutants_total} "
                "deliberate mistakes.")


def _evidence_body(report: TestReport, bundle_hash: str) -> bytes:
    body = {"v": 1, "bundle": bundle_hash, "passed": report.passed, "quality_ok": report.quality_ok,
            "killed_ratio": round(report.killed_ratio, 4), "cases_run": report.cases_run,
            "mutants_total": report.mutants_total, "mutants_killed": report.mutants_killed,
            "deterministic": report.deterministic, "seed": report.seed, "reasons": list(report.reasons)}
    return b"iris-forge-test-evidence-v1\0" + _canon(body).encode("utf-8")


def evidence_digest(report: TestReport, bundle_hash: str | None = None, *, key: bytes | None = None) -> str:
    """Digest binding the verdict to the bundle hash (manifest+code+tests). HMAC-SHA256 under the hub's ``key`` when
    given (signed-by-hub), plain SHA-256 otherwise. Any byte change in the bundle changes the hash and so the digest."""
    h = bundle_hash if bundle_hash is not None else report.bundle_hash
    if not h:
        raise ValueError("evidence needs a bundle hash")
    body = _evidence_body(report, h)
    if key:
        return hmac.new(key, body, hashlib.sha256).hexdigest()
    return hashlib.sha256(body).hexdigest()


def signed_evidence(report: TestReport, *, key: bytes) -> dict | None:
    """Promotion-grade evidence: only for a report that passed with quality_ok; None otherwise."""
    if not (report.passed and report.quality_ok and report.bundle_hash and key):
        return None
    return {"bundle_hash": report.bundle_hash, "digest": evidence_digest(report, key=key),
            "killed_ratio": round(report.killed_ratio, 4), "cases_run": report.cases_run}


def verify_evidence(report: TestReport, bundle_hash: str, digest: str, *, key: bytes) -> bool:
    """True only if ``digest`` is the hub's HMAC for this report AND this exact bundle, and the report is good."""
    if not (report.passed and report.quality_ok and report.bundle_hash == bundle_hash and key):
        return False
    return hmac.compare_digest(evidence_digest(report, bundle_hash, key=key), str(digest))


# ------------------------------------------------------------------ evaluation
def _case_seed(seed: int, name: str) -> int:
    return int(hashlib.sha256(f"{seed}:{name}".encode()).hexdigest()[:8], 16)


class _Budget:
    def __init__(self, clock: Callable[[], float], wall_s: float) -> None:
        self.clock, self.wall_s, self.start, self.sim_ms = clock, wall_s, clock(), 0.0

    def spent(self) -> bool:
        return (self.clock() - self.start) + self.sim_ms / 1000.0 > self.wall_s


def _run_case(runner: SandboxLike, code: str, case: Case, suite_seed: int, manifest: mf.ToolManifest,
              budget: _Budget) -> tuple[SandboxOutcome, CannedBridge]:
    lim = manifest.limits
    limits = {"cpu_s": lim.cpu_s, "wall_s": lim.wall_s, "memory_mb": lim.memory_mb, "output_kb": lim.output_kb,
              "broker_calls": lim.broker_calls}
    bridge = CannedBridge(list(case.fake), frozenset(manifest.permissions.tools))
    entry = {"args": json.loads(_canon(case.args)), "seed": _case_seed(suite_seed, case.name), "now": FIXED_NOW}
    try:
        o = runner.run_forged(code, entry, limits=limits, bridge=bridge)
    except Exception as e:  # noqa: BLE001 - a runner crash is a failed run, reported, never swallowed silently
        o = SandboxOutcome(ok=False, error=f"runner error: {type(e).__name__}", exit_reason="runner_error")
    try:
        budget.sim_ms += float(getattr(o, "wall_ms", 0.0) or 0.0)
    except (TypeError, ValueError):
        pass
    return o, bridge


def _fingerprint(o: SandboxOutcome) -> tuple:
    try:
        v = _canon(o.value)
    except (TypeError, ValueError):
        v = "<unserialisable>"
    return (bool(o.ok), v, str(o.error), str(o.exit_reason))


def evaluate(manifest_dict: dict, code: str | bytes, tests: bytes | str, runner: SandboxLike, *,
             clock: Callable[[], float] = time.monotonic, wall_budget_s: float = WALL_BUDGET_S,
             min_kill_ratio: float = MIN_KILL_RATIO, max_mutants: int = MAX_MUTANTS) -> TestReport:
    """Judge a bundle's tests. Never raises for bad input: every problem becomes a reason on the report."""
    code_b = code.encode("utf-8") if isinstance(code, str) else bytes(code)
    tests_b = tests.encode("utf-8") if isinstance(tests, str) else bytes(tests)

    def fail(reasons: list[str], **kw) -> TestReport:
        return TestReport(reasons=tuple(reasons), **kw)

    try:
        manifest = mf.validate(manifest_dict, provenance=mf.Provenance(), known_tools=None, deny_tools=frozenset(),
                               shadow_names=(), other_forged=(), egress_of=lambda _t: "local")
        bhash = mf.bundle_hash(manifest, code_b, tests_b)
        suite = parse_tests(tests_b)
        source = code_b.decode("utf-8")
    except (mf.ManifestError, TestsError, UnicodeDecodeError, ValueError) as e:
        return fail([f"Bundle rejected before running: {e}"])
    try:
        ast.parse(source)
    except (SyntaxError, ValueError, RecursionError):
        return fail(["The tool's code is not valid Python text."], bundle_hash=bhash, seed=suite.seed)

    quality_reasons, detail = _quality_static(manifest, suite)
    budget = _Budget(clock, wall_budget_s)
    reasons: list[str] = []

    def base_report(**kw) -> TestReport:
        d = dict(bundle_hash=bhash, seed=suite.seed, detail=detail, cases_run=cases_run)
        d.update(kw)
        return TestReport(**d)

    cases_run = 0
    # ---- run 1 on the original tool
    first: list[tuple] = []
    failures: list[str] = []
    hop_issue = False
    for case in suite.cases:
        if budget.spent():
            return base_report(reasons=tuple(["Evaluation ran out of time."] + quality_reasons))
        o, bridge = _run_case(runner, source, case, suite.seed, manifest, budget)
        cases_run += 1
        first.append(_fingerprint(o))
        why = _judge(case, o)
        if bridge.undeclared:
            hop_issue = True
            why = why or f"it called a tool not declared in the manifest ({bridge.undeclared[0]})"
        if getattr(o, "calls_made", 0) > manifest.limits.broker_calls:
            why = why or "it made more broker calls than its limit"
        if why:
            failures.append(f"Check '{case.name}' fails: {why}.")
    if hop_issue:
        reasons.append("Hop honesty: a check made the tool call something its manifest does not declare.")
    if failures:
        return base_report(reasons=tuple(reasons + failures[:5] + quality_reasons),
                           detail={**detail, "failed_cases": len(failures)})
    # ---- run 2: determinism
    for case, fp in zip(suite.cases, first):
        if budget.spent():
            return base_report(passed=True, reasons=tuple(["Evaluation ran out of time."] + quality_reasons))
        o, _ = _run_case(runner, source, case, suite.seed, manifest, budget)
        if _fingerprint(o) != fp:
            reasons.append(f"Not deterministic: check '{case.name}' gave a different result on a second identical "
                           "run (time and randomness must come from iris.now and the seed).")
            return base_report(passed=False, reasons=tuple(reasons + quality_reasons))
    # ---- mutation
    mutants = generate_mutants(source, limit=max_mutants)
    broken = broken_mutants(source)
    survivors: list[str] = []
    killed = 0
    dead_broken = 0

    def killed_by(m: Mutant) -> bool | None:
        for case in suite.cases:
            if budget.spent():
                return None
            o, _ = _run_case(runner, m.source, case, suite.seed, manifest, budget)
            if _judge(case, o) is not None:
                return True
        return False

    for m in broken:
        k = killed_by(m)
        if k is None:
            return base_report(passed=True, deterministic=True,
                               reasons=tuple(["Evaluation ran out of time."] + quality_reasons))
        if k:
            dead_broken += 1
        else:
            reasons.append(f"The checks did not notice an obviously broken tool ({m.description}).")
    if not broken:
        reasons.append("The tool has no top-level run(), so it cannot be mutation-tested.")
    for m in mutants:
        k = killed_by(m)
        if k is None:
            return base_report(passed=True, deterministic=True,
                               reasons=tuple(["Evaluation ran out of time."] + quality_reasons))
        if k:
            killed += 1
        else:
            survivors.append(f"{m.description}: these changes to the code were not noticed by IRIS's checks")
    total = len(mutants)
    ratio = (killed / total) if total else (1.0 if broken and dead_broken == len(broken) else 0.0)
    if total and ratio < min_kill_ratio:
        reasons.append(f"The checks noticed only {killed} of {total} deliberate mistakes "
                       f"(at least {int(min_kill_ratio * 100)}% needed).")
    if killed + dead_broken == 0:
        reasons.append("Vacuous tests: they pass no matter how the tool is changed.")
    all_reasons = reasons + quality_reasons
    return base_report(passed=True, quality_ok=not all_reasons, killed_ratio=ratio, reasons=tuple(all_reasons),
                       mutants_total=total, mutants_killed=killed, survivors=tuple(survivors[:20]),
                       deterministic=True,
                       detail={**detail, "broken_killed": dead_broken, "broken_total": len(broken)})
