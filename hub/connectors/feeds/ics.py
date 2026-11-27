"""A small, defensive iCalendar (RFC 5545) reader.

Hand-written on purpose: no XML, no entity expansion, no code execution, hard limits everywhere. A feed is
third-party text, so every limit fails SAFE (skip the item / stop expanding) rather than raising.

Limits: input size, line length, events per feed, occurrences per rule, expansion steps, total occurrences.
Recurrence: DAILY / WEEKLY(BYDAY) / MONTHLY(BYMONTHDAY, BYDAY with optional ordinal) / YEARLY with INTERVAL, COUNT,
UNTIL, EXDATE and RECURRENCE-ID overrides. Finer frequencies (SECONDLY..HOURLY) are refused (a "recurrence bomb").
Time zones: TZID resolved with zoneinfo (+ a few Windows names); floating times and unknown zones use the caller's
default zone; recurrence is generated in local wall-clock time so DST shifts keep the same clock time.
"""
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone, tzinfo
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

MAX_BYTES = 1_000_000
MAX_LINE = 8192
MAX_EVENTS = 5000
MAX_OCCURRENCES_PER_RULE = 400
MAX_STEPS = 20_000
MAX_TOTAL = 500
MAX_TEXT = 4000

_WINDOWS_ZONES = {
    "eastern standard time": "America/New_York", "central standard time": "America/Chicago",
    "mountain standard time": "America/Denver", "pacific standard time": "America/Los_Angeles",
    "gmt standard time": "Europe/London", "w. europe standard time": "Europe/Berlin",
    "central europe standard time": "Europe/Budapest", "utc": "UTC", "greenwich standard time": "UTC",
    "india standard time": "Asia/Kolkata", "china standard time": "Asia/Shanghai",
    "tokyo standard time": "Asia/Tokyo", "aus eastern standard time": "Australia/Sydney",
}
_DAYS = ["MO", "TU", "WE", "TH", "FR", "SA", "SU"]
_FREQS = ("DAILY", "WEEKLY", "MONTHLY", "YEARLY")


@dataclass
class IcsEvent:
    uid: str
    summary: str = ""
    description: str = ""
    location: str = ""
    url: str = ""
    status: str = ""
    kind: str = "event"                      # event | todo
    start: datetime | None = None            # aware; all-day events start at local midnight
    end: datetime | None = None
    all_day: bool = False
    rrule: dict | None = None
    exdates: set = field(default_factory=set)
    recurrence_id: datetime | None = None


@dataclass
class Occurrence:
    event: IcsEvent
    start: datetime
    end: datetime


def default_tz() -> tzinfo:
    return datetime.now().astimezone().tzinfo or timezone.utc


def _unescape(v: str) -> str:
    out, i = [], 0
    while i < len(v):
        c = v[i]
        if c == "\\" and i + 1 < len(v):
            n = v[i + 1]
            out.append("\n" if n in "nN" else n)
            i += 2
        else:
            out.append(c)
            i += 1
    return "".join(out)


def _clean(text: str, limit: int = MAX_TEXT) -> str:
    text = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f  ‪-‮⁦-⁩​-‏﻿]",
                  "", text)
    return text[:limit]


def _split_line(line: str) -> tuple[str, dict, str] | None:
    in_q, colon = False, -1
    for i, ch in enumerate(line):
        if ch == '"':
            in_q = not in_q
        elif ch == ":" and not in_q:
            colon = i
            break
    if colon < 1:
        return None
    head, value = line[:colon], line[colon + 1:]
    parts, cur, q = [], [], False
    for ch in head:
        if ch == '"':
            q = not q
            cur.append(ch)
        elif ch == ";" and not q:
            parts.append("".join(cur))
            cur = []
        else:
            cur.append(ch)
    parts.append("".join(cur))
    params = {}
    for p in parts[1:]:
        k, _, v = p.partition("=")
        params[k.upper()] = v.strip('"')
    return parts[0].upper(), params, value


