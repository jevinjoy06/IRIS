"""Time/date/format extras (W1-e): world_clock, business_days, countdown, number_format, random_pick.

Pure computation on the caller's arguments: no network, no files, no eval. Every input is size-bounded and
validated; the only ambient input is ``hub.clock`` (the test seam). Read-only, local egress, nothing untrusted.
"""
from __future__ import annotations

import math
import random
import re
import secrets
from datetime import date, datetime, timedelta, timezone
from decimal import ROUND_HALF_UP, Context, Decimal, InvalidOperation

from hub import clock
from hub.tools import policy_decl

try:  # zoneinfo needs the tzdata package on Windows (hub/requirements.lock.txt pins it)
    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
except ImportError:  # pragma: no cover - python < 3.9
    ZoneInfo = None  # type: ignore[assignment,misc]
    ZoneInfoNotFoundError = KeyError  # type: ignore[assignment,misc]

MAX_ZONES = 12
MAX_HOLIDAYS = 500
MAX_ADD_DAYS = 36500          # 100 years of business days
MAX_COUNT_SPAN_DAYS = 73050   # 200 years
MAX_ITEMS = 1000
MAX_ITEM_CHARS = 200
MAX_PICK = 1000
MAX_DICE = 100
MAX_SIDES = 1000
MAX_MODIFIER = 1_000_000
MAX_NUMBER_CHARS = 400
MAX_DIGITS_EXPONENT = 300
MAX_DATETIME_CHARS = 64

_ZONE_RE = re.compile(r"^[A-Za-z0-9_+\-]+(/[A-Za-z0-9_+\-]+){0,2}$")
_DICE_RE = re.compile(r"^\s*(\d{1,3})?\s*[dD]\s*(\d{1,4})\s*(?:([+-])\s*(\d{1,7}))?\s*$")


class ToolError(ValueError):
    """Bad input; the message is shown to the model."""


# ---- shared helpers -------------------------------------------------------------------------------------------

def _zone(name: object) -> "ZoneInfo":
    if not isinstance(name, str) or not name.strip():
        raise ToolError("zone must be a non-empty IANA name such as 'America/New_York' or 'UTC'")
    name = name.strip()
    if len(name) > 64 or not _ZONE_RE.match(name):
        raise ToolError(f"invalid time zone name {name[:40]!r}; use an IANA name like 'Europe/Paris'")
    if ZoneInfo is None:
        raise ToolError("time zone data is unavailable on this hub (python zoneinfo missing)")
    try:
        return ZoneInfo(name)
    except ZoneInfoNotFoundError as e:
        raise ToolError(f"unknown time zone {name!r}; use an IANA name like 'Asia/Tokyo'. If every zone fails, "
                        "the tzdata package is not installed on the hub (pip install tzdata)") from e
    except (ValueError, OSError) as e:
        raise ToolError(f"invalid time zone {name!r}") from e


def _parse_dt(text: object, what: str) -> datetime:
    if not isinstance(text, str) or not text.strip():
        raise ToolError(f"{what} must be an ISO 8601 date-time string like '2027-03-14T09:30:00' or '2027-03-14'")
    s = text.strip()
    if len(s) > MAX_DATETIME_CHARS:
        raise ToolError(f"{what} is too long")
    if s[-1] in "zZ":
        s = s[:-1] + "+00:00"
    try:
        return datetime.fromisoformat(s)
    except ValueError as e:
        raise ToolError(f"{what} is not a valid ISO 8601 date-time: {text[:40]!r}") from e


def _parse_date(text: object, what: str) -> date:
    if not isinstance(text, str) or not text.strip():
        raise ToolError(f"{what} must be an ISO date string like '2027-03-14'")
    s = text.strip()
    if len(s) > MAX_DATETIME_CHARS:
        raise ToolError(f"{what} is too long")
    try:
        return date.fromisoformat(s[:10]) if len(s) > 10 and s[10] in "Tt " else date.fromisoformat(s)
    except ValueError as e:
        raise ToolError(f"{what} is not a valid ISO date (YYYY-MM-DD): {text[:40]!r}") from e


