"""math_cas: validation rejects code, computation is correct, child runs scrubbed with a timeout."""
import asyncio
import subprocess

import pytest

from hub.tools import math_cas
from hub.tools.math_cas import CasError, check_expr, compute


# ------------------------------------------------------------------ the gate (pure, no sympy)
@pytest.mark.parametrize("bad", [
    "__import__('os').system('calc')", "().__class__", "x.__class__", "open('f')", "lambda: 1",
    "import os", "exec('1')", "eval('1')", "'a'", "x; y", "x\ny", "a.b", "x`1`", "{1:2}", "x if y else z",
    "os.environ", "1.real", "getattr(x, y)", "[i for i in range(3)]", "x" * 500, "", "   ", None, 5,
])
def test_rejects_code_and_junk(bad):
    with pytest.raises(CasError):
        check_expr(bad)


@pytest.mark.parametrize("good", ["x^2 + 3*x - 1", "sin(x)/x", "2.5*x", "Matrix([[1,2],[3,4]])", "x**2 = 4",
                                  "sqrt(2)*pi", "oo", "2x", "log(x, 2)"])
def test_accepts_math(good):
    assert check_expr(good)


def test_caret_becomes_power():
    assert check_expr("x^2") == "x**2"


def test_compute_rejects_even_if_gate_called_directly():
    with pytest.raises(CasError):
        compute({"op": "simplify", "expr": "__import__('os')"})
    with pytest.raises(CasError):
        compute({"op": "nonsense", "expr": "x"})


def test_builtins_unavailable_in_parse():
    sp = pytest.importorskip("sympy")
    # names the gate lets through never resolve to Python builtins: they become plain symbols
    for name in ("abc", "foo", "zq1"):
        out = math_cas._parse(sp, name)
        assert isinstance(out, sp.Basic) and not callable(out) and out.free_symbols


# ------------------------------------------------------------------ results (in-process)
@pytest.mark.parametrize("args,expected", [
    ({"op": "diff", "expr": "x^3 + sin(x)"}, "3*x**2 + cos(x)"),
    ({"op": "integrate", "expr": "2*x"}, "x**2"),
    ({"op": "integrate", "expr": "x", "lower": "0", "upper": "2"}, "2"),
    ({"op": "limit", "expr": "sin(x)/x", "point": "0"}, "1"),
    ({"op": "factor", "expr": "x^2 - 1"}, "(x - 1)*(x + 1)"),
    ({"op": "expand", "expr": "(x+1)^2"}, "x**2 + 2*x + 1"),
    ({"op": "solve", "expr": "x^2 = 4"}, "[-2, 2]"),
    ({"op": "summation", "expr": "k", "var": "k", "lower": "1", "upper": "10"}, "55"),
    ({"op": "simplify", "expr": "sin(x)^2 + cos(x)^2"}, "1"),
    ({"op": "matrix", "kind": "det", "expr": "Matrix([[1,2],[3,4]])"}, "-2"),
    ({"op": "matrix", "kind": "rank", "expr": "Matrix([[1,2],[2,4]])"}, "1"),
    ({"op": "numeric", "expr": "sqrt(2)", "digits": 5}, "1.4142"),
])
def test_results(args, expected):
    pytest.importorskip("sympy")
    r = compute(args)
    assert r["ok"] and r["result"] == expected and r["latex"]


def test_series_and_equiv():
    pytest.importorskip("sympy")
    assert compute({"op": "series", "expr": "exp(x)", "point": "0", "order": 3})["result"] == "x**2/2 + x + 1"
    assert compute({"op": "equiv", "expr": "(x+1)^2", "expr2": "x^2+2x+1"})["verdict"] == "proved"
    assert compute({"op": "equiv", "expr": "x+1", "expr2": "x+2"})["verdict"] == "different"
    assert compute({"op": "equiv", "expr": "sin(x)^2", "expr2": "1-cos(x)^2"})["verdict"] in (
        "proved", "numerically_equal")


@pytest.mark.parametrize("args", [
    {"op": "limit", "expr": "x"}, {"op": "summation", "expr": "k", "lower": "1"},
    {"op": "integrate", "expr": "x", "lower": "0"}, {"op": "matrix", "expr": "x", "kind": "det"},
    {"op": "matrix", "expr": "Matrix([[1,2],[2,4]])", "kind": "inv"}, {"op": "diff", "expr": "x", "order": 99},
])
def test_bad_arguments_are_errors_not_crashes(args):
    pytest.importorskip("sympy")
    with pytest.raises(CasError):
        compute(args)


