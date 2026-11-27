"""math_cas: symbolic math (sympy) with a strict, non-eval-by-default input path (TL-01).

``sympy.parse_expr`` evaluates Python, so nothing user- or model-written reaches it until
:func:`check_expr` has accepted it: a character allowlist, no attribute access, no dunder,
and every identifier must be a known math name or a short variable name (<= 3 chars). The
parse itself runs with ``__builtins__`` empty and an explicit name table. The computation
then runs in a throwaway ``python -I`` child with a scrubbed environment and a hard
timeout (killed on expiry), so a runaway ``integrate`` or a parser surprise cannot take
the hub down or see its secrets.

Ops: simplify expand factor solve diff integrate limit series summation matrix equiv numeric.
Read-only, local; no network, no files.
"""
from __future__ import annotations

import asyncio
import json
import keyword
import logging
import re
import subprocess
import sys
from pathlib import Path

from hub.tools.safe_env import build_minimal_env

log = logging.getLogger("iris.math_cas")

MAX_EXPR_CHARS = 400
MAX_RESULT_CHARS = 2000
TIMEOUT_S = 15
CHILD_MEMORY_BYTES = 768 << 20
OPS = ("simplify", "expand", "factor", "solve", "diff", "integrate", "limit", "series", "summation",
       "matrix", "equiv", "numeric")
MATRIX_OPS = ("det", "inv", "rank", "rref", "eigen", "nullspace", "transpose")

_ALLOWED_CHARS = re.compile(r"^[A-Za-z0-9_ +\-*/^()\[\],.=]*$")
_IDENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_BAD_DOT = re.compile(r"(?<!\d)\.(?!\d)|\d\.[A-Za-z_]")  # '.' only inside a number
# Names an expression may use. Anything else must look like a variable (<= 3 chars).
FUNC_NAMES = frozenset({
    "sin", "cos", "tan", "cot", "sec", "csc", "asin", "acos", "atan", "sinh", "cosh", "tanh",
    "exp", "log", "ln", "sqrt", "Abs", "abs", "factorial", "binomial", "gamma", "Matrix", "Rational",
    "floor", "ceiling", "oo", "pi", "E", "I", "Max", "Min", "sign", "cbrt",
})
_VAR_NAME = re.compile(r"^[A-Za-z][A-Za-z0-9]{0,2}$")
# Python words / builtins that must never become even a plain symbol name.
_DENY_NAMES = frozenset({"if", "in", "is", "or", "and", "not", "for", "def", "del", "try", "as", "int", "str",
                         "len", "map", "dir", "id", "eval", "exec", "open", "set", "type", "vars", "chr", "ord"})
_BIG_LITERAL = re.compile(r"\d{31,}|\d[eE][+-]?\d{4,}")
MAX_POW_EXPONENT = 1000
MAX_FACTORIAL_ARG = 1000
_COMBINATORIAL = frozenset({"factorial", "binomial", "gamma"})


class CasError(ValueError):
    """Bad input; the message is shown to the model."""


def check_expr(text: object, what: str = "expression") -> str:
    """Validate and normalise one expression string; raise CasError if it is not plainly maths."""
    if not isinstance(text, str) or not text.strip():
        raise CasError(f"{what} is required")
    s = text.strip().replace("−", "-").replace("×", "*").replace("÷", "/").replace("^", "**")
    if len(s) > MAX_EXPR_CHARS:
        raise CasError(f"{what} is too long (max {MAX_EXPR_CHARS} characters)")
    if not _ALLOWED_CHARS.match(s.replace("**", "^")):
        raise CasError(f"{what} has characters that are not allowed; use digits, letters, + - * / ^ ( ) [ ] , .")
    if _BIG_LITERAL.search(s):
        raise CasError(f"{what} has a number that is too large")
    if "__" in s or _BAD_DOT.search(s):
        raise CasError(f"{what} may not use attribute access")
    for name in _IDENT.findall(s):
        if name in FUNC_NAMES:
            continue
        if (keyword.iskeyword(name) or name in _DENY_NAMES or name[0] == "_"
                or not _VAR_NAME.match(name)):
            raise CasError(f"unknown name '{name[:20]}' in {what}; use math functions or short variable names")
    return s


def _split_equation(s: str) -> str:
    """'a = b' -> '(a) - (b)'. At most one '='."""
    if s.count("=") > 1:
        raise CasError("at most one '=' per expression")
    if "=" in s:
        lhs, rhs = (p.strip() for p in s.split("="))
        if not lhs or not rhs:
            raise CasError("both sides of '=' are required")
        return f"({lhs}) - ({rhs})"
    return s


