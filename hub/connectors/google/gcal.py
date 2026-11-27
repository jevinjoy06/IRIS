"""Google Calendar (primary calendar only): search, create, update, delete, respond, free time."""
from __future__ import annotations

import re
from datetime import date, datetime, timedelta, timezone
from typing import Any, Callable

from hub.connectors.google import util
from hub.connectors.google.account import GoogleAccount
from hub.connectors.google.errors import ToolInputError

EVENTS = "/calendars/primary/events"
_ID = re.compile(r"^[A-Za-z0-9_\-]{1,1024}$")   # Google event ids: base32hex, or ours
MAX_ATTENDEES = 20


def check_id(event_id: Any) -> str:
    if not isinstance(event_id, str) or not _ID.match(event_id):
        raise ToolInputError("'event_id' is required (take it from gcal_search_events).")
    return event_id


def normalize(ev: dict, tz=None) -> dict:
    start, all_day = util.parse_google_dt(ev.get("start"), tz)
    end, _ = util.parse_google_dt(ev.get("end"), tz)
    attendees = [{"email": a.get("email", ""), "name": a.get("displayName", ""), "status": a.get("responseStatus", ""),
                  "self": bool(a.get("self"))} for a in ev.get("attendees") or [] if not a.get("resource")]
    me = next((a for a in attendees if a["self"]), None)
    return {
        "id": ev.get("id", ""), "title": ev.get("summary") or "(no title)", "status": ev.get("status", ""),
        "start": start.isoformat() if start else None, "end": end.isoformat() if end else None, "all_day": all_day,
        "location": util.cap(ev.get("location") or "", 200) or None,
        "description": util.cap(ev.get("description") or "", 500) or None,
        "organizer": (ev.get("organizer") or {}).get("email"),
        "attendees": attendees[:MAX_ATTENDEES], "attendee_count": len(attendees),
        "my_response": me["status"] if me else None,
        "recurring": bool(ev.get("recurrence")), "recurring_instance": bool(ev.get("recurringEventId")),
        "link": ev.get("htmlLink"),
    }


def search(acct: GoogleAccount, *, query: str = "", time_min: datetime | None = None,
           time_max: datetime | None = None, max_results: int = 25) -> list[dict]:
    now = datetime.now(timezone.utc)
    t0 = time_min or now
    t1 = time_max or t0 + timedelta(days=7)
    params: dict[str, Any] = {"timeMin": util.iso_utc(t0), "timeMax": util.iso_utc(t1), "singleEvents": "true",
                              "orderBy": "startTime", "maxResults": min(250, max_results)}
    if query:
        params["q"] = query
    items = acct.paged("calendar", EVENTS, params=params, items_key="items", limit=max_results, capability="calendar_read")
    return [normalize(e) for e in items if e.get("status") != "cancelled"]


def get_event(acct: GoogleAccount, event_id: str) -> dict:
    return acct.request("calendar", "GET", f"{EVENTS}/{check_id(event_id)}", capability="calendar_read")


def _time_obj(value: Any, key: str, tz, tz_name: str | None) -> tuple[dict, datetime | date, bool]:
    parsed, all_day = util.parse_when(value, key, tz)
    if all_day:
        return {"date": parsed.isoformat()}, parsed, True
    obj = {"dateTime": parsed.isoformat()}
    if tz_name:
        obj["timeZone"] = tz_name
    return obj, parsed, False


def build_times(args: dict) -> tuple[dict, dict, datetime | date, datetime | date, bool]:
    tz_name = util.as_text(args, "timezone", max_len=64, single_line=True) or None
    tz = util.get_tz(tz_name)
    s_obj, s, s_all = _time_obj(args.get("start"), "start", tz, tz_name)
    if args.get("end"):
        e_obj, e, e_all = _time_obj(args.get("end"), "end", tz, tz_name)
        if s_all != e_all:
            raise ToolInputError("'start' and 'end' must both be dates (all-day) or both be date-times.")
    elif s_all:
        e = s + timedelta(days=1)
        e_obj, e_all = {"date": e.isoformat()}, True
    else:
        mins = util.clamp(args.get("duration_minutes"), 60, 5, 24 * 60)
        e = s + timedelta(minutes=mins)
        e_obj, e_all = {"dateTime": e.isoformat(), **({"timeZone": tz_name} if tz_name else {})}, False
    if not e > s:
        raise ToolInputError("The event must end after it starts.")
    return s_obj, e_obj, s, e, s_all


