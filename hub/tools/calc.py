"""Deterministic math tools so the model never does arithmetic from memory.

calculate        - AST-evaluated expression (no eval/exec), percentages, common functions
convert          - units (length, mass, volume, time, speed, area, data, temperature, ...)
date_math        - add/subtract to a date, difference between dates, weekday, days until
timezone_convert - a clock time in one zone expressed in another

All pure functions: no I/O, no network, no state. Currency is deliberately NOT supported
(no live rates here); the error says so. Every failure returns a non-empty ``error``.
"""
from __future__ import annotations

import ast
import calendar
import math
import operator
import re
import time as _time
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

MAX_EXPR_LEN = 300
MAX_NODES = 200
MAX_EXPONENT = 10_000
MAX_INT_BITS = 20_000
CALC_TIMEOUT_S = 5.0

# ------------------------------------------------------------------ calculate
_BIN = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul, ast.Div: operator.truediv,
        ast.FloorDiv: operator.floordiv, ast.Mod: operator.mod, ast.Pow: operator.pow}
_UN = {ast.UAdd: operator.pos, ast.USub: operator.neg}


def _pct_of(p, x):
    return p / 100 * x


def _pct_change(old, new):
    if old == 0:
        raise ValueError("percent change from 0 is undefined")
    return (new - old) / abs(old) * 100


_FUNCS = {
    "sqrt": math.sqrt, "abs": abs, "round": round, "floor": math.floor, "ceil": math.ceil,
    "sin": math.sin, "cos": math.cos, "tan": math.tan, "asin": math.asin, "acos": math.acos,
    "atan": math.atan, "log": math.log, "ln": math.log, "log10": math.log10, "log2": math.log2,
    "exp": math.exp, "min": min, "max": max, "pow": pow, "radians": math.radians, "degrees": math.degrees,
    "factorial": math.factorial, "pct_of": _pct_of, "pct_change": _pct_change,
}
_CONSTS = {"pi": math.pi, "e": math.e, "tau": math.tau}
_MAX_FACTORIAL = 500


class CalcError(ValueError):
    """Bad expression; the message is shown to the model as-is."""


def _normalize(expr: str) -> str:
    s = expr.strip()
    s = s.replace("×", "*").replace("÷", "/").replace("−", "-").replace("^", "**").replace("$", "")
    s = re.sub(r"(?<=\d),(?=\d{3}(?!\d))", "", s)            # 2,340 -> 2340
    s = re.sub(r"(?i)\b(\d+(?:\.\d+)?|\.\d+)\s*%\s*of\s+", r"(\1/100)*", s)   # 18% of 2340
    s = re.sub(r"(?i)\bdivided by\b", "/", s)
    s = re.sub(r"(?i)\btimes\b", "*", s)
    s = re.sub(r"(?i)\bplus\b", "+", s)
    s = re.sub(r"(?i)\bminus\b", "-", s)
    s = re.sub(r"(?<=[\d)])\s*%(?!\s*[\d(a-zA-Z])", "/100", s)      # trailing 15% -> /100
    return s


def _check_size(v):
    """Reject any integer result bigger than MAX_INT_BITS bits (every BinOp and Call result)."""
    if isinstance(v, int) and not isinstance(v, bool) and v.bit_length() > MAX_INT_BITS:
        raise CalcError("result is too large")
    return v


def _pow_guard(a, b) -> None:
    if abs(b) > MAX_EXPONENT or (isinstance(a, int) and isinstance(b, int)
                                 and b > 0 and a.bit_length() * b > MAX_INT_BITS):
        raise CalcError("exponent too large")