def _int(v: object, what: str, lo: int, hi: int) -> int:
    if isinstance(v, bool) or not isinstance(v, (int, float)) or (isinstance(v, float) and not v.is_integer()):
        raise ToolError(f"{what} must be an integer")
    n = int(v)
    if not lo <= n <= hi:
        raise ToolError(f"{what} must be between {lo} and {hi}")
    return n


def _fmt_offset(td: timedelta | None) -> str:
    secs = int((td or timedelta(0)).total_seconds())
    sign = "+" if secs >= 0 else "-"
    secs = abs(secs)
    return f"{sign}{secs // 3600:02d}:{secs % 3600 // 60:02d}"


# ---- world_clock ----------------------------------------------------------------------------------------------

def world_clock(args: dict) -> dict:
    zones = args.get("zones")
    if isinstance(zones, str):
        zones = [zones]
    if not isinstance(zones, list) or not zones:
        raise ToolError("zones must be a list of IANA zone names, e.g. ['America/New_York', 'Asia/Tokyo']")
    if len(zones) > MAX_ZONES:
        raise ToolError(f"at most {MAX_ZONES} zones per call")
    if args.get("at") not in (None, ""):
        at = _parse_dt(args["at"], "at")
        if at.tzinfo is None:
            at = at.replace(tzinfo=timezone.utc)   # a naive 'at' is read as UTC
        at = at.astimezone(timezone.utc)
    else:
        at = clock.get().now().astimezone(timezone.utc)
    out, bad = [], []
    for z in zones:
        try:
            info = _zone(z)
        except ToolError as e:
            bad.append(str(e))
            continue
        local = at.astimezone(info)
        dst = local.dst()
        out.append({"zone": info.key, "iso": local.isoformat(), "date": local.date().isoformat(),
                    "time": local.strftime("%H:%M:%S"), "weekday": local.strftime("%A"),
                    "abbreviation": local.tzname(), "utc_offset": _fmt_offset(local.utcoffset()),
                    "is_dst": bool(dst and dst != timedelta(0))})
    if bad:
        return {"ok": False, "error": "; ".join(bad)}
    return {"ok": True, "utc": at.isoformat(), "clocks": out}


# ---- business_days --------------------------------------------------------------------------------------------

def _holidays(raw: object) -> frozenset[date]:
    if raw in (None, ""):
        return frozenset()
    if not isinstance(raw, list):
        raise ToolError("holidays must be a list of ISO dates")
    if len(raw) > MAX_HOLIDAYS:
        raise ToolError(f"at most {MAX_HOLIDAYS} holidays")
    return frozenset(_parse_date(h, "holiday") for h in raw)


def _weekend(raw: object) -> frozenset[int]:
    if raw in (None, "", "sat_sun"):
        return frozenset({5, 6})
    if raw == "fri_sat":
        return frozenset({4, 5})
    if raw == "sun":
        return frozenset({6})
    if raw == "none":
        return frozenset()
    raise ToolError("weekend must be one of: sat_sun (default), fri_sat, sun, none")


def business_days(args: dict) -> dict:
    op = args.get("op")
    if op not in ("add", "count"):
        raise ToolError("op must be 'add' or 'count'")
    start = _parse_date(args.get("start"), "start")
    hol, wk = _holidays(args.get("holidays")), _weekend(args.get("weekend"))

    def is_bd(d: date) -> bool:
        return d.weekday() not in wk and d not in hol

    if op == "add":
        n = _int(args.get("days"), "days", -MAX_ADD_DAYS, MAX_ADD_DAYS)
        step, left, d, scanned = (1 if n >= 0 else -1), abs(n), start, 0
        try:
            while left:
                d += timedelta(days=step)
                scanned += 1
                if scanned > MAX_ADD_DAYS * 8:
                    raise ToolError("too many holidays: no business day found in a reasonable span")
                if is_bd(d):
                    left -= 1
        except OverflowError:
            raise ToolError("result is outside the supported date range (years 1 to 9999)") from None
        return {"ok": True, "op": "add", "start": start.isoformat(), "business_days": n, "result": d.isoformat(),
                "weekday": d.strftime("%A"), "start_is_business_day": is_bd(start)}
    end = _parse_date(args.get("end"), "end")
    sign, lo, hi = (1, start, end) if start <= end else (-1, end, start)
    if (hi - lo).days > MAX_COUNT_SPAN_DAYS:
        raise ToolError(f"range too long (max {MAX_COUNT_SPAN_DAYS} days)")
    count = sum(1 for i in range((hi - lo).days + 1) if is_bd(lo + timedelta(days=i)))
    return {"ok": True, "op": "count", "start": start.isoformat(), "end": end.isoformat(),
            "business_days": sign * count, "inclusive": True, "calendar_days": (end - start).days}


