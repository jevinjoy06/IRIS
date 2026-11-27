"""calculate / convert / date_math / timezone_convert: correctness and adversarial input."""
import asyncio
import json
from datetime import date, datetime
from zoneinfo import ZoneInfo

import pytest

from hub.agent import risk
from hub.tools import calc, registry


@pytest.mark.parametrize("expr,expected", [
    ("18% of 2,340", 421.2),
    ("(12.5 + 7) * 3", 58.5),
    ("2^10", 1024),
    ("2 ** 0.5", 1.41421356237),
    ("200 * 15%", 30),
    ("10 % 3", 1),
    ("7 // 2", 3),
    ("sqrt(144) + 1", 13),
    ("max(3, 9)", 9),
    ("pct_change(80, 100)", 25),
    ("pct_of(15, 200)", 30),
    ("-3 + 5", 2),
    ("1,000,000 / 8", 125000),
    ("$20 * 3", 60),
    ("12 times 12", 144),
    ("0.1 + 0.2", 0.3),
    ("factorial(5)", 120),
    ("pi * 2", 6.28318530718),
])
def test_calculate_values(expr, expected):
    out = calc.calculate(expr)
    assert out["ok"], out
    assert out["result"] == pytest.approx(expected)


@pytest.mark.parametrize("expr", [
    "__import__('os').system('calc')", "open('x')", "().__class__", "(1).__class__.__bases__", "lambda: 1",
    "[x for x in range(9)]", "'a' * 5", "a", "1 if 1 else 2", "exec('1')", "os.system('x')", "True",
    "9 ** 9 ** 9", "10 ** 100000", "pow(2, 99999999)", "factorial(100000)", "1 / 0", "sqrt(-1)", "log(0)",
    "", "   ", "1 +", "((((", "x" * 400, "1+" * 200 + "1", "abs(1, 2)", "round()", "pi(1)", "max()",
])
def test_calculate_rejects_and_never_executes(expr):
    out = calc.calculate(expr)
    assert out["ok"] is False and out["error"].strip()


def test_calculate_non_string():
    for bad in (None, 5, ["1+1"], {"a": 1}):
        out = calc.calculate(bad)
        assert out["ok"] is False and out["error"]


def test_calculate_no_side_effects(tmp_path):
    marker = tmp_path / "pwned"
    calc.calculate(f"__import__('pathlib').Path(r'{marker}').write_text('x')")
    assert not marker.exists()


@pytest.mark.parametrize("v,f,t,expected", [
    (72, "F", "C", 22.22222222),
    (100, "C", "F", 212),
    (0, "C", "K", 273.15),
    (5, "km", "mi", 3.106855961),
    (1, "gallon", "l", 3.785411784),
    (2.5, "GB", "MB", 2500),
    (1, "GiB", "MiB", 1024),
    (100, "mph", "km/h", 160.9344),
    (2, "sq ft", "m2", 0.18580608),
    (150, "lbs", "kg", 68.0388555),
    ("1,000", "g", "kg", 1),
    (90, "min", "h", 1.5),
])
def test_convert(v, f, t, expected):
    out = calc.convert(v, f, t)
    assert out["ok"], out
    assert out["result"] == pytest.approx(expected, rel=1e-6)


@pytest.mark.parametrize("v,f,t", [
    (5, "usd", "eur"), (5, "EUR", "gbp"), (1, "btc", "usd"),       # currency: no live rates
    (3, "kg", "m"), (1, "foo", "m"), (1, "m", "bar"), ("abc", "m", "km"), (float("nan"), "m", "km"),
    (float("inf"), "m", "km"), (-500, "C", "K"), (1, "", "m"), (1, "m", ""), (True, "m", "km"),
    (1, "__import__", "m"),
])
def test_convert_errors_are_clear(v, f, t):
    out = calc.convert(v, f, t)
    assert out["ok"] is False and out["error"].strip()


def test_currency_error_says_why():
    assert "exchange rates" in calc.convert(5, "usd", "eur")["error"]


TODAY = date(2026, 11, 19)   # a Thursday


def dm(*a, **k):
    return calc.date_math(*a, today=TODAY, **k)


def test_date_add_days_months_years():
    assert dm("add", "2026-11-19", amount=90, unit="days")["result"] == "2027-02-17"
    assert dm("add", "2026-01-31", amount=1, unit="months")["result"] == "2026-02-28"     # clamps
    assert dm("add", "2024-02-29", amount=1, unit="years")["result"] == "2025-02-28"
    assert dm("add", amount=-1, unit="weeks")["result"] == "2026-11-12"                    # default today
    assert dm("subtract", "tomorrow", amount=1, unit="days")["result"] == "2026-11-19"


def test_date_business_days():
    assert dm("add", "2026-11-20", amount=1, unit="business_days")["result"] == "2026-11-23"   # Fri -> Mon
    assert dm("add", "2026-11-23", amount=-1, unit="business_days")["result"] == "2026-11-20"


def test_date_diff_until_weekday():
    out = dm("diff", "2026-01-01", "2026-12-25")
    assert out["days"] == 358 and "11 months" in out["breakdown"]
    assert dm("days_until", "2026-12-25")["days"] == 36
    assert dm("days_until", "2026-11-01")["days"] == -18
    assert dm("weekday", "July 4 2027")["weekday"] == "Sunday"
    assert dm("now")["weekday"] == "Thursday"
    assert dm("diff", "2026-12-25")["days"] == -36         # other_date defaults to today