def _eval(node, budget: list):
    budget[0] += 1
    if budget[0] > MAX_NODES:
        raise CalcError("expression is too complex")
    if _time.monotonic() > budget[1]:
        raise CalcError("expression took too long")
    if isinstance(node, ast.Expression):
        return _eval(node.body, budget)
    if isinstance(node, ast.Constant):
        v = node.value
        if isinstance(v, bool) or not isinstance(v, (int, float)):
            raise CalcError("only numbers are allowed in expressions")
        return v
    if isinstance(node, ast.Name):
        if node.id.lower() in _CONSTS:
            return _CONSTS[node.id.lower()]
        raise CalcError(f"unknown name '{node.id}' (only pi, e, tau and the listed functions are allowed)")
    if isinstance(node, ast.UnaryOp) and type(node.op) in _UN:
        return _UN[type(node.op)](_eval(node.operand, budget))
    if isinstance(node, ast.BinOp) and type(node.op) in _BIN:
        a, b = _eval(node.left, budget), _eval(node.right, budget)
        if isinstance(node.op, ast.Pow):
            _pow_guard(a, b)
        return _check_size(_BIN[type(node.op)](a, b))
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and not node.keywords:
        name = node.func.id.lower()
        fn = _FUNCS.get(name)
        if fn is None:
            raise CalcError(f"unknown function '{node.func.id}'. Allowed: " + ", ".join(sorted(_FUNCS)))
        args = [_eval(a, budget) for a in node.args]
        if name == "factorial":
            if len(args) != 1 or not float(args[0]).is_integer() or not 0 <= args[0] <= _MAX_FACTORIAL:
                raise CalcError(f"factorial needs a whole number from 0 to {_MAX_FACTORIAL}")
            args = [int(args[0])]
        if name == "pow":
            if len(args) != 2:
                raise CalcError("pow needs exactly two arguments (3-argument pow is not supported)")
            _pow_guard(args[0], args[1])
        return _check_size(fn(*args))
    raise CalcError("unsupported syntax; use numbers, + - * / // % ** ( ), pi, e and the listed functions")


def _fmt(v) -> int | float:
    if isinstance(v, bool):
        return int(v)
    if isinstance(v, int):
        return v
    if isinstance(v, float):
        if math.isnan(v) or math.isinf(v):
            raise CalcError("result is not a finite number")
        if v.is_integer() and abs(v) < 1e15:
            return int(v)
        return float(f"{v:.12g}")
    raise CalcError("result is not a number")


def calculate(expression: object) -> dict:
    if not isinstance(expression, str) or not expression.strip():
        return {"ok": False, "error": "expression is required, e.g. '18% of 2340' or '(12.5 + 7) * 3'"}
    if len(expression) > MAX_EXPR_LEN:
        return {"ok": False, "error": f"expression is too long (max {MAX_EXPR_LEN} characters)"}
    norm = _normalize(expression)
    try:
        tree = ast.parse(norm, mode="eval")
        value = _fmt(_eval(tree, [0, _time.monotonic() + CALC_TIMEOUT_S]))
    except CalcError as e:
        return {"ok": False, "expression": expression, "error": str(e)}
    except SyntaxError:
        return {"ok": False, "expression": expression,
                "error": "could not parse that as arithmetic; write it with numbers and operators, e.g. '2340 * 0.18'"}
    except ZeroDivisionError:
        return {"ok": False, "expression": expression, "error": "division by zero"}
    except (ValueError, OverflowError, TypeError, RecursionError, MemoryError) as e:
        return {"ok": False, "expression": expression, "error": f"cannot evaluate: {e}" if str(e) else "cannot evaluate"}
    return {"ok": True, "expression": expression, "result": value}