def _unfold(text: str) -> list[str]:
    lines: list[str] = []
    for raw in text.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        if raw[:1] in (" ", "\t") and lines:
            if len(lines[-1]) < MAX_LINE:
                lines[-1] += raw[1:]
        else:
            lines.append(raw)
    return [ln[:MAX_LINE] for ln in lines]


def _zone(name: str | None, fallback: tzinfo) -> tzinfo:
    if not name:
        return fallback
    key = name.strip().strip('"')
    try:
        return ZoneInfo(key)
    except (ZoneInfoNotFoundError, ValueError, OSError):
        alt = _WINDOWS_ZONES.get(key.lower())
        if alt:
            try:
                return ZoneInfo(alt)
            except (ZoneInfoNotFoundError, OSError):
                pass
    return fallback


def parse_dt(value: str, params: dict, fallback: tzinfo) -> tuple[datetime, bool] | None:
    """(aware datetime, all_day) or None when unparseable."""
    v = value.strip()
    try:
        if params.get("VALUE", "").upper() == "DATE" or re.fullmatch(r"\d{8}", v):
            d = datetime.strptime(v[:8], "%Y%m%d")
            return d.replace(tzinfo=fallback), True
        m = re.fullmatch(r"(\d{8}T\d{6})(Z?)", v)
        if not m:
            return None
        d = datetime.strptime(m.group(1), "%Y%m%dT%H%M%S")
        tz = timezone.utc if m.group(2) else _zone(params.get("TZID"), fallback)
        return d.replace(tzinfo=tz), False
    except ValueError:
        return None


def _duration(v: str) -> timedelta | None:
    m = re.fullmatch(r"([+-])?P(?:(\d+)W)?(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?)?", v.strip())
    if not m or not any(m.groups()[1:]):
        return None
    sign = -1 if m.group(1) == "-" else 1
    w, d, h, mi, s = (int(x or 0) for x in m.groups()[1:])
    return sign * timedelta(weeks=w, days=d, hours=h, minutes=mi, seconds=s)


def _parse_rrule(v: str) -> dict | None:
    rule: dict = {}
    for part in v.split(";")[:20]:
        k, _, val = part.partition("=")
        rule[k.upper()] = val.upper()
    if rule.get("FREQ") not in _FREQS:
        return None
    try:
        rule["INTERVAL"] = max(1, min(int(rule.get("INTERVAL", "1")), 1000))
        if "COUNT" in rule:
            rule["COUNT"] = max(0, min(int(rule["COUNT"]), 10_000_000))
    except ValueError:
        return None
    return rule


def parse_ics(text: str, tz: tzinfo | None = None) -> list[IcsEvent]:
    """Parse VEVENT/VTODO components. Never raises on hostile input; malformed items are skipped."""
    fb = tz or default_tz()
    if not isinstance(text, str):
        return []
    text = text[:MAX_BYTES]
    events: list[IcsEvent] = []
    cur: dict | None = None
    depth = 0
    for line in _unfold(text):
        if line.startswith("BEGIN:"):
            comp = line[6:].strip().upper()
            if comp in ("VEVENT", "VTODO") and cur is None:
                cur, depth = {"_kind": comp, "EXDATE": []}, 0
            elif cur is not None:
                depth += 1                          # VALARM etc: ignore its properties
            continue
        if line.startswith("END:"):
            comp = line[4:].strip().upper()
            if cur is not None and depth > 0:
                depth -= 1
            elif cur is not None and comp in ("VEVENT", "VTODO"):
                ev = _build(cur, fb)
                if ev is not None and len(events) < MAX_EVENTS:
                    events.append(ev)
                cur = None
            continue
        if cur is None or depth:
            continue
        sp = _split_line(line)
        if sp is None:
            continue
        name, params, value = sp
        if name == "EXDATE":
            cur["EXDATE"].append((value, params))
        elif name not in cur:
            cur[name] = (value, params)
    return events