# ---- countdown ------------------------------------------------------------------------------------------------

def _plural(n: int, unit: str) -> str:
    return f"{n} {unit}{'' if n == 1 else 's'}"


def human_duration(seconds: int) -> str:
    seconds = abs(int(seconds))
    if seconds == 0:
        return "0 seconds"
    years, rem = divmod(seconds, 365 * 86400)
    days, rem = divmod(rem, 86400)
    hours, rem = divmod(rem, 3600)
    minutes, secs = divmod(rem, 60)
    parts = [(years, "year"), (days, "day"), (hours, "hour"), (minutes, "minute"), (secs, "second")]
    if seconds >= 3600:
        parts = parts[:4]
    return ", ".join(_plural(n, u) for n, u in parts if n)


def countdown(args: dict) -> dict:
    target = _parse_dt(args.get("target"), "target")
    zname = args.get("tz")
    info = _zone(zname) if zname not in (None, "") else timezone.utc
    note = None
    if target.tzinfo is None:
        if isinstance(info, ZoneInfo):
            aware = target.replace(tzinfo=info)
            round_trip = aware.astimezone(timezone.utc).astimezone(info)
            if round_trip.replace(tzinfo=None) != target:
                note = "that local time does not exist (DST gap), so it was moved forward past the gap"
                aware = round_trip
            elif target.replace(tzinfo=info, fold=0).utcoffset() != target.replace(tzinfo=info, fold=1).utcoffset():
                note = "that local time happens twice (DST overlap); the first occurrence was used"
            target = aware
        else:
            target = target.replace(tzinfo=timezone.utc)
    now = clock.get().now()
    try:
        secs = (target - now).total_seconds()
        cal_days = (target.date() - now.astimezone(target.tzinfo).date()).days
    except OverflowError:
        raise ToolError("date out of range") from None
    total = math.floor(secs) if secs >= 0 else -math.floor(-secs)
    direction = "until" if total > 0 else ("since" if total < 0 else "now")
    phrase = "right now" if total == 0 else (f"in {human_duration(total)}" if total > 0 else f"{human_duration(total)} ago")
    out = {"ok": True, "target": target.isoformat(), "now": now.isoformat(), "direction": direction,
           "seconds": total, "calendar_days": cal_days, "human": phrase, "target_weekday": target.strftime("%A")}
    if note:
        out["note"] = note
    return out


# ---- number_format --------------------------------------------------------------------------------------------

_CTX = Context(prec=1200)
# locale: (decimal sep, group sep, indian grouping, currency symbol after the number, space before percent)
LOCALES = {
    "en-US": (".", ",", False, False, False), "en-GB": (".", ",", False, False, False),
    "en-CA": (".", ",", False, False, False), "en-AU": (".", ",", False, False, False),
    "en-IN": (".", ",", True, False, False), "de-DE": (",", ".", False, True, True),
    "de-CH": (".", "’", False, False, False), "fr-FR": (",", " ", False, True, True),
    "es-ES": (",", ".", False, True, True), "it-IT": (",", ".", False, True, False),
    "pt-BR": (",", ".", False, False, False), "nl-NL": (",", ".", False, False, False),
    "ja-JP": (".", ",", False, False, False), "zh-CN": (".", ",", False, False, False),
    "sv-SE": (",", " ", False, True, True), "ru-RU": (",", " ", False, True, True),
}
CURRENCIES = {"USD": ("$", 2), "EUR": ("€", 2), "GBP": ("£", 2), "JPY": ("¥", 0),
              "CNY": ("CN¥", 2), "INR": ("₹", 2), "CAD": ("CA$", 2), "AUD": ("A$", 2),
              "CHF": ("CHF", 2), "MXN": ("MX$", 2), "BRL": ("R$", 2), "KRW": ("₩", 0),
              "SEK": ("kr", 2), "NOK": ("kr", 2), "NZD": ("NZ$", 2)}