# ------------------------------------------------------------------ convert
# unit -> factor to the category's base unit
_UNITS: dict[str, dict[str, float]] = {
    "length": {"m": 1, "km": 1000, "cm": 0.01, "mm": 0.001, "um": 1e-6, "nm": 1e-9, "mi": 1609.344,
               "yd": 0.9144, "ft": 0.3048, "in": 0.0254, "nmi": 1852},
    "mass": {"kg": 1, "g": 0.001, "mg": 1e-6, "ug": 1e-9, "t": 1000, "lb": 0.45359237, "oz": 0.028349523125,
             "st": 6.35029318},
    "volume": {"l": 1, "ml": 0.001, "m3": 1000, "gal": 3.785411784, "qt": 0.946352946, "pt": 0.473176473,
               "cup": 0.2365882365, "floz": 0.0295735295625, "tbsp": 0.01478676478125, "tsp": 0.00492892159375,
               "imp_gal": 4.54609},
    "time": {"s": 1, "ms": 0.001, "us": 1e-6, "min": 60, "h": 3600, "day": 86400, "week": 604800,
             "month": 2629746, "year": 31556952},
    "speed": {"m/s": 1, "km/h": 1 / 3.6, "mph": 0.44704, "kn": 0.514444444, "ft/s": 0.3048},
    "area": {"m2": 1, "km2": 1e6, "cm2": 1e-4, "ha": 1e4, "acre": 4046.8564224, "ft2": 0.09290304,
             "in2": 0.00064516, "mi2": 2589988.110336},
    "data": {"b": 1, "kb": 1e3, "mb": 1e6, "gb": 1e9, "tb": 1e12, "pb": 1e15, "kib": 1024, "mib": 1024 ** 2,
             "gib": 1024 ** 3, "tib": 1024 ** 4, "bit": 0.125, "kbit": 125, "mbit": 125_000, "gbit": 125_000_000},
    "energy": {"j": 1, "kj": 1000, "cal": 4.184, "kcal": 4184, "wh": 3600, "kwh": 3.6e6, "btu": 1055.05585},
    "pressure": {"pa": 1, "kpa": 1000, "bar": 1e5, "psi": 6894.757293, "atm": 101325, "mmhg": 133.322387},
    "power": {"w": 1, "kw": 1000, "hp": 745.699872},
    "angle": {"deg": 1, "rad": 180 / math.pi, "turn": 360},
}
_ALIASES = {
    "meter": "m", "meters": "m", "metre": "m", "metres": "m", "kilometer": "km", "kilometers": "km",
    "kilometre": "km", "kilometres": "km", "centimeter": "cm", "centimeters": "cm", "millimeter": "mm",
    "millimeters": "mm", "mile": "mi", "miles": "mi", "yard": "yd", "yards": "yd", "foot": "ft", "feet": "ft",
    "inch": "in", "inches": "in", '"': "in", "'": "ft", "nauticalmile": "nmi",
    "kilogram": "kg", "kilograms": "kg", "kilo": "kg", "kilos": "kg", "gram": "g", "grams": "g",
    "milligram": "mg", "milligrams": "mg", "tonne": "t", "tonnes": "t", "metricton": "t",
    "pound": "lb", "pounds": "lb", "lbs": "lb", "ounce": "oz", "ounces": "oz", "stone": "st",
    "liter": "l", "liters": "l", "litre": "l", "litres": "l", "milliliter": "ml", "milliliters": "ml",
    "gallon": "gal", "gallons": "gal", "quart": "qt", "quarts": "qt", "pint": "pt", "pints": "pt",
    "cups": "cup", "tablespoon": "tbsp", "tablespoons": "tbsp", "teaspoon": "tsp", "teaspoons": "tsp",
    "fluidounce": "floz", "fluidounces": "floz", "imperialgallon": "imp_gal",
    "second": "s", "seconds": "s", "sec": "s", "secs": "s", "millisecond": "ms", "milliseconds": "ms",
    "minute": "min", "minutes": "min", "mins": "min", "hour": "h", "hours": "h", "hr": "h", "hrs": "h",
    "days": "day", "d": "day", "weeks": "week", "wk": "week", "months": "month", "years": "year", "yr": "year",
    "yrs": "year",
    "kph": "km/h", "kmh": "km/h", "kmph": "km/h", "mps": "m/s", "miles/h": "mph", "knot": "kn", "knots": "kn",
    "kts": "kn", "fps": "ft/s",
    "sqm": "m2", "sqft": "ft2", "sqkm": "km2", "sqmi": "mi2", "hectare": "ha", "hectares": "ha", "acres": "acre",
    "sqin": "in2",
    "byte": "b", "bytes": "b", "kilobyte": "kb", "kilobytes": "kb", "megabyte": "mb", "megabytes": "mb",
    "gigabyte": "gb", "gigabytes": "gb", "terabyte": "tb", "terabytes": "tb", "petabyte": "pb",
    "kibibyte": "kib", "mebibyte": "mib", "gibibyte": "gib", "tebibyte": "tib", "bits": "bit",
    "kilobit": "kbit", "megabit": "mbit", "gigabit": "gbit", "kbps": "kbit", "mbps": "mbit", "gbps": "gbit",
    "joule": "j", "joules": "j", "kilojoule": "kj", "calorie": "cal", "calories": "cal", "kilocalorie": "kcal",
    "kilocalories": "kcal", "watthour": "wh", "kilowatthour": "kwh", "kilowatthours": "kwh",
    "pascal": "pa", "kilopascal": "kpa", "atmosphere": "atm", "torr": "mmhg",
    "watt": "w", "watts": "w", "kilowatt": "kw", "kilowatts": "kw", "horsepower": "hp",
    "degree": "deg", "degrees": "deg", "radian": "rad", "radians": "rad", "turns": "turn",
    "cubicmeter": "m3", "cubicmeters": "m3", "mcg": "ug", "µg": "ug", "μm": "um", "µm": "um",
}
_TEMP = {"c": "c", "celsius": "c", "centigrade": "c", "°c": "c", "degc": "c", "degreescelsius": "c",
         "f": "f", "fahrenheit": "f", "°f": "f", "degf": "f", "degreesfahrenheit": "f",
         "k": "k", "kelvin": "k"}