@pytest.mark.parametrize("args,kw", [
    (("bogus",), {}), (("add", "not a date"), {"amount": 1}), (("add", "2026-02-30"), {"amount": 1}),
    (("add", "2026-01-01"), {"amount": "abc"}), (("add", "2026-01-01"), {"amount": 1.5}),
    (("add", "2026-01-01"), {"amount": 10**9}), (("add", "2026-01-01"), {"amount": 1, "unit": "fortnights"}),
    (("add", "9999-12-31"), {"amount": 5}), (("weekday", ""), {}), (("days_until", "garbage"), {}),
    ((None,), {}), (("add", "2026-01-01"), {"amount": None}),
])
def test_date_math_errors(args, kw):
    out = dm(*args, **kw)
    assert out["ok"] is False and out["error"].strip()


def test_timezone_convert_basic_and_dst():
    now = datetime(2026, 11, 19, 12, 0, tzinfo=ZoneInfo("America/Chicago"))
    out = calc.timezone_convert("3pm", "Chicago", "Tokyo", now=now)
    assert out["ok"] and out["result_time"] == "06:00" and out["day_shift"] == 1
    # DST: London is UTC+1 in summer, UTC+0 in winter
    assert calc.timezone_convert("9:00", "UTC", "London", "2026-07-01")["result_time"] == "10:00"
    assert calc.timezone_convert("9:00", "UTC", "London", "2026-01-01")["result_time"] == "09:00"
    assert calc.timezone_convert("noon", "UTC+2", "UTC", "2026-01-01")["result_time"] == "10:00"
    assert calc.timezone_convert("now", "UTC", "Asia/Tokyo")["ok"]
    assert calc.timezone_convert("12am", "UTC", "UTC", "2026-01-01")["result_time"] == "00:00"


@pytest.mark.parametrize("t,f,to", [
    ("", "UTC", "UTC"), ("25:00", "UTC", "UTC"), ("3pm", "Atlantis", "UTC"), ("3pm", "UTC", "../../etc"),
    ("13pm", "UTC", "UTC"), ("tea time", "UTC", "UTC"), (None, "UTC", "UTC"),
])
def test_timezone_errors(t, f, to):
    out = calc.timezone_convert(t, f, to)
    assert out["ok"] is False and out["error"].strip()


def test_registered_and_classified_and_dispatches():
    names = {t["function"]["name"] for t in registry.TOOL_DEFINITIONS}
    for n in ("calculate", "convert", "date_math", "timezone_convert"):
        assert n in names
        assert risk.policy_class(n) == "read_only"
        assert risk.assess(n, {})[0] == "none"
    out = json.loads(asyncio.run(registry.async_dispatch("calculate", {"expression": "18% of 2340"}, None)))
    assert out["result"] == pytest.approx(421.2)
    out = json.loads(asyncio.run(registry.async_dispatch("convert", {"value": 72, "from_unit": "F", "to_unit": "C"}, None)))
    assert out["result"] == pytest.approx(22.2222222)
    # models sometimes use from/to
    out = json.loads(asyncio.run(registry.async_dispatch("convert", {"value": 1, "from": "km", "to": "m"}, None)))
    assert out["result"] == 1000
    # missing args come back as a clean error, not a crash
    out = json.loads(asyncio.run(registry.async_dispatch("calculate", {}, None)))
    assert out["ok"] is False and out["error"]


# ------------------------------------------------------------------ resource-exhaustion guards
@pytest.mark.parametrize("expr", [
    "pow(9, 10**9)", "pow(9, 1000000000)", "9**9**9", "factorial(10**6)", "factorial(501)",
    "(9**9999)**9999", "pow(pow(9, 9999), 9999)", "2**19999 * 2**19999", "pow(2, 20001)",
    "10**5000 * 10**5000", "pow(2, 3, 5)", "pow(2.0, 10**9)", "9.0**99999", "exp(10**6)",
    "float(1)", "1e308 * 10", "10**308 * 10**308 * 1.0",
])
def test_calc_size_and_overflow_guards(expr):
    import time
    t0 = time.monotonic()
    out = calc.calculate(expr)
    assert time.monotonic() - t0 < 3
    assert out["ok"] is False and out["error"].strip()


def test_calc_big_but_allowed_still_works():
    assert calc.calculate("2**1000")["ok"]
    assert calc.calculate("pow(2, 64)")["result"] == 2 ** 64
    assert calc.calculate("factorial(100)")["ok"]


def test_calc_inf_nan_rejected():
    for expr in ("1e308 * 1e308", "log(0)", "sqrt(-1)", "0 * 1e999"):
        out = calc.calculate(expr)
        assert out["ok"] is False and out["error"]


def test_calc_runs_off_the_event_loop_with_timeout(monkeypatch):
    import time

    def slow(_a):
        time.sleep(3)
        return {"ok": True}
    monkeypatch.setattr(calc, "calculate", slow)
    monkeypatch.setattr(calc, "CALC_TIMEOUT_S", 0.2)
    out = asyncio.run(calc.run("calculate", {"expression": "1"}))
    assert out["ok"] is False and "too long" in out["error"]
