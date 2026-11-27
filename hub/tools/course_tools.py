"""NF-01 course tools: ``course_info``, ``course_add_syllabus``, ``course_save_syllabus``, ``course_dates_to_calendar``.

* Syllabi come from a file the owner hands over (inside the file sandbox) or pasted text. A URL is stored as a
  link only and never fetched here (a login-gated page is not scraped).
* ``course_add_syllabus`` only makes a DRAFT; ``course_save_syllabus`` (always asks) is the owner's review step.
* ``course_dates_to_calendar`` creates all-day Google Calendar events and always asks; its approval card lists every
  event (``summarize``). Egress: the first three tools are local; the calendar tool is cloud.
* Syllabus text is third-party-ish (it may carry pasted web text), so results are flagged untrusted, source 'file'.
"""
from __future__ import annotations

import logging
from datetime import date
from typing import Awaitable, Callable

from hub.study import courses, syllabus
from hub.tools.web_fetch import mark_untrusted

log = logging.getLogger("iris.courses")

_COURSE = {"type": "string", "description": "Course code or name, e.g. 'MATH 2414' or '2414'"}
TOOL_DEFINITIONS = [
    {"type": "function", "function": {
        "name": "course_info",
        "description": "Answer from the user's saved syllabus for a course: grading weights, late/drop policy, exam "
                       "dates, office hours, textbook, instructor contact. Each answer includes the quoted syllabus "
                       "line; quote it. With no field, returns everything saved.",
        "parameters": {"type": "object", "properties": {
            "course": _COURSE,
            "field": {"type": "string", "enum": list(courses.FIELDS), "description": "One field, or omit for all"},
        }, "required": ["course"]}}},
    {"type": "function", "function": {
        "name": "course_add_syllabus",
        "description": "Extract a course's grading, policies, exam dates, office hours and textbook from a syllabus "
                       "file the user gives (path in the file sandbox) or pasted text. Only makes a DRAFT: show it to "
                       "the user, then call course_save_syllabus when they approve. A url is stored as a link, never fetched.",
        "parameters": {"type": "object", "properties": {
            "course": _COURSE,
            "name": {"type": "string", "description": "Course title, if the user said it"},
            "path": {"type": "string", "description": "Syllabus file (.pdf/.docx/.txt/.md) in the file sandbox"},
            "text": {"type": "string", "description": "Pasted syllabus text (instead of path)"},
            "url": {"type": "string", "description": "Link to keep with the course (not fetched)"},
        }, "required": ["course"]}}},
    {"type": "function", "function": {
        "name": "course_save_syllabus",
        "description": "Save the reviewed syllabus draft for a course so course_info can answer from it. Asks the user.",
        "parameters": {"type": "object", "properties": {"course": _COURSE}, "required": ["course"]}}},
    {"type": "function", "function": {
        "name": "course_dates_to_calendar",
        "description": "Add a course's saved exam dates to Google Calendar as all-day events. Always asks the user "
                       "first with the full list of events.",
        "parameters": {"type": "object", "properties": {"course": _COURSE}, "required": ["course"]}}},
]
COURSE_TOOL_NAMES = frozenset(d["function"]["name"] for d in TOOL_DEFINITIONS)

CreateEvent = Callable[[dict], Awaitable[dict]]


async def _gcal_create(args: dict) -> dict:
    from hub.connectors.google import tools as gtools
    return await gtools.call("gcal_create_event", args)


CREATE_EVENT: CreateEvent = _gcal_create


def _course(a: dict) -> tuple[dict | None, dict | None]:
    raw = str(a.get("course") or "").strip()
    if not raw:
        return None, {"ok": False, "error": "which course?"}
    c = courses.find_course(raw)
    if c is None:
        known = ", ".join(x["code"] for x in courses.list_courses()) or "none yet"
        return None, {"ok": False, "error": f"no single course matches '{raw[:40]}' (known courses: {known})"}
    return c, None


def plan_events(course_id: int, code: str, today: date | None = None) -> tuple[list[dict], list[str]]:
    """Calendar events for the saved exam dates, plus the dates that could not be read."""
    events, skipped = [], []
    for f in courses.get_facts(course_id, "exam_dates"):
        d = syllabus.parse_date(f["value"], today)
        if d is None:
            skipped.append(f["value"])
            continue
        events.append({"title": f"{code}: {f['value']}"[:200], "start": d.isoformat()})
    return events, skipped