_CURRENCY = {"usd", "eur", "gbp", "jpy", "cad", "aud", "chf", "cny", "inr", "mxn", "btc", "eth", "krw", "brl",
             "dollar", "dollars", "euro", "euros", "yen", "yuan", "rupee", "rupees", "peso", "pesos"}


def _canon(unit: object) -> str:
    u = str(unit or "").strip().lower().replace("_", " ")
    u = re.sub(r"\s+", " ", u).replace("²", "2").replace("³", "3")
    if u in ("fl oz", "fluid ounce", "fluid ounces"):
        return "floz"
    u = u.replace(" ", "")
    if u in _TEMP:
        return "t:" + _TEMP[u]
    if u in _ALIASES:
        return _ALIASES[u]
    for prefix in ("square", "sq"):
        if u.startswith(prefix) and len(u) > len(prefix):
            base = u[len(prefix):]
            return _ALIASES.get(base, base) + "2"
    if u.startswith("cubic") and len(u) > 5:
        base = u[5:]
        return _ALIASES.get(base, base) + "3"
    return u


def _find(unit: str) -> tuple[str, str] | None:
    if unit.startswith("t:"):
        return "temperature", unit[2:]
    for cat, table in _UNITS.items():
        if unit in table:
            return cat, unit
    return None


def _num(value: object) -> float:
    if isinstance(value, bool):
        raise CalcError("value must be a number")
    if isinstance(value, (int, float)):
        v = float(value)
    else:
        try:
            v = float(str(value).strip().replace(",", ""))
        except ValueError:
            raise CalcError("value must be a number, e.g. 72") from None
    if math.isnan(v) or math.isinf(v):
        raise CalcError("value must be a finite number")
    return v


def convert(value: object, from_unit: object, to_unit: object) -> dict:
    if not str(from_unit or "").strip() or not str(to_unit or "").strip():
        return {"ok": False, "error": "from_unit and to_unit are required, e.g. from_unit='F', to_unit='C'"}
    try:
        v = _num(value)
    except CalcError as e:
        return {"ok": False, "error": str(e)}
    fu, tu = _canon(from_unit), _canon(to_unit)
    for raw, u in ((from_unit, fu), (to_unit, tu)):
        if u in _CURRENCY:
            return {"ok": False, "error": f"'{raw}' is a currency; conversion needs live exchange rates, "
                                          "which this tool does not have. Say so, or look the rate up on the web."}
    ff, tf = _find(fu), _find(tu)
    for raw, found in ((from_unit, ff), (to_unit, tf)):
        if found is None:
            known = sorted({k for t in _UNITS.values() for k in t} | {"c", "f", "k"})
            return {"ok": False, "error": f"unknown unit '{raw}'. Known units include: " + ", ".join(known)}
    if ff[0] != tf[0]:
        return {"ok": False, "error": f"cannot convert {ff[0]} ({from_unit}) to {tf[0]} ({to_unit})"}
    if ff[0] == "temperature":
        c = {"c": v, "f": (v - 32) * 5 / 9, "k": v - 273.15}[ff[1]]
        if c < -273.15 - 1e-9:
            return {"ok": False, "error": "that is below absolute zero"}
        out = {"c": c, "f": c * 9 / 5 + 32, "k": c + 273.15}[tf[1]]
    else:
        table = _UNITS[ff[0]]
        out = v * table[ff[1]] / table[tf[1]]
    try:
        result = _fmt(out)
    except CalcError as e:
        return {"ok": False, "error": str(e)}
    if isinstance(result, float):
        result = float(f"{result:.10g}")
    return {"ok": True, "value": _fmt(v), "from": str(from_unit), "to": str(to_unit), "result": result,
            "category": ff[0]}


