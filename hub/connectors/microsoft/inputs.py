"""Input normalization shared by the approval card AND the executor.

The card (policy.summarize) and the code that talks to Graph both call these functions on the same
arguments, so what the user approved is exactly what gets sent: same recipients (after trimming,
lowercasing, de-duplicating), same subject, same body.
"""
from __future__ import annotations

import re
from datetime import date, datetime, timedelta, timezone
from typing import Any
from urllib.parse import quote
from zoneinfo import ZoneInfo

from hub import text_safety as _text_safety

MAX_BODY_BYTES = 64 * 1024            # outbound mail body hard cap
MAX_SUBJECT = 255
MAX_RECIPIENTS = 10          # per message across To+Cc+Bcc: a prompt-injected mass mailing needs more than one approval
MAX_FILE_WRITE_BYTES = 256 * 1024
MAX_TITLE = 255

_EMAIL = re.compile(r"^[^@\s<>,;\"()\[\]\\:]{1,64}@[A-Za-z0-9](?:[A-Za-z0-9.-]{0,251}[A-Za-z0-9])?\.[A-Za-z]{2,63}$")
_ID = re.compile(r"^[A-Za-z0-9_=\-+.!$:~]{1,512}$")
_BAD_NAME = re.compile(r'[\x00-\x1f"*:<>?|\\]')


class InputError(ValueError):
    """Bad tool input; the message goes back to the model."""


# control characters, zero-width/bidi marks and line/paragraph separators: never allowed to pose as layout
_HIDDEN = re.compile("[\x00-\x08\x0b-\x1f\x7f-\x9f​-‏ -‮⁠-⁩﻿]")
_BIDI = re.compile("[​-‏‪-‮⁠-⁩﻿]")


def clean_line(value: Any, limit: int = 300) -> str:
    """One display line from untrusted text (subjects, senders, titles, locations): newlines become spaces and
    control/bidi characters are removed, so it cannot fake extra lines or reorder the verified preview."""
    s = "" if value is None else str(value)
    s = re.sub("[\r\n\t  ]+", " ", s)
    s = _text_safety.strip(_HIDDEN.sub("", s))
    return s if len(s) <= limit else s[:limit] + "..."


def text(value: Any, name: str, *, required: bool = False, limit: int = 1000, multiline: bool = False) -> str:
    if value is None or value == "":
        if required:
            raise InputError(f"{name} is required")
        return ""
    if not isinstance(value, str):
        raise InputError(f"{name} must be text")
    s = value.replace("\r\n", "\n")
    if not multiline and ("\n" in s or "\r" in s):
        raise InputError(f"{name} must be a single line")
    s = _BIDI.sub("", s)                      # hidden/bidi marks never pass through
    if re.search("[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", s):
        raise InputError(f"{name} contains an invalid character")
    if len(s.encode("utf-8")) > limit:
        raise InputError(f"{name} is too long (max {limit} bytes)")
    return s.strip() if not multiline else s


def body_text(value: Any, name: str = "body", *, required: bool = False) -> str:
    if value is None or value == "":
        if required:
            raise InputError(f"{name} is required")
        return ""
    if not isinstance(value, str):
        raise InputError(f"{name} must be text")
    n = len(value.encode("utf-8"))
    if n > MAX_BODY_BYTES:
        raise InputError(f"{name} is {n} bytes; refused above {MAX_BODY_BYTES // 1024} KB. Shorten it.")
    return _BIDI.sub("", value).replace("\r\n", "\n")


def email(value: Any, name: str = "address") -> str:
    if not isinstance(value, str):
        raise InputError(f"{name} must be an email address")
    v = value.strip()
    m = re.fullmatch(r".*<([^<>]+)>\s*", v)          # accept "Name <a@b.c>" but only ever use the address
    if m:
        v = m.group(1).strip()
    if (len(v) > 254 or not v.isascii() or any(ord(c) < 33 or ord(c) == 127 for c in v)
            or _text_safety.has_invisible(v) or not _EMAIL.match(v)):
        raise InputError(f"{name} is not a valid email address: {str(value)[:60]!r}")
    return v.lower()


def emails(value: Any, name: str, *, required: bool = False) -> list[str]:
    if value is None or value == "" or value == []:
        if required:
            raise InputError(f"{name}: at least one recipient is required")
        return []
    items = re.split(r"[;,]", value) if isinstance(value, str) else value
    if not isinstance(items, (list, tuple)):
        raise InputError(f"{name} must be a list of email addresses")
    out: list[str] = []
    for it in items:
        if isinstance(it, str) and not it.strip():
            continue
        a = email(it, name)
        if a not in out:
            out.append(a)
    if len(out) > MAX_RECIPIENTS:
        raise InputError(f"{name}: too many recipients (max {MAX_RECIPIENTS})")
    if required and not out:
        raise InputError(f"{name}: at least one recipient is required")
    return out


def object_id(value: Any, name: str = "id") -> str:
    if not isinstance(value, str) or not _ID.match(value.strip()) or ".." in value:
        raise InputError(f"{name} is missing or not a valid Microsoft item id")
    return value.strip()


def idq(value: str) -> str:
    """Item id as one URL path segment."""
    return quote(value, safe="")