UNITS = {"km": "km", "m": "m", "cm": "cm", "mm": "mm", "mi": "mi", "ft": "ft", "in": "in", "kg": "kg",
         "g": "g", "lb": "lb", "oz": "oz", "l": "L", "ml": "mL", "c": "°C", "f": "°F",
         "kb": "KB", "mb": "MB", "gb": "GB", "tb": "TB", "mph": "mph", "kph": "km/h", "s": "s",
         "min": "min", "h": "h", "w": "W", "kw": "kW", "kwh": "kWh"}
STYLES = ("decimal", "currency", "percent", "scientific", "compact", "ordinal", "unit")


def _to_decimal(v: object) -> Decimal:
    if isinstance(v, bool) or v is None:
        raise ToolError("value must be a number or a numeric string")
    if isinstance(v, float):
        if not math.isfinite(v):
            raise ToolError("value must be a finite number (NaN and infinity are not supported)")
        s = repr(v)
    elif isinstance(v, int):
        s = str(v)
    elif isinstance(v, str):
        s = v.strip().replace("_", "")
    else:
        raise ToolError("value must be a number or a numeric string")
    if not s or len(s) > MAX_NUMBER_CHARS:
        raise ToolError(f"value must be 1 to {MAX_NUMBER_CHARS} characters")
    try:
        d = Decimal(s)
    except InvalidOperation:
        raise ToolError(f"not a number: {s[:30]!r}") from None
    if not d.is_finite():
        raise ToolError("value must be a finite number (NaN and infinity are not supported)")
    if d != 0 and abs(d.adjusted()) > MAX_DIGITS_EXPONENT:
        raise ToolError(f"value out of range (magnitude beyond 1e{MAX_DIGITS_EXPONENT})")
    return d


def _round(d: Decimal, places: int) -> Decimal:
    return d.quantize(Decimal(1).scaleb(-places), rounding=ROUND_HALF_UP, context=_CTX)


def _group(int_part: str, sep: str, indian: bool) -> str:
    if len(int_part) <= 3:
        return int_part
    head, tail = int_part[:-3], int_part[-3:]
    size = 2 if indian else 3
    chunks = []
    while head:
        chunks.append(head[-size:])
        head = head[:-size]
    return sep.join(reversed(chunks)) + sep + tail


def _plain(d: Decimal, places: int, loc: tuple, grouping: bool = True) -> str:
    q = _round(d, places)
    text = format(q.copy_abs(), "f")
    ip, _, fp = text.partition(".")
    if grouping:
        ip = _group(ip, loc[1], loc[2])
    return ("-" if q < 0 else "") + ip + (loc[0] + fp if fp else "")


def _ordinal(d: Decimal) -> str:
    if d != d.to_integral_value():
        raise ToolError("ordinal style needs a whole number")
    n = int(d)
    a = abs(n)
    suffix = "th" if 10 <= a % 100 <= 20 else {1: "st", 2: "nd", 3: "rd"}.get(a % 10, "th")
    return f"{n}{suffix}"