def event_fields(args: dict) -> dict:
    return {
        "summary": util.no_control(util.as_text(args, "title", max_len=300, single_line=True), "title"),
        "location": util.as_text(args, "location", max_len=300, single_line=True),
        "description": util.as_text(args, "description", max_len=8000),
    }


def create(acct: GoogleAccount, args: dict) -> dict:
    title = util.as_text(args, "title", required=True, max_len=300, single_line=True)
    s_obj, e_obj, *_ = build_times(args)
    guests = util.email_list(args.get("attendees"), "attendees", max_items=MAX_ATTENDEES)
    body: dict[str, Any] = {"summary": title, "start": s_obj, "end": e_obj}
    for k, v in event_fields(args).items():
        if v and k != "summary":
            body[k] = v
    if guests:
        body["attendees"] = [{"email": g} for g in guests]
    ev = acct.request("calendar", "POST", EVENTS, params={"sendUpdates": "all" if guests else "none"},
                      json_body=body, capability="calendar_write")
    return {"event": normalize(ev), "invited": guests}


def update(acct: GoogleAccount, args: dict) -> dict:
    eid = check_id(args.get("event_id"))
    cur = get_event(acct, eid)
    patch: dict[str, Any] = {}
    f = event_fields(args)
    for key, gkey in (("title", "summary"), ("location", "location"), ("description", "description")):
        if args.get(key) is not None and str(args.get(key)).strip() != "":
            patch[gkey] = f[gkey]
    if args.get("start") or args.get("end"):
        tz_name = util.as_text(args, "timezone", max_len=64, single_line=True) or None
        tz = util.get_tz(tz_name)
        old_s, _ = util.parse_google_dt(cur.get("start"), tz)
        old_e, _ = util.parse_google_dt(cur.get("end"), tz)
        was_all_day = bool((cur.get("start") or {}).get("date"))
        s_obj, s, s_all = (_time_obj(args["start"], "start", tz, tz_name) if args.get("start")
                           else (cur["start"], old_s, was_all_day))
        if args.get("end"):
            e_obj, e, e_all = _time_obj(args["end"], "end", tz, tz_name)
        elif args.get("start") and old_s and old_e:                  # moved the start: keep the duration
            delta = old_e - old_s
            if s_all:
                e = s + timedelta(days=max(1, delta.days))
                e_obj, e_all = {"date": e.isoformat()}, True
            else:
                e = s + delta
                e_obj, e_all = {"dateTime": e.isoformat(), **({"timeZone": tz_name} if tz_name else {})}, False
        else:
            e_obj, e, e_all = cur["end"], old_e, was_all_day
        if s_all != e_all:
            raise ToolInputError("'start' and 'end' must both be dates (all-day) or both be date-times.")
        if not e > s:
            raise ToolInputError("The event must end after it starts.")
        patch["start"], patch["end"] = s_obj, e_obj
    add = util.email_list(args.get("add_attendees"), "add_attendees", max_items=MAX_ATTENDEES)
    if add:
        have = {a.get("email", "").lower() for a in cur.get("attendees") or []}
        merged = list(cur.get("attendees") or []) + [{"email": a} for a in add if a.lower() not in have]
        patch["attendees"] = merged
    if not patch:
        raise ToolInputError("Nothing to change: give at least one of title, start, end, location, description, add_attendees.")
    notify = bool(add) or _truthy(args.get("notify_guests"))
    ev = acct.request("calendar", "PATCH", f"{EVENTS}/{eid}", params={"sendUpdates": "all" if notify else "none"},
                      json_body=patch, capability="calendar_write")
    return {"event": normalize(ev), "guests_notified": notify}


def refuse_series(ev: dict) -> None:
    if ev.get("recurrence"):
        raise ToolInputError("That is a recurring series. Deleting a whole series is not supported; "
                             "delete a single occurrence (use its instance id from gcal_search_events) instead.")


def delete(acct: GoogleAccount, args: dict) -> dict:
    eid = check_id(args.get("event_id"))
    ev = get_event(acct, eid)
    refuse_series(ev)
    notify = _truthy(args.get("notify_guests"))
    acct.request("calendar", "DELETE", f"{EVENTS}/{eid}", params={"sendUpdates": "all" if notify else "none"},
                 capability="calendar_write")
    return {"deleted": {"id": eid, "title": ev.get("summary") or "(no title)"}, "guests_notified": notify}


RESPONSES = {"accepted", "declined", "tentative"}