def _build(c: dict, fb: tzinfo) -> IcsEvent | None:
    def val(k: str) -> str:
        return c[k][0] if k in c else ""

    kind = "todo" if c["_kind"] == "VTODO" else "event"
    key = "DUE" if kind == "todo" and "DTSTART" not in c else "DTSTART"
    if key not in c and kind == "todo":
        key = "DUE"
    if key not in c:
        return None
    parsed = parse_dt(c[key][0], c[key][1], fb)
    if parsed is None:
        return None
    start, all_day = parsed
    end = None
    if "DTEND" in c or ("DUE" in c and key != "DUE"):
        ek = "DTEND" if "DTEND" in c else "DUE"
        pe = parse_dt(c[ek][0], c[ek][1], fb)
        end = pe[0] if pe else None
    if end is None and "DURATION" in c:
        d = _duration(val("DURATION"))
        end = start + d if d else None
    if end is None:
        end = start + (timedelta(days=1) if all_day else timedelta(0))
    if end < start:
        end = start
    ev = IcsEvent(uid=_clean(val("UID"), 200) or "nouid-" + hashlib.sha1(f"{val('SUMMARY')}|{start}".encode()).hexdigest()[:12],
                  summary=_clean(_unescape(val("SUMMARY")), 300), description=_clean(_unescape(val("DESCRIPTION"))),
                  location=_clean(_unescape(val("LOCATION")), 300), url=_clean(val("URL"), 500),
                  status=_clean(val("STATUS").upper(), 20), kind=kind, start=start, end=end, all_day=all_day)
    if "RRULE" in c:
        ev.rrule = _parse_rrule(val("RRULE"))
    for raw, params in c["EXDATE"][:500]:
        for piece in raw.split(",")[:500]:
            p = parse_dt(piece, params, fb)
            if p:
                ev.exdates.add(p[0].astimezone(timezone.utc) if not p[1] else p[0].date())
    if "RECURRENCE-ID" in c:
        p = parse_dt(c["RECURRENCE-ID"][0], c["RECURRENCE-ID"][1], fb)
        ev.recurrence_id = p[0] if p else None
    return ev


# --------------------------------------------------------------------------- recurrence
def _add_months(y: int, m: int, k: int) -> tuple[int, int]:
    t = y * 12 + (m - 1) + k
    return t // 12, t % 12 + 1


def _nth_weekday(year: int, month: int, wd: int, n: int) -> date | None:
    if n > 0:
        first = date(year, month, 1)
        d = first + timedelta(days=(wd - first.weekday()) % 7 + 7 * (n - 1))
        return d if d.month == month else None
    nxt = date(*_add_months(year, month, 1), 1)
    last = nxt - timedelta(days=1)
    d = last - timedelta(days=(last.weekday() - wd) % 7 + 7 * (-n - 1))
    return d if d.month == month else None


def _byday(rule: dict) -> list[tuple[int, int]]:
    out = []
    for tok in rule.get("BYDAY", "").split(",")[:30]:
        m = re.fullmatch(r"([+-]?\d{1,2})?(MO|TU|WE|TH|FR|SA|SU)", tok.strip())
        if m:
            out.append((int(m.group(1)) if m.group(1) else 0, _DAYS.index(m.group(2))))
    return out