def _tail(text: str) -> str:
    return text if len(text) <= MAX_RESULT_CHARS else text[:MAX_RESULT_CHARS] + "...[truncated]"


# --------------------------------------------------------------- compute (runs in the child)
def _numeric_value(sp, node) -> float | None:
    """Float value of a constant (symbol-free) node, or None if it has symbols. Raises CasError if huge."""
    if node.free_symbols:
        return None
    try:
        return abs(float(node))  # unevaluated 10**9 is cheap; an overflowing value is refused
    except (OverflowError, ValueError, TypeError, RecursionError):
        raise CasError("a number in the expression is too large") from None


def check_tree(sp, tree, what: str = "expression") -> None:
    """Refuse expressions whose evaluation would explode (run on the UNevaluated tree)."""
    count = 0
    for node in sp.preorder_traversal(tree):
        count += 1
        if count > 2000:
            raise CasError(f"{what} is too complex")
        if isinstance(node, sp.Pow):
            exp = node.exp
            if any(isinstance(n, sp.Pow) and not n.free_symbols for n in sp.preorder_traversal(exp)):
                raise CasError(f"{what}: nested powers of plain numbers are not allowed")
            val = _numeric_value(sp, exp)
            if val is not None and val > MAX_POW_EXPONENT:
                raise CasError(f"{what}: exponent is too large (max {MAX_POW_EXPONENT})")
        elif getattr(node, "func", None) is not None and getattr(node.func, "__name__", "") in _COMBINATORIAL:
            for arg in node.args:
                val = _numeric_value(sp, arg)
                if val is not None and val > MAX_FACTORIAL_ARG:
                    raise CasError(f"{what}: factorial/binomial/gamma argument is too large (max {MAX_FACTORIAL_ARG})")


def _parse(sp, text: str, what: str = "expression"):
    from sympy.parsing.sympy_parser import (convert_xor, implicit_multiplication_application,
                                            parse_expr, standard_transformations)
    s = check_expr(text, what)
    table = {n: getattr(sp, n) for n in ("Integer", "Float", "Rational", "Symbol", "Function", "Matrix", "Add", "Mul", "Pow", "Number",
                                         "sin", "cos", "tan", "cot", "sec", "csc", "asin", "acos", "atan",
                                         "sinh", "cosh", "tanh", "exp", "log", "sqrt", "Abs", "factorial",
                                         "binomial", "gamma", "floor", "ceiling", "oo", "pi", "E", "I",
                                         "Max", "Min", "sign", "cbrt")}
    table["ln"] = sp.log
    table["abs"] = sp.Abs
    glob = {"__builtins__": {}, **table}
    tr = standard_transformations + (implicit_multiplication_application, convert_xor)
    # parse_expr evals its (transformed) input: safe only because check_expr already restricted the
    # text to maths tokens and the globals hold no builtins. It is parsed UNEVALUATED first and the
    # tree is checked for resource bombs (9**9**9, factorial(10**9)) before anything is computed.
    try:
        # Inert stand-ins: factorial(10**9) must not be COMPUTED by the check pass itself.
        inert = {**glob, **{n: sp.Function(n) for n in _COMBINATORIAL}}
        raw_tree = parse_expr(s, global_dict=inert, local_dict={}, transformations=tr, evaluate=False)
        check_tree(sp, raw_tree, what)
        return parse_expr(s, global_dict=glob, local_dict={}, transformations=tr, evaluate=True)
    except CasError:
        raise
    except Exception as e:  # noqa: BLE001 - parse errors are user-facing, not crashes
        log.debug("parse error: %r", e)
        raise CasError(f"could not parse {what}: {type(e).__name__}") from None


def _symbol(sp, var: object, expr):
    if isinstance(var, str) and var.strip():
        v = check_expr(var, "var")
        if not _VAR_NAME.match(v):
            raise CasError("var must be a short variable name like x")
        return sp.Symbol(v)
    free = sorted(expr.free_symbols, key=lambda x: x.name)
    return free[0] if free else sp.Symbol("x")


