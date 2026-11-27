"""Pure helpers (stdlib only): validation, time parsing, recipient handling. Safe to import anywhere."""
from __future__ import annotations

import re
from datetime import date, datetime, timedelta, timezone, tzinfo
from typing import Any

from hub.connectors.google.errors import ToolInputError

_EMAIL = re.compile(r"^[A-Za-z0-9._%+'\-]{1,64}@[A-Za-z0-9](?:[A-Za-z0-9\-]{0,61}[A-Za-z0-9])?(?:\.[A-Za-z0-9\-]{1,63})*\.[A-Za-z]{2,24}$")
_CTRL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


def clamp(value: Any, default: int, lo: int, hi: int) -> int:
    try:
        v = int(value)
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, v))


def as_text(args: dict, key: str, *, required: bool = False, max_len: int = 10_000, single_line: bool = False) -> str:
    v = args.get(key)
    if v is None or (isinstance(v, str) and not v.strip()):
        if required:
            raise ToolInputError(f"'{key}' is required.")
        return ""
    if not isinstance(v, str):
        raise ToolInputError(f"'{key}' must be text.")
    if single_line and re.search(r"[\r\n]", v):
        raise ToolInputError(f"'{key}' must be a single line.")
    if len(v) > max_len:
        raise ToolInputError(f"'{key}' is too long ({len(v)} characters; the limit is {max_len}).")
    return v


def email_list(value: Any, key: str, *, max_items: int) -> list[str]:
    """Validate and normalize addresses (plain addr@host only; no display names, no CR/LF)."""
    if value is None or value == "" or value == []:
        return []
    if isinstance(value, str):
        value = [p for p in re.split(r"[,;]\s*", value) if p.strip()]
    if not isinstance(value, list):
        raise ToolInputError(f"'{key}' must be a list of email addresses.")
    out: list[str] = []
    for item in value:
        if not isinstance(item, str):
            raise ToolInputError(f"'{key}' must contain only email addresses.")
        addr = item.strip()
        if not _EMAIL.match(addr):
            raise ToolInputError(f"'{addr[:80]}' is not a plain email address (use name@example.com, no display names).")
        if addr.lower() not in [o.lower() for o in out]:
            out.append(addr)
    if len(out) > max_items:
        raise ToolInputError(f"'{key}' has {len(out)} addresses; the limit is {max_items}.")
    return out


def no_control(text: str, key: str) -> str:
    if _CTRL.search(text):
        raise ToolInputError(f"'{key}' contains control characters.")
    return text


# ------------------------------------------------------------------ time
def local_tz() -> tzinfo:
    return datetime.now().astimezone().tzinfo or timezone.utc


def get_tz(name: str | None) -> tzinfo:
    if not name:
        return local_tz()
    try:
        from zoneinfo import ZoneInfo
        return ZoneInfo(name)
    except Exception as e:  # noqa: BLE001
        raise ToolInputError(f"'{name}' is not a known time zone (use e.g. America/New_York).") from e


def parse_when(value: Any, key: str, tz: tzinfo) -> tuple[datetime | date, bool]:
    """ISO 8601 'YYYY-MM-DD' (all-day) or 'YYYY-MM-DDTHH:MM[:SS][offset|Z]'. Naive times use ``tz``."""
    if not isinstance(value, str) or not value.strip():
        raise ToolInputError(f"'{key}' is required (ISO 8601, e.g. 2026-11-20T15:00:00 or 2026-11-20).")
    v = value.strip()
    try:
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", v):
            return date.fromisoformat(v), True
        dt = datetime.fromisoformat(v.replace("Z", "+00:00"))
    except ValueError as e:
        raise ToolInputError(f"'{key}' is not a valid ISO 8601 date/time: {v[:40]!r}.") from e
    return (dt if dt.tzinfo else dt.replace(tzinfo=tz)), False


def iso_utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def parse_google_dt(obj: dict | None, tz: tzinfo | None = None) -> tuple[datetime | None, bool]:
    if not obj:
        return None, False
    if obj.get("dateTime"):
        try:
            dt = datetime.fromisoformat(obj["dateTime"].replace("Z", "+00:00"))
        except ValueError:
            return None, False
        return (dt if dt.tzinfo else dt.replace(tzinfo=tz or local_tz())), False
    if obj.get("date"):
        try:
            d = date.fromisoformat(obj["date"])
        except ValueError:
            return None, True
        return datetime(d.year, d.month, d.day, tzinfo=tz or local_tz()), True
    return None, False


# ------------------------------------------------------------------ text shaping
def cap(text: str, n: int) -> str:
    text = text or ""
    return text if len(text) <= n else text[: n - 1].rstrip() + "…"


_BIDI = re.compile("[\u200b-\u200f\u202a-\u202e\u2066-\u2069\ufeff\u2028\u2029]")


def oneline(value: object, limit: int = 300) -> str:
    """Single-line, display-safe text: newlines/tabs/control and bidi characters become spaces."""
    t = _BIDI.sub("", str(value))
    t = re.sub(r"[\x00-\x1f\x7f]+", " ", t)
    return cap(re.sub(r" {2,}", " ", t).strip(), limit)


def block(value: object) -> str:
    """Multi-line display-safe text: keeps newlines, drops other control and bidi characters."""
    t = _BIDI.sub("", str(value)).replace("\r\n", "\n").replace("\r", "\n")
    return re.sub(r"[\x00-\x08\x0b-\x1f\x7f]", "", t)


def card(title: str, rows: list[tuple[str, str]], *, body_label: str | None = None, body: str | None = None) -> str:
    """Approval-card text: a headline, labelled rows, and the FULL body (never truncated here: oversized
    requests are refused upstream, so what the user reads is everything that will be sent)."""
    out = [title]
    out += [f"{k}: {oneline(v, 2000)}" for k, v in rows if v not in (None, "", [])]
    if body is not None:
        out.append(f"{body_label or 'Text'}:\n{block(body)}")
    return "\n".join(out)


def human_when(dt: datetime | None, all_day: bool = False) -> str:
    if dt is None:
        return "?"
    return dt.strftime("%a %d %b %Y") if all_day else dt.strftime("%a %d %b %Y %H:%M %Z").strip()


def midnight(d: date, tz: tzinfo) -> datetime:
    return datetime(d.year, d.month, d.day, tzinfo=tz)


def add_days(dt: datetime, n: int) -> datetime:
    return dt + timedelta(days=n)