def _candidates(ev: IcsEvent, rule: dict, win_start: datetime, tz: tzinfo):
    """Yield wall-clock start datetimes (aware, in the event's zone) in order, WITHOUT applying COUNT/UNTIL."""
    base = ev.start
    ztz = base.tzinfo or tz
    t = base.timetz().replace(tzinfo=None)
    d0 = base.date()
    freq, iv = rule["FREQ"], rule["INTERVAL"]

    def at(d: date) -> datetime:
        return datetime.combine(d, t).replace(tzinfo=ztz)

    k0 = 0
    if "COUNT" not in rule:                              # jump close to the window when COUNT is not in play
        days = max(0, (win_start.astimezone(ztz).date() - d0).days)
        k0 = {"DAILY": days // iv, "WEEKLY": days // (7 * iv), "MONTHLY": days // (31 * iv),
              "YEARLY": days // (366 * iv)}[freq]
        k0 = max(0, k0 - 1)
    for k in range(k0, k0 + MAX_STEPS):
        if freq == "DAILY":
            yield at(d0 + timedelta(days=k * iv))
        elif freq == "WEEKLY":
            monday = d0 - timedelta(days=d0.weekday()) + timedelta(weeks=k * iv)
            days = sorted({wd for _n, wd in _byday(rule)}) or [d0.weekday()]
            for wd in days:
                d = monday + timedelta(days=wd)
                if d >= d0:
                    yield at(d)
        elif freq == "MONTHLY":
            y, m = _add_months(d0.year, d0.month, k * iv)
            found: list[date] = []
            bd = _byday(rule)
            if bd:
                for n, wd in bd:
                    if n:
                        x = _nth_weekday(y, m, wd, n)
                        if x:
                            found.append(x)
                    else:
                        found += [date(y, m, dd) for dd in range(1, 32)
                                  if _valid(y, m, dd) and date(y, m, dd).weekday() == wd]
            else:
                mds = [int(x) for x in rule.get("BYMONTHDAY", "").split(",") if x.strip().lstrip("-").isdigit()]
                for md in mds or [d0.day]:
                    if md < 0:
                        md = (date(*_add_months(y, m, 1), 1) - timedelta(days=1)).day + md + 1
                    if _valid(y, m, md):
                        found.append(date(y, m, md))
            for d in sorted(set(found)):
                if d >= d0:
                    yield at(d)
        else:  # YEARLY
            y = d0.year + k * iv
            if _valid(y, d0.month, d0.day):
                yield at(date(y, d0.month, d0.day))


def _valid(y: int, m: int, d: int) -> bool:
    try:
        date(y, m, d)
        return True
    except ValueError:
        return False


def _until(rule: dict, fb: tzinfo) -> datetime | None:
    u = rule.get("UNTIL")
    if not u:
        return None
    p = parse_dt(u, {}, fb)
    if not p:
        return None
    d, all_day = p
    return d + timedelta(days=1) if all_day else d


def expand(events: list[IcsEvent], win_start: datetime, win_end: datetime, tz: tzinfo | None = None,
           limit: int = MAX_TOTAL) -> tuple[list[Occurrence], bool]:
    """Occurrences overlapping [win_start, win_end), sorted. Second value: True when a limit cut the result."""
    tz = tz or default_tz()
    truncated = False
    out: list[Occurrence] = []
    overridden: set = {(e.uid, e.recurrence_id.astimezone(timezone.utc)) for e in events if e.recurrence_id}
    for ev in events:
        if ev.start is None or ev.status == "CANCELLED":
            continue
        dur = ev.end - ev.start
        if not ev.rrule or ev.recurrence_id:
            if ev.start < win_end and max(ev.end, ev.start + timedelta(seconds=1)) > win_start:
                out.append(Occurrence(ev, ev.start, ev.end))
            continue
        rule, n_total, n_emit = ev.rrule, 0, 0
        until = _until(rule, tz)
        count = rule.get("COUNT")
        for cand in _candidates(ev, rule, win_start, tz):
            if count is not None and n_total >= count:
                break
            if until is not None and cand >= until:
                break
            if cand >= win_end:
                break
            n_total += 1
            key = cand.date() if ev.all_day else cand.astimezone(timezone.utc)
            if key in ev.exdates or (ev.uid, cand.astimezone(timezone.utc)) in overridden:
                continue
            if cand + max(dur, timedelta(seconds=1)) > win_start:
                out.append(Occurrence(ev, cand, cand + dur))
                n_emit += 1
                if n_emit >= MAX_OCCURRENCES_PER_RULE:
                    truncated = True
                    break
        else:
            if n_total >= MAX_STEPS:
                truncated = True
    out.sort(key=lambda o: (o.start, o.event.summary))
    if len(out) > limit:
        out, truncated = out[:limit], True
    return out, truncated