# ------------------------------------------------------------------ the child process
def test_run_sync_validates_without_spawning(monkeypatch):
    monkeypatch.setattr(math_cas, "_run_child", lambda *a, **k: pytest.fail("spawned"))
    assert math_cas.run_sync({"op": "diff", "expr": "__import__('os')"})["ok"] is False
    assert math_cas.run_sync({"op": "bogus", "expr": "x"})["ok"] is False
    assert math_cas.run_sync({"op": "equiv", "expr": "x"})["ok"] is False
    assert math_cas.run_sync("junk")["ok"] is False


def test_child_end_to_end_and_env_scrubbed():
    pytest.importorskip("sympy")
    r = math_cas.run_sync({"op": "diff", "expr": "x^2"})
    assert r == {"ok": True, "op": "diff", "result": "2*x", "latex": "2 x"}


def test_child_gets_explicit_scrubbed_env(monkeypatch):
    monkeypatch.setenv("IRIS_TOKEN", "super-secret-token")
    seen = {}

    def fake_run(cmd, **kw):
        seen.update(kw)
        return subprocess.CompletedProcess(cmd, 0, stdout='{"ok": true}', stderr="")
    monkeypatch.setattr(math_cas.subprocess, "run", fake_run)
    assert math_cas._run_child({"op": "diff", "expr": "x"}) == {"ok": True}
    assert "IRIS_TOKEN" not in seen["env"] and seen["timeout"] == math_cas.TIMEOUT_S


def test_child_timeout_and_garbage(monkeypatch):
    def boom(cmd, **kw):
        raise subprocess.TimeoutExpired(cmd, 1)
    monkeypatch.setattr(math_cas.subprocess, "run", boom)
    assert "stopped" in math_cas._run_child({"op": "diff", "expr": "x"})["error"]
    monkeypatch.setattr(math_cas.subprocess, "run",
                        lambda c, **k: subprocess.CompletedProcess(c, 1, stdout="", stderr="Traceback"))
    r = math_cas._run_child({"op": "diff", "expr": "x"})
    assert r["ok"] is False and "Traceback" not in r["error"]


def test_async_run_and_registration():
    assert asyncio.run(math_cas.run("nope", {}))["ok"] is False
    from hub.tools import extra
    assert "math_cas" in extra.EXTRA_TOOL_NAMES


# ------------------------------------------------------------------ resource bombs (security review)
import io
import time


@pytest.mark.parametrize("bomb", [
    "9**9**9", "9^9^9", "factorial(10**9)", "factorial(1000000)", "binomial(10**9, 5)", "gamma(10**8)",
    "x**100000", "(x+1)**5000", "10**10**10", "2**(2**30)",
    "1" + "0" * 40, "1e99999", "if", "for", "lambda", "not", "def", "in", "int", "eval", "None", "True",
])
def test_bombs_and_keywords_refused_fast(bomb):
    pytest.importorskip("sympy")
    t = time.monotonic()
    with pytest.raises(CasError):
        compute({"op": "simplify", "expr": bomb})
    assert time.monotonic() - t < 3


def test_run_sync_refuses_bomb_without_hanging():
    pytest.importorskip("sympy")
    t = time.monotonic()
    r = math_cas.run_sync({"op": "numeric", "expr": "9**9**9"})
    assert r["ok"] is False and time.monotonic() - t < 10


@pytest.mark.parametrize("args,expected", [
    ({"op": "simplify", "expr": "factorial(20)"}, "2432902008176640000"),
    ({"op": "expand", "expr": "(x+1)^10"},
     "x**10 + 10*x**9 + 45*x**8 + 120*x**7 + 210*x**6 + 252*x**5 + 210*x**4 + 120*x**3 + 45*x**2 + 10*x + 1"),
    ({"op": "diff", "expr": "x^x"}, "x**x*(log(x) + 1)"),
    ({"op": "simplify", "expr": "factorial(n)"}, "factorial(n)"),
])
def test_legit_math_still_works(args, expected):
    pytest.importorskip("sympy")
    assert compute(args)["result"] == expected


def _run_worker(monkeypatch, limits_result):
    from hub.sandbox import job
    seen = {}
    monkeypatch.setattr(job, "apply_limits", lambda mem, procs, cpu: seen.update(mem=mem) or limits_result)
    monkeypatch.setattr(math_cas.sys, "stdin", io.StringIO('{"op": "numeric", "expr": "1+1"}'))
    out = io.StringIO()
    monkeypatch.setattr(math_cas.sys, "stdout", out)
    math_cas.worker_main()
    return seen, out.getvalue()


def test_child_applies_memory_limit(monkeypatch):
    seen, out = _run_worker(monkeypatch, (True, "x"))
    assert seen["mem"] == math_cas.CHILD_MEMORY_BYTES and '"ok": true' in out


def test_child_fails_closed_if_limits_fail(monkeypatch):
    _, out = _run_worker(monkeypatch, (False, "nope"))
    assert '"ok": false' in out