def compute(args: dict) -> dict:
    """Pure computation; imports sympy lazily. Raises CasError for bad input."""
    import sympy as sp
    op = args.get("op")
    if op not in OPS:
        raise CasError(f"op must be one of: {', '.join(OPS)}")
    raw = args.get("expr")
    if op == "equiv":
        a = _parse(sp, _split_equation(check_expr(raw)), "expr")
        b = _parse(sp, _split_equation(check_expr(args.get("expr2"), "expr2")), "expr2")
        return _equiv(sp, a, b)
    if op == "matrix":
        return _matrix(sp, args)
    e = _parse(sp, _split_equation(check_expr(raw)) if op == "solve" else raw)
    v = _symbol(sp, args.get("var"), e)
    if op == "simplify":
        out = sp.simplify(e)
    elif op == "expand":
        out = sp.expand(e)
    elif op == "factor":
        out = sp.factor(e)
    elif op == "solve":
        out = sp.solve(e, v)
    elif op == "diff":
        out = sp.diff(e, v, _small_int(args.get("order"), 1, 5))
    elif op == "integrate":
        lo, hi = args.get("lower"), args.get("upper")
        if (lo is None) != (hi is None):
            raise CasError("give both lower and upper for a definite integral, or neither")
        out = sp.integrate(e, v) if lo is None else sp.integrate(e, (v, _parse(sp, str(lo), "lower"),
                                                                     _parse(sp, str(hi), "upper")))
    elif op == "limit":
        pt = args.get("point")
        if pt is None:
            raise CasError("limit needs `point`, e.g. '0' or 'oo'")
        out = sp.limit(e, v, _parse(sp, str(pt), "point"), "+-" if args.get("direction") in (None, "") else args["direction"])
    elif op == "series":
        pt = _parse(sp, str(args.get("point", 0)), "point")
        out = sp.series(e, v, pt, _small_int(args.get("order"), 6, 20)).removeO()
    elif op == "summation":
        lo, hi = args.get("lower"), args.get("upper")
        if lo is None or hi is None:
            raise CasError("summation needs lower and upper bounds")
        out = sp.summation(e, (v, _parse(sp, str(lo), "lower"), _parse(sp, str(hi), "upper")))
    else:  # numeric
        out = sp.N(e, _small_int(args.get("digits"), 15, 50))
    return _result(sp, op, out)


def _small_int(v, default: int, cap: int) -> int:
    if v is None:
        return default
    if isinstance(v, bool) or not isinstance(v, (int, float)) or int(v) != v or not 1 <= int(v) <= cap:
        raise CasError(f"value must be a whole number from 1 to {cap}")
    return int(v)


def _result(sp, op: str, out, extra: dict | None = None) -> dict:
    return {"ok": True, "op": op, "result": _tail(str(out)), "latex": _tail(sp.latex(out)), **(extra or {})}


def _equiv(sp, a, b) -> dict:
    import random
    diff = sp.simplify(a - b)
    if diff == 0:
        return {"ok": True, "op": "equiv", "verdict": "proved", "result": "proved"}
    syms = sorted((a.free_symbols | b.free_symbols), key=lambda x: x.name)
    rng = random.Random(1234)
    agree = 0
    for _ in range(20):
        pt = {s: sp.Rational(rng.randint(-40, 40), rng.randint(1, 9)) + sp.Rational(1, 7) for s in syms}
        try:
            d = complex(sp.N((a - b).subs(pt)))
        except (TypeError, ValueError, ZeroDivisionError):
            continue
        if abs(d) < 1e-9 * (1 + abs(complex(sp.N(a.subs(pt)))) if syms else 1):
            agree += 1
        else:
            return {"ok": True, "op": "equiv", "verdict": "different", "result": "different",
                    "difference": _tail(str(diff))}
    verdict = "numerically_equal" if agree >= 10 else "unknown"
    return {"ok": True, "op": "equiv", "verdict": verdict, "result": verdict}


def _matrix(sp, args: dict) -> dict:
    kind = args.get("kind")
    if kind not in MATRIX_OPS:
        raise CasError(f"matrix needs kind: {', '.join(MATRIX_OPS)}")
    m = _parse(sp, args.get("expr") if isinstance(args.get("expr"), str) else "", "expr")
    if not isinstance(m, sp.MatrixBase):
        raise CasError("expr must be a matrix like Matrix([[1,2],[3,4]])")
    if m.rows * m.cols > 100:
        raise CasError("matrix is too large (max 100 entries)")
    if kind == "det":
        out = m.det()
    elif kind == "inv":
        if not m.is_square or m.det() == 0:
            raise CasError("matrix is not invertible")
        out = m.inv()
    elif kind == "rank":
        out = m.rank()
    elif kind == "rref":
        out = m.rref()[0]
    elif kind == "eigen":
        out = m.eigenvals()
    elif kind == "nullspace":
        out = m.nullspace()
    else:
        out = m.T
    return _result(sp, f"matrix.{kind}", out)