# ------------------------------------------------------------------ dates / time zones
_TZ_ALIASES = {
    "utc": "UTC", "gmt": "UTC", "z": "UTC", "est": "America/New_York", "edt": "America/New_York",
    "et": "America/New_York", "eastern": "America/New_York", "cst": "America/Chicago", "cdt": "America/Chicago",
    "ct": "America/Chicago", "central": "America/Chicago", "mst": "America/Denver", "mdt": "America/Denver",
    "mt": "America/Denver", "mountain": "America/Denver", "pst": "America/Los_Angeles",
    "pdt": "America/Los_Angeles", "pt": "America/Los_Angeles", "pacific": "America/Los_Angeles",
    "akst": "America/Anchorage", "hst": "Pacific/Honolulu", "bst": "Europe/London", "cet": "Europe/Paris",
    "cest": "Europe/Paris", "eet": "Europe/Athens", "ist": "Asia/Kolkata", "jst": "Asia/Tokyo",
    "kst": "Asia/Seoul", "aest": "Australia/Sydney", "aedt": "Australia/Sydney", "nzst": "Pacific/Auckland",
    "new york": "America/New_York", "chicago": "America/Chicago", "denver": "America/Denver",
    "los angeles": "America/Los_Angeles", "la": "America/Los_Angeles", "san francisco": "America/Los_Angeles",
    "seattle": "America/Los_Angeles", "toronto": "America/Toronto", "vancouver": "America/Vancouver",
    "mexico city": "America/Mexico_City", "sao paulo": "America/Sao_Paulo", "london": "Europe/London",
    "paris": "Europe/Paris", "berlin": "Europe/Berlin", "madrid": "Europe/Madrid", "rome": "Europe/Rome",
    "amsterdam": "Europe/Amsterdam", "moscow": "Europe/Moscow", "istanbul": "Europe/Istanbul",
    "dubai": "Asia/Dubai", "mumbai": "Asia/Kolkata", "delhi": "Asia/Kolkata", "india": "Asia/Kolkata",
    "singapore": "Asia/Singapore", "hong kong": "Asia/Hong_Kong", "shanghai": "Asia/Shanghai",
    "beijing": "Asia/Shanghai", "tokyo": "Asia/Tokyo", "seoul": "Asia/Seoul", "sydney": "Australia/Sydney",
    "melbourne": "Australia/Melbourne", "auckland": "Pacific/Auckland", "honolulu": "Pacific/Honolulu",
    "cairo": "Africa/Cairo", "johannesburg": "Africa/Johannesburg", "lagos": "Africa/Lagos",
}


def _local_tz():
    return datetime.now().astimezone().tzinfo or timezone.utc


def _zone(name: object):
    raw = str(name or "").strip()
    if not raw or raw.lower() in ("local", "here", "my time zone", "system"):
        return _local_tz(), "local"
    iana = _TZ_ALIASES.get(raw.lower(), raw)
    try:
        return ZoneInfo(iana), iana
    except (ZoneInfoNotFoundError, ValueError, OSError):
        pass
    m = re.fullmatch(r"(?i)(?:utc|gmt)\s*([+-])(\d{1,2})(?::?(\d{2}))?", raw)
    if m:
        sign = 1 if m.group(1) == "+" else -1
        off = timedelta(hours=int(m.group(2)), minutes=int(m.group(3) or 0)) * sign
        if abs(off) < timedelta(hours=24):
            return timezone(off), f"UTC{m.group(1)}{m.group(2)}"
    raise CalcError(f"unknown time zone '{raw}'; use an IANA name like 'America/Chicago' or a city/abbreviation "
                    "like 'Tokyo', 'PST', 'UTC+2'")


