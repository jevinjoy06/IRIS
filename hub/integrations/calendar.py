"""Calendar helpers: normalized, timezone-safe event dicts (read-only)."""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from typing import Callable

from hub.integrations.google import GoogleClient

Clock = Callable[[], datetime]


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _aware(dt: datetime) -> datetime:
    """Naive datetimes are treated as local time."""
    return dt if dt.tzinfo else dt.astimezone()


def _parse_dt(obj: dict | None) -> tuple[datetime | None, bool]:
    """Parse a Google start/end object -> (aware datetime, all_day)."""
    if not obj:
        return None, False
    if obj.get("dateTime"):
        raw = obj["dateTime"].replace("Z", "+00:00")
        try:
            return _aware(datetime.fromisoformat(raw)), False
        except ValueError:
            return None, False
    if obj.get("date"):
        try:
            d = date.fromisoformat(obj["date"])
        except ValueError:
            return None, True
        return datetime(d.year, d.month, d.day).astimezone(), True  # local midnight
    return None, False


def _meet_link(ev: dict) -> str | None:
    if ev.get("hangoutLink"):
        return ev["hangoutLink"]
    for ep in (ev.get("conferenceData") or {}).get("entryPoints") or []:
        if ep.get("entryPointType") == "video" and ep.get("uri"):
            return ep["uri"]
    return None


def normalize_event(ev: dict) -> dict | None:
    start, all_day = _parse_dt(ev.get("start"))
    end, _ = _parse_dt(ev.get("end"))
    if start is None:
        return None
    attendees = [a for a in (ev.get("attendees") or []) if not a.get("resource")]
    names = [a.get("displayName") or a.get("email") for a in attendees]
    return {
        "id": ev.get("id", ""),
        "title": ev.get("summary") or "(no title)",
        "start": start.isoformat(),
        "end": end.isoformat() if end else None,
        "location": ev.get("location"),
        "attendees": {"count": len(attendees), "names": [n for n in names if n][:10]},
        "meet_link": _meet_link(ev),
        "all_day": all_day,
    }


def _iso_utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _list(client: GoogleClient, t_min: datetime, t_max: datetime, max_results: int = 50) -> list[dict]:
    req = client.calendar().events().list(
        calendarId="primary",
        timeMin=_iso_utc(t_min),
        timeMax=_iso_utc(t_max),
        singleEvents=True,
        orderBy="startTime",
        maxResults=max_results,
    )
    data = client.execute(req)
    out = []
    for raw in data.get("items", []):
        if raw.get("status") == "cancelled":
            continue
        n = normalize_event(raw)
        if n:
            out.append(n)
    out.sort(key=lambda e: datetime.fromisoformat(e["start"]))
    return out


def upcoming_events(client: GoogleClient, hours: float = 24, *, now: Clock = _now) -> list[dict]:
    t0 = now()
    return _list(client, t0, t0 + timedelta(hours=hours))


def next_event(client: GoogleClient, *, now: Clock = _now, hours: float = 24 * 7) -> dict | None:
    t0 = now()
    for e in upcoming_events(client, hours, now=now):
        if not e["all_day"] and datetime.fromisoformat(e["start"]) >= t0:
            return e
    return None


def events_starting_within(client: GoogleClient, minutes: float = 15, *, now: Clock = _now) -> list[dict]:
    t0 = now()
    t1 = t0 + timedelta(minutes=minutes)
    return [
        e for e in _list(client, t0, t1)
        if not e["all_day"] and t0 <= datetime.fromisoformat(e["start"]) <= t1
    ]


def events_for_day(client: GoogleClient, day: datetime) -> list[dict]:
    """Events overlapping the local calendar day containing ``day``."""
    d = _aware(day)
    start = d.replace(hour=0, minute=0, second=0, microsecond=0)
    return _list(client, start, start + timedelta(days=1))
