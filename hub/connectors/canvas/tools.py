"""The four Canvas tools. All read-only: this module issues GET requests through ``client.CanvasClient`` and has no
code path that submits, posts, messages or changes anything. Teacher-authored text goes through ``text.to_text``.
Each function returns a plain dict (the registry cleans it, redacts secrets and marks it private/untrusted) or
raises ConnectorError (a fixed, user-safe message)."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from hub.connectors.base import ConnectorError
from hub.connectors.canvas import client as cc
from hub.connectors.canvas.client import query_pairs as q
from hub.connectors.canvas.text import short, to_text

MAX_COURSES = 30
MAX_SCAN = 15                # courses scanned for assignments / announcements per call
MAX_MODULE_ITEMS = 15
SYLLABUS_CHARS = 1500
ANNOUNCEMENT_CHARS = 600

_now = lambda: datetime.now(timezone.utc)  # noqa: E731 - tests replace it


class ArgError(ConnectorError):
    def __init__(self, message: str):
        super().__init__(message, code="bad_args")


def _client(*, grades: bool = False) -> cc.CanvasClient:
    """Credentials are read ONLY after the registry says the connector(s) are on: ``canvas`` always, and ``grades``
    too for grade reads (SA-W3 M4). Switching either off stops the token being read, on every code path."""
    from hub.connectors import egress
    from hub.connectors.registry import registry
    if not egress.connectors_enabled():
        raise ConnectorError("Connectors are switched off (kill switch).", code="disabled")
    off = registry.disabled_ids()
    for cid, label in (("canvas", "Canvas"), ("grades", "Canvas grades")):
        if (cid == "canvas" or grades) and cid in off:
            raise ConnectorError(f"{label} is switched off in Settings.", code="disabled")
    base, token = cc.load_credentials()
    return cc.CanvasClient(base, token)


def _int(args: dict, name: str, default: int, lo: int, hi: int) -> int:
    v = args.get(name)
    if v is None or v == "":
        return default
    if isinstance(v, bool) or not isinstance(v, (int, float)) or v != int(v):
        raise ArgError(f"{name} must be a whole number")
    return max(lo, min(int(v), hi))


def _choice(args: dict, name: str, allowed: tuple[str, ...], default: str) -> str:
    v = args.get(name)
    if v is None or v == "":
        return default
    if not isinstance(v, str) or v.strip().lower() not in allowed:
        raise ArgError(f"{name} must be one of: {', '.join(allowed)}")
    return v.strip().lower()


def _course_arg(args: dict) -> str | None:
    v = args.get("course")
    if v is None or v == "":
        return None
    if isinstance(v, bool) or not isinstance(v, (str, int)) or len(str(v)) > 100:
        raise ArgError("course must be a course id or part of a course name")
    return str(v).strip()


def _parse_dt(v: object) -> datetime | None:
    if not isinstance(v, str):
        return None
    try:
        d = datetime.fromisoformat(v.replace("Z", "+00:00"))
    except ValueError:
        return None
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def _num(v: object) -> float | int | None:
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    return round(v, 2) if isinstance(v, float) else v


def _cid(v: object) -> int | None:
    return v if isinstance(v, int) and not isinstance(v, bool) and v > 0 else None


async def _courses(c: cc.CanvasClient, *, extra: list | None = None) -> tuple[list[dict], bool]:
    items, trunc = await c.get_list("/api/v1/courses", q(**{"enrollment_state": "active", "state[]": "available"})
                                    + (extra or []), max_pages=2, max_items=MAX_COURSES)
    return [x for x in items if _cid(x.get("id"))], trunc


def _pick(courses: list[dict], wanted: str | None) -> list[dict]:
    if not wanted:
        return courses
    if wanted.isdigit():
        return [x for x in courses if str(x.get("id")) == wanted]
    w = wanted.lower()
    return [x for x in courses if w in str(x.get("name") or "").lower() or w in str(x.get("course_code") or "").lower()]


def _label(course: dict) -> str:
    return short(course.get("name") or course.get("course_code") or f"course {course.get('id')}", 120)


def _state(sub: object) -> tuple[str, bool]:
    """(submission state, submitted?) from a Canvas submission object; never exposes a score."""
    if not isinstance(sub, dict):
        return "unknown", False
    if sub.get("excused"):
        return "excused", False
    ws = sub.get("workflow_state")
    if ws in ("submitted", "graded", "pending_review"):
        return ("late " + ws) if sub.get("late") else ws, True
    if sub.get("missing"):
        return "missing", False
    return "not submitted", False


def _row(course: str, a: dict, state: tuple[str, bool] | None = None) -> dict:
    st, done = state if state else _state(a.get("submission"))
    return {"course": course, "name": short(a.get("name"), 160), "due_at": a.get("due_at") if _parse_dt(a.get("due_at")) else None,
            "points": _num(a.get("points_possible")), "state": st, "submitted": done}


# ------------------------------------------------------------------------------ tools
async def canvas_assignments(args: dict) -> dict:
    scope = _choice(args, "scope", ("upcoming", "missing", "both"), "both")
    days = _int(args, "days", 14, 1, 90)
    limit = _int(args, "limit", 25, 1, 50)
    want = _course_arg(args)
    c = _client()
    now = _now()
    courses, ctrunc = await _courses(c)
    courses = _pick(courses, want)
    if want and not courses:
        return {"ok": True, "as_of": now.isoformat(timespec="minutes"), "upcoming": [], "missing": [],
                "note": "no active course matches that name or id"}
    names = {x["id"]: _label(x) for x in courses}
    out: dict = {"ok": True, "as_of": now.isoformat(timespec="minutes"), "days": days}
    truncated = ctrunc or len(courses) > MAX_SCAN
    if scope in ("upcoming", "both"):
        horizon = now + timedelta(days=days)
        rows: list[dict] = []
        for course in courses[:MAX_SCAN]:
            if c.low_headroom:
                truncated = True
                break
            items, t = await c.get_list(f"/api/v1/courses/{course['id']}/assignments",
                                        q(bucket="upcoming", order_by="due_at", **{"include[]": "submission"}),
                                        max_pages=1, max_items=50)
            truncated = truncated or t
            for a in items:
                due = _parse_dt(a.get("due_at"))
                if due and now <= due <= horizon:
                    rows.append((due, _row(names[course["id"]], a)))   # type: ignore[arg-type]
        rows.sort(key=lambda r: r[0])        # type: ignore[index]
        out["upcoming"] = [r[1] for r in rows[:limit]]                  # type: ignore[index]
        truncated = truncated or len(rows) > limit
    if scope in ("missing", "both"):
        items, t = await c.get_list("/api/v1/users/self/missing_submissions", q(**{"include[]": "course"}),
                                    max_pages=2, max_items=100)
        truncated = truncated or t
        miss = []
        for a in items:
            cid = _cid(a.get("course_id"))
            if want and cid not in names:
                continue
            course_name = names.get(cid) or short((a.get("course") or {}).get("name") if isinstance(a.get("course"), dict) else "", 120)
            miss.append(_row(course_name or "?", a, ("missing", False)))
        out["missing"] = miss[:limit]
        truncated = truncated or len(miss) > limit
    if truncated:
        out["truncated"] = True
    return out


async def canvas_course(args: dict) -> dict:
    want = _course_arg(args)
    view = _choice(args, "view", ("list", "details", "modules"), "details" if want else "list")
    c = _client()
    courses, ctrunc = await _courses(c, extra=q(**{"include[]": "term"}))
    if view == "list":
        picked = _pick(courses, want)
        return {"ok": True, "courses": [{"id": x["id"], "name": _label(x), "code": short(x.get("course_code"), 40),
                                         "term": short((x.get("term") or {}).get("name") if isinstance(x.get("term"), dict) else "", 60)}
                                        for x in picked], **({"truncated": True} if ctrunc else {})}
    if not want:
        raise ArgError("course is required for details or modules")
    picked = _pick(courses, want)
    if not picked:
        return {"ok": True, "note": "no active course matches that name or id"}
    if len(picked) > 1:
        return {"ok": True, "note": "several courses match; be more specific",
                "matches": [{"id": x["id"], "name": _label(x)} for x in picked[:10]]}
    course = picked[0]
    if view == "details":
        d = await c.get(f"/api/v1/courses/{course['id']}", q(**{"include[]": ["syllabus_body", "term"]}))
        body = to_text(d.get("syllabus_body"), SYLLABUS_CHARS)
        return {"ok": True, "course": {"id": course["id"], "name": _label(d or course),
                                       "code": short(d.get("course_code"), 40),
                                       "term": short((d.get("term") or {}).get("name") if isinstance(d.get("term"), dict) else "", 60),
                                       "start_at": d.get("start_at") if _parse_dt(d.get("start_at")) else None,
                                       "end_at": d.get("end_at") if _parse_dt(d.get("end_at")) else None,
                                       "syllabus_summary": body or "(no syllabus text)"}}
    mods, trunc = await c.get_list(f"/api/v1/courses/{course['id']}/modules", q(**{"include[]": "items"}),
                                   max_pages=2, max_items=40)
    out = []
    for m in mods:
        items = m.get("items") if isinstance(m.get("items"), list) else []
        out.append({"name": short(m.get("name"), 120), "state": short(m.get("state"), 20),
                    "items": [{"title": short(i.get("title"), 120), "type": short(i.get("type"), 30)}
                              for i in items[:MAX_MODULE_ITEMS] if isinstance(i, dict)],
                    **({"more_items": len(items) - MAX_MODULE_ITEMS} if len(items) > MAX_MODULE_ITEMS else {})})
    return {"ok": True, "course": _label(course), "modules": out, **({"truncated": True} if trunc else {})}


async def canvas_announcements(args: dict) -> dict:
    days = _int(args, "days", 14, 1, 60)
    limit = _int(args, "limit", 10, 1, 25)
    want = _course_arg(args)
    c = _client()
    now = _now()
    courses, _ = await _courses(c)
    courses = _pick(courses, want)[:10]
    if not courses:
        return {"ok": True, "as_of": now.isoformat(timespec="minutes"), "announcements": [],
                "note": "no active course matches" if want else "no active courses"}
    names = {f"course_{x['id']}": _label(x) for x in courses}
    params = ([("context_codes[]", k) for k in names]
              + q(start_date=(now - timedelta(days=days)).date().isoformat(), end_date=now.date().isoformat(),
                  active_only="true"))
    items, trunc = await c.get_list("/api/v1/announcements", params, max_pages=2, max_items=100)
    rows = []
    for a in items:
        posted = _parse_dt(a.get("posted_at"))
        rows.append((posted or datetime.min.replace(tzinfo=timezone.utc), {
            "course": names.get(str(a.get("context_code")), "?"), "title": short(a.get("title"), 160),
            "posted_at": a.get("posted_at") if posted else None,
            "text": to_text(a.get("message"), ANNOUNCEMENT_CHARS)}))
    rows.sort(key=lambda r: r[0], reverse=True)
    out = {"ok": True, "as_of": now.isoformat(timespec="minutes"), "announcements": [r[1] for r in rows[:limit]]}
    if trunc or len(rows) > limit:
        out["truncated"] = True
    return out


async def grades_check(args: dict) -> dict:
    want = _course_arg(args)
    c = _client(grades=True)
    courses, ctrunc = await _courses(c)
    names = {x["id"]: _label(x) for x in _pick(courses, want)}
    enrolls, etrunc = await c.get_list("/api/v1/users/self/enrollments",
                                       q(**{"type[]": "StudentEnrollment", "state[]": "active"}),
                                       max_pages=2, max_items=100)
    rows = []
    for e in enrolls:
        cid = _cid(e.get("course_id"))
        if cid not in names:
            continue
        g = e.get("grades") if isinstance(e.get("grades"), dict) else {}
        score, grade = _num(g.get("current_score")), g.get("current_grade")
        rows.append({"course": names[cid], "current_grade": short(grade, 10) if grade else None, "current_score": score,
                     "available": score is not None or bool(grade)})
    out = {"ok": True, "sensitive": True, "grades": rows[:MAX_COURSES],
           "note": "Current overall grades only (summary). Private: do not repeat outside this conversation."}
    if ctrunc or etrunc:
        out["truncated"] = True
    if want and not rows:
        out["note"] = "no graded enrollment matches that course"
    return out


TOOLS = {"canvas_assignments": canvas_assignments, "canvas_course": canvas_course,
         "canvas_announcements": canvas_announcements, "grades_check": grades_check}