_DATE_FORMATS = ("%Y-%m-%d", "%Y/%m/%d", "%m/%d/%Y", "%m/%d/%y", "%B %d %Y", "%B %d, %Y", "%b %d %Y",
                 "%b %d, %Y", "%d %B %Y", "%d %b %Y", "%B %d", "%b %d", "%d %B", "%d %b", "%Y%m%d")


def _parse_date(value: object, today: date | None = None) -> date:
    today = today or date.today()
    s = str(value or "").strip()
    if not s:
        raise CalcError("a date is required (YYYY-MM-DD, 'today', 'tomorrow', or like 'March 3 2027')")
    low = s.lower()
    if low in ("today", "now"):
        return today
    if low == "tomorrow":
        return today + timedelta(days=1)
    if low == "yesterday":
        return today - timedelta(days=1)
    clean = re.sub(r"(?<=\d)(st|nd|rd|th)\b", "", s, flags=re.I).replace(".", "")
    for fmt in _DATE_FORMATS:
        yearless = "%Y" not in fmt and "%y" not in fmt
        try:
            d = datetime.strptime(f"{clean} {today.year}" if yearless else clean,
                                  f"{fmt} %Y" if yearless else fmt).date()
        except ValueError:
            continue
        return d
    try:
        return datetime.fromisoformat(s).date()
    except ValueError:
        raise CalcError(f"could not understand the date '{s}'; use YYYY-MM-DD") from None


def _add_months(d: date, months: int) -> date:
    y, m = divmod(d.year * 12 + d.month - 1 + months, 12)
    m += 1
    return d.replace(year=y, month=m, day=min(d.day, calendar.monthrange(y, m)[1]))


def _ymd_between(a: date, b: date) -> tuple[int, int, int]:
    if a > b:
        a, b = b, a
    months = (b.year - a.year) * 12 + b.month - a.month
    if b.day < a.day:
        months -= 1
    anchor = _add_months(a, months)
    return months // 12, months % 12, (b - anchor).days


_UNIT_WORDS = {"day": "days", "days": "days", "week": "weeks", "weeks": "weeks", "month": "months",
               "months": "months", "year": "years", "years": "years", "businessday": "business_days",
               "business_days": "business_days", "business days": "business_days", "weekday": "business_days",
               "weekdays": "business_days", "business_day": "business_days"}
DATE_OPS = ("add", "diff", "weekday", "days_until", "now")


def date_math(operation: object, date_value: object = None, other_date: object = None,
              amount: object = None, unit: object = None, *, today: date | None = None) -> dict:
    """add: date +/- amount unit. diff: other_date - date. weekday: day of week of date.
    days_until: days from today to date. now: today's date and weekday."""
    op = str(operation or "").strip().lower().replace(" ", "_")
    subtract = op == "subtract"
    op = {"subtract": "add", "difference": "diff", "between": "diff", "until": "days_until",
          "today": "now", "day_of_week": "weekday"}.get(op, op)
    if op not in DATE_OPS:
        return {"ok": False, "error": "operation must be one of: " + ", ".join(DATE_OPS)}
    today = today or date.today()
    try:
        if op == "now":
            return {"ok": True, "today": today.isoformat(), "weekday": today.strftime("%A")}
        d = _parse_date(date_value if date_value not in (None, "") else ("today" if op == "add" else ""), today)
        if op == "weekday":
            return {"ok": True, "date": d.isoformat(), "weekday": d.strftime("%A")}
        if op == "days_until":
            n = (d - today).days
            return {"ok": True, "date": d.isoformat(), "weekday": d.strftime("%A"), "days": n,
                    "description": "today" if n == 0 else (f"in {n} days" if n > 0 else f"{-n} days ago")}
        if op == "diff":
            o = _parse_date(other_date if other_date not in (None, "") else "today", today)
            days = (o - d).days
            y, m, dd = _ymd_between(d, o)
            return {"ok": True, "from": d.isoformat(), "to": o.isoformat(), "days": days,
                    "weeks": round(days / 7, 2), "breakdown": f"{y} years, {m} months, {dd} days",
                    "note": "days is positive when 'to' is later than 'from'"}
        u = _UNIT_WORDS.get(str(unit or "days").strip().lower())
        if u is None:
            return {"ok": False, "error": "unit must be one of: days, weeks, months, years, business_days"}
        try:
            n = _num(amount)
        except CalcError:
            return {"ok": False, "error": "amount must be a number (negative to go back in time)"}
        if not n.is_integer():
            return {"ok": False, "error": "amount must be a whole number"}
        n = -int(n) if subtract else int(n)
        if abs(n) > 100_000:
            return {"ok": False, "error": "amount is too large"}
        if u == "days":
            out = d + timedelta(days=n)
        elif u == "weeks":
            out = d + timedelta(weeks=n)
        elif u == "months":
            out = _add_months(d, n)
        elif u == "years":
            out = _add_months(d, 12 * n)
        else:
            out, step, left = d, (1 if n >= 0 else -1), abs(n)
            while left:
                out += timedelta(days=step)
                if out.weekday() < 5:
                    left -= 1
        return {"ok": True, "start": d.isoformat(), "result": out.isoformat(), "weekday": out.strftime("%A"),
                "operation": f"{'+' if n >= 0 else '-'}{abs(n)} {u}"}
    except CalcError as e:
        return {"ok": False, "error": str(e)}
    except (OverflowError, ValueError) as e:
        return {"ok": False, "error": f"date out of range: {e}"}