def summarize(args: dict) -> str:
    """Approval-card text: every event that will be created."""
    c, err = _course(args if isinstance(args, dict) else {})
    if err or c is None:
        return "add exam dates to the calendar (course not found)"
    events, skipped = plan_events(c["id"], c["code"])
    lines = [f"add {len(events)} all-day event(s) to Google Calendar for {c['code']}:"]
    lines += [f"  - {e['start']}  {e['title']}" for e in events]
    if skipped:
        lines.append("not added (no readable date): " + "; ".join(skipped))
    return "\n".join(lines)


async def _info(a: dict) -> dict:
    c, err = _course(a)
    if err or c is None:
        return err or {"ok": False, "error": "which course?"}
    field = a.get("field")
    if field is not None and field not in courses.FIELDS:
        return {"ok": False, "error": f"field must be one of {', '.join(courses.FIELDS)}"}
    facts = courses.get_facts(c["id"], field)
    if not facts:
        return {"ok": False, "error": f"nothing saved for {c['code']}" + (f" about {field}" if field else "")
                + "; add the syllabus with course_add_syllabus"}
    return mark_untrusted({"ok": True, "course": c["code"], "facts": facts}, source="file")


async def _add(a: dict) -> dict:
    raw = str(a.get("course") or "").strip()
    link = str(a.get("url") or "").strip() or None
    if link and not link.lower().startswith(("http://", "https://")):
        return {"ok": False, "error": "url must be an http(s) link"}
    c = courses.find_course(raw) if raw else None
    if c is None:
        made = courses.add_course(raw, str(a.get("name") or ""), link)
        if not made["ok"]:
            return made
        cid, code = made["id"], " ".join(raw.split())
    else:
        cid, code = c["id"], c["code"]
        if link:
            courses.add_course(code, syllabus_link=link)
    text, source = a.get("text"), "pasted text"
    if not (isinstance(text, str) and text.strip()):
        path = a.get("path")
        if not (isinstance(path, str) and path.strip()):
            return {"ok": True, "course": code, "facts": [],
                    "note": "course saved" + (" with the link only (not fetched)" if link else "")
                    + "; give a file path or pasted text to extract the syllabus"}
        try:
            text, source = syllabus.read_source(path), path
        except Exception as e:  # noqa: BLE001 - sandbox refusal, missing file, unreadable document
            return {"ok": False, "error": f"could not read the syllabus: {str(e)[:160]}"}
    facts = syllabus.extract(text)
    if not facts:
        return {"ok": False, "error": "found no grading, policy or date lines in that syllabus"}
    courses.save_draft(cid, facts, source)
    return mark_untrusted({"ok": True, "course": code, "draft": True, "facts": facts,
                           "next": "show these to the user; if they approve, call course_save_syllabus"}, source="file")


async def _save(a: dict) -> dict:
    c, err = _course(a)
    if err or c is None:
        return err or {"ok": False, "error": "which course?"}
    r = courses.accept_draft(c["id"])
    return {**r, "course": c["code"]}


async def _to_calendar(a: dict) -> dict:
    c, err = _course(a)
    if err or c is None:
        return err or {"ok": False, "error": "which course?"}
    events, skipped = plan_events(c["id"], c["code"])
    if not events:
        return {"ok": False, "error": f"no exam dates with a readable date saved for {c['code']}"}
    created, failed = [], []
    for ev in events:
        try:
            r = await CREATE_EVENT(ev)
        except Exception as e:  # noqa: BLE001
            r = {"ok": False, "error": type(e).__name__}
        (created if r.get("ok") else failed).append(ev["title"] if r.get("ok") else
                                                     {"title": ev["title"], "error": str(r.get("error"))[:120]})
    return {"ok": not failed, "created": created, "failed": failed, "skipped": skipped}


_HANDLERS = {"course_info": _info, "course_add_syllabus": _add, "course_save_syllabus": _save,
             "course_dates_to_calendar": _to_calendar}


async def run(name: str, args: dict, origin_device_id: str | None = None) -> dict:
    fn = _HANDLERS.get(name)
    if fn is None:
        return {"ok": False, "error": f"unknown tool: {name}"}
    return await fn(args if isinstance(args, dict) else {})