def respond(acct: GoogleAccount, args: dict) -> dict:
    eid = check_id(args.get("event_id"))
    resp = str(args.get("response") or "").strip().lower()
    if resp not in RESPONSES:
        raise ToolInputError("'response' must be accepted, declined or tentative.")
    ev = get_event(acct, eid)
    guests = list(ev.get("attendees") or [])
    mine = next((a for a in guests if a.get("self")), None)
    if mine is None:
        raise ToolInputError("You are not on this event's guest list, so there is nothing to respond to.")
    for a in guests:
        if a.get("self"):
            a["responseStatus"] = resp
            comment = util.as_text(args, "comment", max_len=500)
            if comment:
                a["comment"] = comment
    out = acct.request("calendar", "PATCH", f"{EVENTS}/{eid}", params={"sendUpdates": "all"},
                       json_body={"attendees": guests}, capability="calendar_write")
    return {"event": normalize(out), "response": resp}


def _truthy(v: Any) -> bool:
    return v is True or (isinstance(v, str) and v.strip().lower() in ("true", "yes", "1"))


# ------------------------------------------------------------------ free time
def busy_intervals(acct: GoogleAccount, t0: datetime, t1: datetime) -> list[tuple[datetime, datetime]]:
    params = {"timeMin": util.iso_utc(t0), "timeMax": util.iso_utc(t1), "singleEvents": "true",
              "orderBy": "startTime", "maxResults": 250}
    items = acct.paged("calendar", EVENTS, params=params, items_key="items", limit=500, capability="calendar_read")
    out = []
    for e in items:
        if e.get("status") == "cancelled" or e.get("transparency") == "transparent":
            continue
        me = next((a for a in e.get("attendees") or [] if a.get("self")), None)
        if me and me.get("responseStatus") == "declined":
            continue
        s, all_day = util.parse_google_dt(e.get("start"))
        en, _ = util.parse_google_dt(e.get("end"))
        if s and en:
            out.append((s, en))
    out.sort()
    return out


def find_free_time(acct: GoogleAccount, args: dict, *, now: Callable[[], datetime] | None = None) -> dict:
    minutes = util.clamp(args.get("duration_minutes"), 30, 5, 8 * 60)
    days = util.clamp(args.get("days"), 7, 1, 30)
    wanted = util.clamp(args.get("max_slots"), 5, 1, 20)
    tz_name = util.as_text(args, "timezone", max_len=64, single_line=True) or None
    tz = util.get_tz(tz_name)
    ws = util.clamp(args.get("day_start_hour"), 9, 0, 23)
    we = util.clamp(args.get("day_end_hour"), 17, 1, 24)
    if we <= ws:
        raise ToolInputError("'day_end_hour' must be after 'day_start_hour'.")
    t_now = (now or (lambda: datetime.now(timezone.utc)))().astimezone(tz)
    horizon = t_now + timedelta(days=days)
    busy = busy_intervals(acct, t_now, horizon)
    need = timedelta(minutes=minutes)
    slots: list[dict] = []
    day = t_now.date()
    while day <= horizon.date() and len(slots) < wanted:
        win_s = max(util.midnight(day, tz) + timedelta(hours=ws), t_now)
        win_e = min(util.midnight(day, tz) + timedelta(hours=we), horizon)
        if win_s >= win_e:
            day += timedelta(days=1)
            continue
        cursor = win_s
        for b_s, b_e in busy:
            if b_e <= cursor or b_s >= win_e:
                continue
            if b_s - cursor >= need:
                slots.append({"start": cursor.isoformat(), "end": (cursor + need).isoformat()})
            cursor = max(cursor, b_e)
            if len(slots) >= wanted:
                break
        if len(slots) < wanted and win_e - cursor >= need:
            slots.append({"start": cursor.isoformat(), "end": (cursor + need).isoformat()})
        day += timedelta(days=1)
    return {"duration_minutes": minutes, "slots": slots[:wanted], "timezone": tz_name or str(tz)}


def describe(ev: dict) -> str:
    """One-glance description of an existing raw event for approval cards."""
    n = normalize(ev)
    s = datetime.fromisoformat(n["start"]) if n["start"] else None
    e = datetime.fromisoformat(n["end"]) if n["end"] else None
    when = f"{util.human_when(s, n['all_day'])} to {util.human_when(e, n['all_day'])}"
    guests = [a["email"] for a in n["attendees"] if not a["self"]]
    bits = [f"Event: {util.oneline(n['title'])} ({when})"]
    if n["location"]:
        bits.append(f"Location: {util.oneline(n['location'])}")
    if guests:
        bits.append("Guests: " + util.oneline(", ".join(guests), 1000))
    if n["recurring_instance"]:
        bits.append("This is one occurrence of a recurring series.")
    return "\n".join(bits)