_CLOCK = re.compile(r"(?i)^\s*(\d{1,2})(?::(\d{2}))?(?::(\d{2}))?\s*(?:([ap])\.?m\.?)?\s*$")


def _parse_clock(text: str) -> time | None:
    low = text.strip().lower()
    if low in ("noon", "midday"):
        return time(12, 0)
    if low == "midnight":
        return time(0, 0)
    m = _CLOCK.match(text)
    if not m:
        return None
    h, mi, se, ap = int(m.group(1)), int(m.group(2) or 0), int(m.group(3) or 0), m.group(4)
    if ap:
        if not 1 <= h <= 12:
            return None
        h = h % 12 + (12 if ap.lower() == "p" else 0)
    if h > 23 or mi > 59 or se > 59:
        return None
    return time(h, mi, se)


def timezone_convert(time_value: object, from_tz: object, to_tz: object,
                     date_value: object = None, *, now: datetime | None = None) -> dict:
    """Convert a clock time (e.g. '3pm', '15:30', 'now') from one zone to another."""
    try:
        ftz, fname = _zone(from_tz)
        ttz, tname = _zone(to_tz)
        raw = str(time_value or "").strip()
        if not raw:
            return {"ok": False, "error": "time is required, e.g. '3pm' or '15:30' (or 'now')"}
        if raw.lower() == "now":
            base = (now or datetime.now(ftz)).astimezone(ftz)
        elif re.match(r"\d{4}-\d{2}-\d{2}T", raw):
            naive = datetime.fromisoformat(raw)
            base = naive.replace(tzinfo=ftz) if naive.tzinfo is None else naive.astimezone(ftz)
        else:
            clock = _parse_clock(raw)
            if clock is None:
                return {"ok": False, "error": f"could not understand the time '{raw}'; use '3pm' or '15:30'"}
            today_in_from = (now or datetime.now(ftz)).astimezone(ftz).date()
            d = _parse_date(date_value, today_in_from) if date_value not in (None, "") else today_in_from
            base = datetime.combine(d, clock, tzinfo=ftz)
        out = base.astimezone(ttz)
    except CalcError as e:
        return {"ok": False, "error": str(e)}
    except (ValueError, OverflowError) as e:
        return {"ok": False, "error": f"invalid time: {e}"}
    return {"ok": True, "from": f"{base:%Y-%m-%d %H:%M} {base.tzname()} ({fname})",
            "to": f"{out:%Y-%m-%d %H:%M} {out.tzname()} ({tname})", "result_time": f"{out:%H:%M}",
            "day_shift": (out.date() - base.date()).days, "weekday": out.strftime("%A")}