def drive_path(value: Any, name: str = "path", *, required: bool = True) -> str:
    if value is None or value == "":
        if required:
            raise InputError(f"{name} is required")
        return ""
    if not isinstance(value, str):
        raise InputError(f"{name} must be text")
    if _text_safety.has_invisible(value):
        raise InputError(f"{name} contains hidden or control characters")
    p = value.strip().replace("\\", "/").strip("/")
    if len(p) > 400:
        raise InputError(f"{name} is too long")
    for seg in p.split("/") if p else []:
        if seg in ("", ".", "..") or _BAD_NAME.search(seg) or seg.endswith(" ") or seg.endswith("."):
            raise InputError(f"{name} has an invalid segment {seg[:40]!r}")
    return p


def drive_path_url(p: str) -> str:
    return quote(p, safe="/")


_ALLOWED_FLOAT = 1e9


def clamp(value: Any, default: int, lo: int, hi: int) -> int:
    try:
        v = int(value)
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, v))


def tzname(value: Any) -> str:
    if value in (None, ""):
        return "UTC"
    if not isinstance(value, str):
        raise InputError("timezone must be an IANA name such as Europe/London")
    if value.upper() == "UTC":
        return "UTC"
    try:
        ZoneInfo(value)
    except Exception:  # noqa: BLE001 - unknown key / bad tzdata
        raise InputError(f"unknown timezone {value[:40]!r}; use an IANA name such as America/New_York") from None
    return value


def when(value: Any, name: str, tz: str = "UTC", *, all_day: bool = False) -> dict:
    """ISO 8601 -> Graph dateTimeTimeZone. An explicit offset/Z in the string wins over ``tz`` and is
    normalized to UTC."""
    if not isinstance(value, str) or not value.strip():
        raise InputError(f"{name} is required (ISO 8601, e.g. 2026-11-20T14:00:00)")
    v = value.strip()
    try:
        if len(v) == 10:
            d = date.fromisoformat(v)
            dt = datetime(d.year, d.month, d.day)
        else:
            dt = datetime.fromisoformat(v.replace("Z", "+00:00"))
    except ValueError:
        raise InputError(f"{name} is not a valid ISO 8601 date/time: {v[:40]!r}") from None
    if dt.tzinfo is not None:
        dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
        tz = "UTC"
    if all_day:
        dt = dt.replace(hour=0, minute=0, second=0, microsecond=0)
    return {"dateTime": dt.strftime("%Y-%m-%dT%H:%M:%S"), "timeZone": tz}


def utc_range(start: Any, end: Any, default_days: int, max_days: int = 90) -> tuple[str, str]:
    now = datetime.now(timezone.utc).replace(microsecond=0)
    s = when(start, "start") if start else {"dateTime": now.strftime("%Y-%m-%dT%H:%M:%S"), "timeZone": "UTC"}
    sd = datetime.fromisoformat(s["dateTime"])
    if end:
        e = when(end, "end")
        ed = datetime.fromisoformat(e["dateTime"])
    else:
        ed = sd + timedelta(days=default_days)
    if ed <= sd:
        raise InputError("end must be after start")
    if (ed - sd).days > max_days:
        raise InputError(f"range too large (max {max_days} days)")
    return sd.strftime("%Y-%m-%dT%H:%M:%SZ"), ed.strftime("%Y-%m-%dT%H:%M:%SZ")


# ------------------------------------------------------------------ the outbound message (card == wire)

def message(args: dict, *, need_to: bool = True, need_subject: bool = True, need_body: bool = True) -> dict:
    """Normalized outbound message: exactly what the card shows and what Graph receives."""
    m = {
        "to": emails(args.get("to"), "to", required=need_to),
        "cc": emails(args.get("cc"), "cc"),
        "bcc": emails(args.get("bcc"), "bcc"),
        "subject": text(args.get("subject"), "subject", required=need_subject, limit=MAX_SUBJECT),
        "body": body_text(args.get("body"), "body", required=need_body),
    }
    if len(m["to"]) + len(m["cc"]) + len(m["bcc"]) > MAX_RECIPIENTS:
        raise InputError(f"too many recipients (max {MAX_RECIPIENTS} in total across To, Cc and Bcc)")
    return m


def graph_recipients(addresses: list[str]) -> list[dict]:
    return [{"emailAddress": {"address": a}} for a in addresses]


def graph_message(m: dict) -> dict:
    return {"subject": m["subject"], "body": {"contentType": "Text", "content": m["body"]},
            "toRecipients": graph_recipients(m["to"]), "ccRecipients": graph_recipients(m["cc"]),
            "bccRecipients": graph_recipients(m["bcc"])}


_TAG = re.compile(r"<[^>]+>")
_STYLE = re.compile(r"(?is)<(script|style)\b.*?</\1\s*>")


def html_to_text(s: str) -> str:
    s = _STYLE.sub(" ", s)
    s = re.sub(r"(?i)<br\s*/?>|</p>|</div>|</tr>|</li>", "\n", s)
    s = _TAG.sub("", s)
    for a, b in (("&nbsp;", " "), ("&amp;", "&"), ("&lt;", "<"), ("&gt;", ">"), ("&quot;", '"'), ("&#39;", "'")):
        s = s.replace(a, b)
    return re.sub(r"\n{3,}", "\n\n", s).strip()