def number_format(args: dict) -> dict:
    d = _to_decimal(args.get("value"))
    style = args.get("style", "decimal")
    if style not in STYLES:
        raise ToolError(f"style must be one of: {', '.join(STYLES)}")
    lname = args.get("locale", "en-US")
    if lname not in LOCALES:
        raise ToolError(f"locale must be one of: {', '.join(sorted(LOCALES))}")
    loc = LOCALES[lname]
    dec_arg = args.get("decimals")
    places = None if dec_arg in (None, "") else _int(dec_arg, "decimals", 0, 20)
    cur = None
    if style == "currency":
        cur = str(args.get("currency", "USD")).upper()
        if cur not in CURRENCIES:
            raise ToolError(f"currency must be one of: {', '.join(sorted(CURRENCIES))}")
        sym, default_places = CURRENCIES[cur]
        body = _plain(d, default_places if places is None else places, loc)
        neg = body.startswith("-")
        body = body.lstrip("-")
        text = f"{body} {sym}" if loc[3] else f"{sym}{body}"
        text = "-" + text if neg else text
    elif style == "percent":   # value is a fraction: 0.256 -> 25.6%
        text = _plain(_CTX.multiply(d, 100), 0 if places is None else places, loc) + (" %" if loc[4] else "%")
    elif style == "scientific":
        p = 3 if places is None else places
        exp = d.adjusted() if d != 0 else 0
        mant = _CTX.scaleb(d, -exp)
        if _round(mant, p).copy_abs() >= 10:      # rounding carried (9.9996 -> 10.000)
            mant, exp = _CTX.scaleb(mant, -1), exp + 1
        text = f"{_plain(mant, p, loc, grouping=False)}E{exp}"
    elif style == "compact":
        scale, suffix = 0, ""
        for sc, sf in ((12, "T"), (9, "B"), (6, "M"), (3, "K")):
            if d.copy_abs() >= _CTX.scaleb(Decimal(1), sc):
                scale, suffix = sc, sf
                break
        shown = _plain(_CTX.scaleb(d, -scale), 1 if places is None else places, loc, grouping=scale == 12)
        if places is None and shown.endswith(loc[0] + "0"):
            shown = shown[: -len(loc[0]) - 1]
        text = shown + suffix
    elif style == "ordinal":
        text = _ordinal(d)
    elif style == "unit":
        u = str(args.get("unit", "")).lower()
        if u not in UNITS:
            raise ToolError(f"unit must be one of: {', '.join(sorted(UNITS))}")
        text = f"{_plain(d, 2 if places is None else places, loc)} {UNITS[u]}"
    else:
        exp10 = d.as_tuple().exponent
        natural = min(-exp10, 20) if isinstance(exp10, int) and exp10 < 0 else 0
        text = _plain(d, natural if places is None else places, loc)
    return {"ok": True, "formatted": text, "style": style, "locale": lname,
            **({"currency": cur} if cur else {})}


# ---- random_pick ----------------------------------------------------------------------------------------------

def _rng(seed: object):
    if seed in (None, ""):
        return secrets.SystemRandom(), False
    if isinstance(seed, bool) or not isinstance(seed, int) or abs(seed) > 2**63:
        raise ToolError("seed must be an integer")
    return random.Random(seed), True


def _items(raw: object) -> list:
    if not isinstance(raw, list) or not raw:
        raise ToolError("items must be a non-empty list")
    if len(raw) > MAX_ITEMS:
        raise ToolError(f"at most {MAX_ITEMS} items")
    for it in raw:
        if isinstance(it, bool) or not isinstance(it, (str, int, float)):
            raise ToolError("items must be strings or numbers")
        if isinstance(it, str) and len(it) > MAX_ITEM_CHARS:
            raise ToolError(f"each item must be at most {MAX_ITEM_CHARS} characters")
        if isinstance(it, float) and not math.isfinite(it):
            raise ToolError("items must be finite")
    return list(raw)


def random_pick(args: dict) -> dict:
    op = args.get("op", "pick")
    if op not in ("pick", "shuffle", "dice"):
        raise ToolError("op must be one of: pick, shuffle, dice")
    rng, seeded = _rng(args.get("seed"))
    if op == "dice":
        m = _DICE_RE.match(str(args.get("dice", "1d6"))[:64].strip())
        if not m:
            raise ToolError("dice must look like 'd20', '2d6' or '3d8+2'")
        n, sides = int(m.group(1) or 1), int(m.group(2))
        mod = int(m.group(4) or 0) * (-1 if m.group(3) == "-" else 1)
        if not 1 <= n <= MAX_DICE or not 2 <= sides <= MAX_SIDES or abs(mod) > MAX_MODIFIER:
            raise ToolError(f"dice: 1 to {MAX_DICE} dice, 2 to {MAX_SIDES} sides")
        rolls = [rng.randint(1, sides) for _ in range(n)]
        return {"ok": True, "op": "dice", "dice": f"{n}d{sides}{mod:+d}" if mod else f"{n}d{sides}",
                "rolls": rolls, "modifier": mod, "total": sum(rolls) + mod, "seeded": seeded}
    items = _items(args.get("items"))
    if op == "shuffle":
        rng.shuffle(items)
        return {"ok": True, "op": "shuffle", "items": items, "seeded": seeded}
    count = _int(args.get("count", 1), "count", 1, MAX_PICK)
    replace = args.get("replacement", False)
    if not isinstance(replace, bool):
        raise ToolError("replacement must be true or false")
    if replace:
        picked = [rng.choice(items) for _ in range(count)]
    else:
        if count > len(items):
            raise ToolError(f"count ({count}) is larger than the number of items ({len(items)}); "
                            "set replacement=true to allow repeats")
        picked = rng.sample(items, count)
    return {"ok": True, "op": "pick", "picked": picked, "pool_size": len(items), "seeded": seeded}