# ------------------------------------------------------------------ tool schemas / dispatch
TOOL_DEFINITIONS = [
    {"type": "function", "function": {
        "name": "calculate",
        "description": "Exact arithmetic: ALWAYS use this instead of doing math in your head. Handles + - * / ** %, "
                       "parentheses, percentages ('18% of 2,340', '200 * 15%'), sqrt/round/min/max/log/sin and "
                       "pct_change(old, new) for percent change. Returns the result as a number.",
        "parameters": {"type": "object", "properties": {
            "expression": {"type": "string", "description": "e.g. '18% of 2340', '(12.5 + 7) * 3', 'pct_change(80, 100)'"}},
            "required": ["expression"]}}},
    {"type": "function", "function": {
        "name": "convert",
        "description": "Convert a value between units: temperature (F/C/K), length, weight, volume, speed, area, "
                       "time spans, data sizes (MB/GB/GiB), energy, pressure. NOT for currency (no live rates). "
                       "Use for 'convert 72 F to C', 'how many km is 5 miles', 'how many MB in 2.5 GB'.",
        "parameters": {"type": "object", "properties": {
            "value": {"type": "number", "description": "The amount to convert"},
            "from_unit": {"type": "string", "description": "Unit it is in, e.g. 'F', 'mi', 'lb', 'GB'"},
            "to_unit": {"type": "string", "description": "Unit wanted, e.g. 'C', 'km', 'kg', 'MB'"}},
            "required": ["value", "from_unit", "to_unit"]}}},
    {"type": "function", "function": {
        "name": "date_math",
        "description": "Calendar arithmetic. operation='add': a date plus/minus an amount of days/weeks/months/years/"
                       "business_days ('what's the date 90 days from today', negative amount goes back). "
                       "'diff': days between two dates. 'days_until': days from today to a date ('how many days until "
                       "Christmas'). 'weekday': what day of the week a date is. 'now': today's date and weekday. "
                       "Dates are YYYY-MM-DD, 'today', 'tomorrow' or like 'July 4 2027'.",
        "parameters": {"type": "object", "properties": {
            "operation": {"type": "string", "enum": list(DATE_OPS)},
            "date": {"type": "string", "description": "Start date (default today for 'add')"},
            "other_date": {"type": "string", "description": "Second date, only for 'diff' (default today)"},
            "amount": {"type": "integer", "description": "How many units, only for 'add'; negative = earlier"},
            "unit": {"type": "string", "enum": ["days", "weeks", "months", "years", "business_days"],
                     "description": "Only for 'add' (default days)"}},
            "required": ["operation"]}}},
    {"type": "function", "function": {
        "name": "timezone_convert",
        "description": "Convert a clock time between time zones: 'what's 3pm Chicago time in Tokyo', 'what time is it in "
                       "London right now' (time='now'). Zones are IANA names or city/abbreviation (Tokyo, PST, UTC+2, "
                       "'local' = this PC's zone).",
        "parameters": {"type": "object", "properties": {
            "time": {"type": "string", "description": "'3pm', '15:30', 'noon' or 'now'"},
            "from_tz": {"type": "string", "description": "Zone the time is in, e.g. 'America/Chicago', 'PST', 'local'"},
            "to_tz": {"type": "string", "description": "Zone to express it in, e.g. 'Asia/Tokyo'"},
            "date": {"type": "string", "description": "Optional date for the time (default today); matters around daylight saving"}},
            "required": ["time", "from_tz", "to_tz"]}}},
]

CALC_TOOL_NAMES = frozenset(d["function"]["name"] for d in TOOL_DEFINITIONS)


async def run(name: str, args: dict) -> dict:
    """Async so a slow expression can never block the event loop: it runs in a worker thread under a
    hard timeout (the evaluator also checks its own deadline between nodes)."""
    import asyncio
    try:
        return await asyncio.wait_for(asyncio.to_thread(_run_sync, name, args), CALC_TIMEOUT_S + 1)
    except asyncio.TimeoutError:
        return {"ok": False, "error": "calculation took too long and was abandoned"}


def _run_sync(name: str, args: dict) -> dict:
    a = args if isinstance(args, dict) else {}
    if name == "calculate":
        return calculate(a.get("expression"))
    if name == "convert":
        return convert(a.get("value"), a.get("from_unit", a.get("from")), a.get("to_unit", a.get("to")))
    if name == "date_math":
        return date_math(a.get("operation"), a.get("date"), a.get("other_date"), a.get("amount"), a.get("unit"))
    if name == "timezone_convert":
        return timezone_convert(a.get("time"), a.get("from_tz"), a.get("to_tz"), a.get("date"))
    return {"ok": False, "error": f"unknown calc tool '{name}'"}
