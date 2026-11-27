"""W6-04 life-admin store: habits, bookmarks, warranties and the parts bin.

Four tables in the hub DB (via ``memory._connect``), created by this module's own ``init_tables``. Every row carries
``owner`` and every query filters on it: the hub has one owner, and writes always stamp ``OWNER`` (a caller cannot name
another owner). The tables are listed in ``hub/privacy/inventory.py`` ``OWNER_TABLES`` so the Privacy wipe and export
cover them. Nothing here touches the network, the filesystem or a model; text is length-capped and stripped of control
and bidi characters before it is stored (it may have been copied from a web page).
"""
from __future__ import annotations

import re
import sqlite3
from datetime import date, datetime, timedelta

from hub import clock, memory, text_safety

OWNER = "owner"
TABLES = ("life_habit_log", "life_bookmarks", "life_warranties", "life_parts")
MAX_ROWS = 5000                  # per table
MAX_HABITS = 100

_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS life_habit_log (
        id INTEGER PRIMARY KEY AUTOINCREMENT, owner TEXT NOT NULL DEFAULT 'owner', habit TEXT NOT NULL,
        habit_key TEXT NOT NULL, day TEXT NOT NULL, amount REAL NOT NULL DEFAULT 1, note TEXT NOT NULL DEFAULT '',
        created REAL NOT NULL)""",
    "CREATE INDEX IF NOT EXISTS life_habit_idx ON life_habit_log (owner, habit_key, day)",
    """CREATE TABLE IF NOT EXISTS life_bookmarks (
        id INTEGER PRIMARY KEY AUTOINCREMENT, owner TEXT NOT NULL DEFAULT 'owner', url TEXT NOT NULL,
        title TEXT NOT NULL DEFAULT '', tags TEXT NOT NULL DEFAULT '', note TEXT NOT NULL DEFAULT '',
        created REAL NOT NULL, UNIQUE (owner, url))""",
    """CREATE TABLE IF NOT EXISTS life_warranties (
        id INTEGER PRIMARY KEY AUTOINCREMENT, owner TEXT NOT NULL DEFAULT 'owner', item TEXT NOT NULL,
        item_key TEXT NOT NULL, purchased TEXT, warranty_end TEXT, store TEXT NOT NULL DEFAULT '',
        price TEXT NOT NULL DEFAULT '', note TEXT NOT NULL DEFAULT '', created REAL NOT NULL,
        UNIQUE (owner, item_key))""",
    """CREATE TABLE IF NOT EXISTS life_parts (
        id INTEGER PRIMARY KEY AUTOINCREMENT, owner TEXT NOT NULL DEFAULT 'owner', name TEXT NOT NULL,
        name_key TEXT NOT NULL, qty INTEGER NOT NULL DEFAULT 0, package TEXT NOT NULL DEFAULT '',
        location TEXT NOT NULL DEFAULT '', note TEXT NOT NULL DEFAULT '', updated REAL NOT NULL,
        UNIQUE (owner, name_key))""",
)


class StoreError(ValueError):
    """Bad input or a cap; the message is shown to the model."""


def init_tables(conn: sqlite3.Connection) -> None:
    for ddl in _SCHEMA:
        conn.execute(ddl)


def _conn() -> sqlite3.Connection:
    c = memory._connect()
    init_tables(c)
    return c


def text(v: object, limit: int, what: str = "text", required: bool = False) -> str:
    """Clean, single-line, capped text (control and bidi characters removed)."""
    s = re.sub(r"[\x00-\x1f\x7f-\x9f  ]+", " ", text_safety.strip("" if v is None else str(v))).strip()
    s = " ".join(s.split())
    if required and not s:
        raise StoreError(f"{what} is required")
    return s[:limit]


def key(v: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", v.lower())


def today() -> date:
    return clock.get().local_now().date()


def parse_day(v: object, what: str = "date") -> date:
    try:
        return date.fromisoformat(str(v).strip()[:10])
    except ValueError:
        raise StoreError(f"{what} must be YYYY-MM-DD") from None


def _count(c: sqlite3.Connection, table: str) -> int:
    return c.execute(f"SELECT COUNT(*) FROM {table} WHERE owner=?", (OWNER,)).fetchone()[0]


# ---------------------------------------------------------------------------------------------- habits
def habit_log(habit: str, day: date | None = None, amount: float = 1.0, note: str = "") -> dict:
    name = text(habit, 60, "habit", required=True)
    d = day or today()
    if d > today() + timedelta(days=1) or d < today() - timedelta(days=366):
        raise StoreError("the date must be within the last year and not in the future")
    if not (0 < amount <= 100000):
        raise StoreError("amount must be a positive number")
    with _conn() as c:
        known = {r[0] for r in c.execute("SELECT DISTINCT habit_key FROM life_habit_log WHERE owner=?", (OWNER,))}
        hk = key(name) or name.lower()
        if hk not in known and len(known) >= MAX_HABITS:
            raise StoreError(f"at most {MAX_HABITS} habits")
        if _count(c, "life_habit_log") >= MAX_ROWS * 4:
            raise StoreError("the habit log is full")
        c.execute("INSERT INTO life_habit_log (owner, habit, habit_key, day, amount, note, created) "
                  "VALUES (?,?,?,?,?,?,?)", (OWNER, name, hk, d.isoformat(), amount,
                                             text(note, 200, "note"), clock.get().time()))
    return {"habit": name, "day": d.isoformat()}


def habit_undo(habit: str) -> dict | None:
    """Remove the most recent log entry of a habit."""
    name = text(habit, 60, "habit", required=True)
    with _conn() as c:
        r = c.execute("SELECT id, day, habit FROM life_habit_log WHERE owner=? AND habit_key=? "
                      "ORDER BY created DESC, id DESC LIMIT 1", (OWNER, key(name) or name.lower())).fetchone()
        if not r:
            return None
        c.execute("DELETE FROM life_habit_log WHERE id=? AND owner=?", (r["id"], OWNER))
    return {"habit": r["habit"], "day": r["day"]}


def streak(days: set[date], ref: date) -> int:
    """Consecutive days ending ``ref`` (or yesterday: today may not be done yet)."""
    d = ref if ref in days else ref - timedelta(days=1)
    n = 0
    while d in days:
        n += 1
        d -= timedelta(days=1)
    return n


def longest(days: set[date]) -> int:
    best = run = 0
    prev = None
    for d in sorted(days):
        run = run + 1 if prev is not None and d - prev == timedelta(days=1) else 1
        best = max(best, run)
        prev = d
    return best


def habit_status(habit: str | None = None, window: int = 30) -> list[dict]:
    ref = today()
    since = (ref - timedelta(days=window - 1)).isoformat()
    q, args = "SELECT habit, habit_key, day, amount FROM life_habit_log WHERE owner=?", [OWNER]
    if habit:
        name = text(habit, 60)
        q += " AND habit_key=?"
        args.append(key(name) or name.lower())
    with _conn() as c:
        rows = c.execute(q + " ORDER BY day", args).fetchall()
    by: dict[str, dict] = {}
    for r in rows:
        e = by.setdefault(r["habit_key"], {"habit": r["habit"], "days": set(), "window_days": set(),
                                           "total_window": 0.0, "week": 0.0, "all_time": 0, "last": ""})
        d = date.fromisoformat(r["day"])
        e["days"].add(d)
        e["all_time"] += 1
        e["habit"] = r["habit"]
        e["last"] = max(e["last"], r["day"])
        if r["day"] >= since:
            e["window_days"].add(d)
            e["total_window"] += r["amount"]
        if d > ref - timedelta(days=7):
            e["week"] += r["amount"]
    out = []
    for e in by.values():
        out.append({"habit": e["habit"], "current_streak_days": streak(e["days"], ref),
                    "longest_streak_days": longest(e["days"]), "days_done_in_window": len(e["window_days"]),
                    "window_days": window, "amount_in_window": round(e["total_window"], 2),
                    "amount_last_7_days": round(e["week"], 2), "times_logged_ever": e["all_time"],
                    "last_done": e["last"], "done_today": ref in e["days"]})
    return sorted(out, key=lambda x: x["habit"].lower())


# ---------------------------------------------------------------------------------------------- bookmarks
def bookmark_save(url: str, title: str, tags: list[str], note: str) -> dict:
    with _conn() as c:
        existing = c.execute("SELECT id FROM life_bookmarks WHERE owner=? AND url=?", (OWNER, url)).fetchone()
        if not existing and _count(c, "life_bookmarks") >= MAX_ROWS:
            raise StoreError("the bookmark list is full")
        tag_text = ",".join(tags)
        if existing:
            c.execute("UPDATE life_bookmarks SET title=CASE WHEN ?<>'' THEN ? ELSE title END, "
                      "tags=CASE WHEN ?<>'' THEN ? ELSE tags END, note=CASE WHEN ?<>'' THEN ? ELSE note END "
                      "WHERE id=? AND owner=?", (title, title, tag_text, tag_text, note, note, existing["id"], OWNER))
        else:
            c.execute("INSERT INTO life_bookmarks (owner, url, title, tags, note, created) VALUES (?,?,?,?,?,?)",
                      (OWNER, url, title, tag_text, note, clock.get().time()))
    return {"url": url, "title": title, "tags": tags, "updated": bool(existing)}


def bookmark_find(query: str = "", tag: str = "", limit: int = 10) -> tuple[list[dict], int]:
    terms = [t for t in query.lower().split() if t][:8]
    with _conn() as c:
        rows = c.execute("SELECT url, title, tags, note, created FROM life_bookmarks WHERE owner=? "
                         "ORDER BY created DESC", (OWNER,)).fetchall()
    hits = []
    for r in rows:
        hay = f"{r['title']} {r['url']} {r['tags']} {r['note']}".lower()
        tg = [t for t in r["tags"].split(",") if t]
        if tag and tag.lower() not in [t.lower() for t in tg]:
            continue
        if all(t in hay for t in terms):
            hits.append({"url": r["url"], "title": r["title"], "tags": tg, "note": r["note"],
                         "saved": datetime.fromtimestamp(r["created"]).strftime("%Y-%m-%d")})
    return hits[:limit], len(hits)


# ---------------------------------------------------------------------------------------------- warranties
def warranty_add(item: str, purchased: date | None, warranty_end: date | None, store: str, price: str,
                 note: str) -> dict:
    name = text(item, 100, "item", required=True)
    ik = key(name) or name.lower()
    with _conn() as c:
        ex = c.execute("SELECT id FROM life_warranties WHERE owner=? AND item_key=?", (OWNER, ik)).fetchone()
        if not ex and _count(c, "life_warranties") >= MAX_ROWS:
            raise StoreError("the warranty list is full")
        p = purchased.isoformat() if purchased else None
        e = warranty_end.isoformat() if warranty_end else None
        if ex:
            c.execute("UPDATE life_warranties SET item=?, purchased=?, warranty_end=?, store=?, price=?, note=? "
                      "WHERE id=? AND owner=?", (name, p, e, store, price, note, ex["id"], OWNER))
        else:
            c.execute("INSERT INTO life_warranties (owner, item, item_key, purchased, warranty_end, store, price, "
                      "note, created) VALUES (?,?,?,?,?,?,?,?,?)",
                      (OWNER, name, ik, p, e, store, price, note, clock.get().time()))
    return {"item": name, "purchased": p, "warranty_end": e, "updated": bool(ex)}


def warranty_list(query: str = "", within_days: int | None = None, include_expired: bool = False) -> list[dict]:
    ref = today()
    with _conn() as c:
        rows = c.execute("SELECT item, purchased, warranty_end, store, price, note FROM life_warranties "
                         "WHERE owner=? ORDER BY COALESCE(warranty_end,'9999-12-31'), item", (OWNER,)).fetchall()
    out = []
    for r in rows:
        left = (date.fromisoformat(r["warranty_end"]) - ref).days if r["warranty_end"] else None
        if query and query.lower() not in f"{r['item']} {r['store']} {r['note']}".lower():
            continue
        if left is not None and left < 0 and not include_expired:
            continue
        if within_days is not None and (left is None or left > within_days):
            continue
        status = "no end date" if left is None else ("expired" if left < 0 else "active")
        out.append({"item": r["item"], "purchased": r["purchased"], "warranty_end": r["warranty_end"],
                    "days_left": left, "status": status, "store": r["store"], "price": r["price"],
                    "note": r["note"]})
    return out


def add_months(d: date, months: int) -> date:
    m = d.month - 1 + months
    y, m = d.year + m // 12, m % 12 + 1
    last = [31, 29 if y % 4 == 0 and (y % 100 or y % 400 == 0) else 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31][m - 1]
    return date(y, m, min(d.day, last))


# ---------------------------------------------------------------------------------------------- parts bin
def part_row(r: sqlite3.Row) -> dict:
    return {"name": r["name"], "qty": r["qty"], "package": r["package"], "location": r["location"], "note": r["note"]}


def parts_find(query: str = "", limit: int = 25) -> tuple[list[dict], int]:
    terms = [t for t in query.lower().split() if t][:8]
    with _conn() as c:
        rows = c.execute("SELECT * FROM life_parts WHERE owner=? ORDER BY name", (OWNER,)).fetchall()
    hits = [part_row(r) for r in rows
            if all(t in f"{r['name']} {r['package']} {r['location']} {r['note']}".lower() for t in terms)]
    return hits[:limit], len(hits)


def parts_change(name: str, qty: int | None, delta: int | None, package: str | None, location: str | None,
                 note: str | None) -> dict:
    """Add a part (qty), or set/adjust a known one. ``delta`` is added to the stored quantity (never below zero)."""
    nm = text(name, 100, "name", required=True)
    nk = key(nm) or nm.lower()
    with _conn() as c:
        r = c.execute("SELECT * FROM life_parts WHERE owner=? AND name_key=?", (OWNER, nk)).fetchone()
        if r is None:
            if delta is not None and qty is None:
                raise StoreError(f"{nm} is not in the parts bin; add it with a quantity first")
            if _count(c, "life_parts") >= MAX_ROWS:
                raise StoreError("the parts bin is full")
            c.execute("INSERT INTO life_parts (owner, name, name_key, qty, package, location, note, updated) "
                      "VALUES (?,?,?,?,?,?,?,?)", (OWNER, nm, nk, qty or 0, package or "",
                                                   location or "", note or "", clock.get().time()))
            return {"name": nm, "qty": qty or 0, "created": True}
        new = r["qty"] if qty is None else qty
        if delta is not None:
            new = max(0, r["qty"] + delta)
        c.execute("UPDATE life_parts SET qty=?, package=?, location=?, note=?, updated=? WHERE id=? AND owner=?",
                  (new, r["package"] if package is None else package, r["location"] if location is None else location,
                   r["note"] if note is None else note, clock.get().time(), r["id"], OWNER))
    return {"name": r["name"], "qty": new, "was": r["qty"], "created": False}


def parts_remove(name: str) -> bool:
    nm = text(name, 100)
    with _conn() as c:
        cur = c.execute("DELETE FROM life_parts WHERE owner=? AND name_key=?", (OWNER, key(nm) or nm.lower()))
    return cur.rowcount > 0