def worker_main() -> None:
    """Child entry: JSON args on stdin, one JSON result line on stdout."""
    from hub.sandbox import job
    ok, detail = job.apply_limits(CHILD_MEMORY_BYTES, 4, TIMEOUT_S + 5)  # memory/CPU cap; fail closed
    if not ok:
        sys.stdout.write(json.dumps({"ok": False, "error": f"math worker could not be limited ({detail})"}))
        return
    try:
        out = compute(json.loads(sys.stdin.read()))
    except CasError as e:
        out = {"ok": False, "error": str(e)}
    except Exception as e:  # noqa: BLE001 - never leak a traceback with input echoed back
        out = {"ok": False, "error": f"computation failed ({type(e).__name__})"}
    sys.stdout.write(json.dumps(out))


_ROOT = Path(__file__).resolve().parents[2]
_BOOT = ("import sys; sys.path.insert(0, sys.argv[1]); "
         "from hub.tools.math_cas import worker_main; worker_main()")


def _run_child(args: dict, timeout: float = TIMEOUT_S) -> dict:
    try:
        proc = subprocess.run([sys.executable, "-I", "-c", _BOOT, str(_ROOT)], input=json.dumps(args),
                              capture_output=True, text=True, timeout=timeout, env=build_minimal_env(),
                              cwd=str(Path(sys.executable).parent), check=False)
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": f"took longer than {timeout:.0f}s and was stopped; try a simpler expression"}
    except OSError as e:
        return {"ok": False, "error": f"could not start the math worker: {type(e).__name__}"}
    try:
        return json.loads(proc.stdout)
    except ValueError:
        log.info("math worker gave no result (rc=%s)", proc.returncode)
        return {"ok": False, "error": "the math worker failed; try a simpler expression"}


def run_sync(args: dict) -> dict:
    a = args if isinstance(args, dict) else {}
    try:  # validate in-process first: bad input never costs a process spawn
        if a.get("op") not in OPS:
            raise CasError(f"op must be one of: {', '.join(OPS)}")
        check_expr(a.get("expr"), "expr")
        if a.get("op") == "equiv":
            check_expr(a.get("expr2"), "expr2")
    except CasError as e:
        return {"ok": False, "error": str(e)}
    return _run_child({k: a.get(k) for k in ("op", "expr", "expr2", "var", "kind", "lower", "upper",
                                             "point", "direction", "order", "digits")})


TOOL_DEFINITIONS = [{"type": "function", "function": {
    "name": "math_cas",
    "description": "Symbolic math with a real computer-algebra system. ALWAYS use this for derivatives, integrals, "
                   "limits, series, solving equations, factoring, simplifying, matrices, and for checking whether two "
                   "expressions are equal; never do them from memory. op: simplify, expand, factor, solve (use 'a = b' "
                   "for equations), diff, integrate (optional lower/upper), limit (needs point), series, summation "
                   "(needs lower/upper), matrix (needs kind), equiv (compares expr and expr2), numeric.",
    "parameters": {"type": "object", "properties": {
        "op": {"type": "string", "enum": list(OPS)},
        "expr": {"type": "string", "description": "e.g. 'x^2*sin(x)', 'x^2 - 4 = 0', 'Matrix([[1,2],[3,4]])'"},
        "expr2": {"type": "string", "description": "second expression, only for op=equiv"},
        "var": {"type": "string", "description": "variable (default: the one in expr)"},
        "kind": {"type": "string", "enum": list(MATRIX_OPS), "description": "only for op=matrix"},
        "lower": {"type": "string"}, "upper": {"type": "string"},
        "point": {"type": "string", "description": "limit/series point, e.g. '0' or 'oo'"},
        "order": {"type": "integer", "description": "derivative order or series terms"},
        "digits": {"type": "integer", "description": "decimal digits for op=numeric (max 50)"}},
        "required": ["op", "expr"]}}}]

MATH_CAS_TOOL_NAMES = frozenset({"math_cas"})


async def run(name: str, args: dict, origin_device_id: str | None = None) -> dict:
    if name != "math_cas":
        return {"ok": False, "error": f"unknown tool '{name}'"}
    return await asyncio.to_thread(run_sync, args)
