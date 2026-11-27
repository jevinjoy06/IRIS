"""NF-01 course store: ``courses`` and ``course_facts`` (every fact keeps the quoted syllabus line it came from).

Extracted facts land as status ``draft`` and only become visible to ``course_info`` once the owner accepts them
(``accept_draft``). Instructor names/contacts are stored exactly as written in the syllabus; nothing is looked up.
Uses the hub DB through ``memory._connect`` (tests point that at a temp DB).
"""
from __future__ import annotations

import re
import sqlite3
import time

from hub import memory

FIELDS = ("grading_weights", "late_policy", "drop_policy", "exam_dates", "office_hours", "textbook",
          "instructor_contact")

_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS courses (
        id INTEGER PRIMARY KEY AUTOINCREMENT, key TEXT NOT NULL UNIQUE, code TEXT NOT NULL,
        name TEXT NOT NULL DEFAULT '', syllabus_link TEXT, created REAL NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS course_facts (
        id INTEGER PRIMARY KEY AUTOINCREMENT, course_id INTEGER NOT NULL, field TEXT NOT NULL,
        value TEXT NOT NULL, span TEXT NOT NULL, source TEXT NOT NULL DEFAULT '',
        status TEXT NOT NULL DEFAULT 'draft', created REAL NOT NULL)""",
)


def init_tables(conn: sqlite3.Connection) -> None:
    for ddl in _SCHEMA:
        conn.execute(ddl)


def _conn() -> sqlite3.Connection:
    c = memory._connect()
    init_tables(c)
    return c


def _key(text: str) -> str:
    return re.sub(r"[^a-z0-9]", "", str(text).lower())


def add_course(code: str, name: str = "", syllabus_link: str | None = None) -> dict:
    code = " ".join(str(code or "").split())[:40]
    key = _key(code)
    if not key:
        return {"ok": False, "error": "a course needs a code or name, e.g. 'MATH 2414'"}
    with _conn() as c:
        row = c.execute("SELECT id FROM courses WHERE key=?", (key,)).fetchone()
        if row:
            if syllabus_link:
                c.execute("UPDATE courses SET syllabus_link=? WHERE id=?", (syllabus_link[:500], row["id"]))
            return {"ok": True, "id": row["id"], "created": False}
        cur = c.execute("INSERT INTO courses (key, code, name, syllabus_link, created) VALUES (?,?,?,?,?)",
                        (key, code, " ".join(str(name or "").split())[:120],
                         (syllabus_link or "")[:500] or None, time.time()))
        return {"ok": True, "id": cur.lastrowid, "created": True}


def list_courses() -> list[dict]:
    with _conn() as c:
        return [dict(r) for r in c.execute("SELECT id, code, name, syllabus_link FROM courses ORDER BY code")]


def find_course(query: str) -> dict | None:
    """Exact key first, then a unique substring of the code/name ('2414' finds 'MATH 2414')."""
    q = _key(query)
    if not q:
        return None
    with _conn() as c:
        rows = [dict(r) for r in c.execute("SELECT * FROM courses")]
    for r in rows:
        if r["key"] == q:
            return r
    hits = [r for r in rows if q in r["key"] or q in _key(r["name"])]
    return hits[0] if len(hits) == 1 else None


def save_draft(course_id: int, facts: list[dict], source: str = "") -> int:
    """Replace any previous draft with ``facts`` (dicts with field/value/span). Returns how many were stored."""
    now = time.time()
    with _conn() as c:
        c.execute("DELETE FROM course_facts WHERE course_id=? AND status='draft'", (course_id,))
        for f in facts:
            c.execute("INSERT INTO course_facts (course_id, field, value, span, source, status, created) "
                      "VALUES (?,?,?,?,?,'draft',?)",
                      (course_id, f["field"], f["value"], f["span"], source[:300], now))
    return len(facts)


def get_facts(course_id: int, field: str | None = None, status: str = "accepted") -> list[dict]:
    sql = "SELECT field, value, span, source FROM course_facts WHERE course_id=? AND status=?"
    params: list = [course_id, status]
    if field:
        sql += " AND field=?"
        params.append(field)
    with _conn() as c:
        return [dict(r) for r in c.execute(sql + " ORDER BY id", params)]


def accept_draft(course_id: int) -> dict:
    with _conn() as c:
        n = c.execute("SELECT COUNT(*) AS n FROM course_facts WHERE course_id=? AND status='draft'",
                      (course_id,)).fetchone()["n"]
        if not n:
            return {"ok": False, "error": "no extracted syllabus draft to save for this course"}
        c.execute("DELETE FROM course_facts WHERE course_id=? AND status='accepted'", (course_id,))
        c.execute("UPDATE course_facts SET status='accepted' WHERE course_id=? AND status='draft'", (course_id,))
    return {"ok": True, "saved": n}


def discard_draft(course_id: int) -> int:
    with _conn() as c:
        return c.execute("DELETE FROM course_facts WHERE course_id=? AND status='draft'", (course_id,)).rowcount