# ---- registry glue --------------------------------------------------------------------------------------------

_IMPLS = {"world_clock": world_clock, "business_days": business_days, "countdown": countdown,
          "number_format": number_format, "random_pick": random_pick}

for _name in _IMPLS:
    policy_decl.declare(_name, policy_decl.ToolPolicy(
        policy="read_only", egress="local", domain="observe",
        runs_on="hub machine (pure computation, no network or files)"))


def _fn(name: str, description: str, properties: dict, required: list[str] | None = None) -> dict:
    return {"type": "function", "function": {"name": name, "description": description, "parameters": {
        "type": "object", "properties": properties, "required": required or []}}}


TOOL_DEFINITIONS = [
    _fn("world_clock",
        "Current time (or a given instant) in one or more named IANA time zones, with weekday, UTC offset and DST "
        "flag. Use this instead of guessing time-zone offsets.",
        {"zones": {"type": "array", "items": {"type": "string"}, "description": "IANA names, e.g. 'Asia/Tokyo'"},
         "at": {"type": "string", "description": "optional ISO 8601 instant; naive means UTC; default now"}},
        ["zones"]),
    _fn("business_days",
        "Business-day arithmetic. op=add: the date N business days after (negative = before) start. op=count: "
        "business days between start and end, inclusive. Weekends are skipped; pass any holidays as ISO dates "
        "(no holiday lookup is done).",
        {"op": {"type": "string", "enum": ["add", "count"]}, "start": {"type": "string", "description": "YYYY-MM-DD"},
         "days": {"type": "integer", "description": "for add"}, "end": {"type": "string", "description": "for count"},
         "holidays": {"type": "array", "items": {"type": "string"}, "description": "ISO dates to skip"},
         "weekend": {"type": "string", "enum": ["sat_sun", "fri_sat", "sun", "none"]}},
        ["op", "start"]),
    _fn("countdown",
        "Time until (or since) a date-time, in plain words, with DST-correct elapsed time and calendar-day count.",
        {"target": {"type": "string", "description": "ISO 8601 date or date-time; offset allowed"},
         "tz": {"type": "string", "description": "IANA zone used when target has no offset (default UTC)"}},
        ["target"]),
    _fn("number_format",
        "Format a number for display: decimal, currency, percent (value is a fraction), scientific, compact, "
        "ordinal or unit, in a fixed set of locales. Decimal-exact; pass big numbers as strings.",
        {"value": {"type": ["number", "string"]}, "style": {"type": "string", "enum": list(STYLES)},
         "locale": {"type": "string", "enum": sorted(LOCALES)}, "decimals": {"type": "integer"},
         "currency": {"type": "string", "enum": sorted(CURRENCIES)},
         "unit": {"type": "string", "enum": sorted(UNITS)}},
        ["value"]),
    _fn("random_pick",
        "Random choice. op=pick: choose count items from items (replacement optional); op=shuffle: shuffle items; "
        "op=dice: roll dice notation like '2d6+3'. Optional integer seed makes the result reproducible.",
        {"op": {"type": "string", "enum": ["pick", "shuffle", "dice"]},
         "items": {"type": "array", "items": {"type": ["string", "number"]}},
         "count": {"type": "integer"}, "replacement": {"type": "boolean"}, "dice": {"type": "string"},
         "seed": {"type": "integer"}}),
]

TIME_TOOL_NAMES = frozenset(_IMPLS)


def run(name: str, args: dict, origin_device_id: str | None = None) -> dict:
    fn = _IMPLS.get(name)
    if fn is None:
        return {"ok": False, "error": f"unknown tool '{name}'"}
    a = args if isinstance(args, dict) else {}
    try:
        return fn(a)
    except ToolError as e:
        return {"ok": False, "error": str(e)}
    except (OverflowError, InvalidOperation, ValueError, ArithmeticError) as e:
        return {"ok": False, "error": f"{name}: could not compute ({type(e).__name__})"}
