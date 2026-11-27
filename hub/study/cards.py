"""NF-04 flashcards: deck table, FSRS-4 scheduler (pure Python port, default weights), importers, review queue.

Cards enter only two ways:
* ``add_cards(..., origin="owner")``: material the owner wrote or handed over (``Q :: A`` lines, ``#card`` blocks,
  CSV). These are ``active`` at once.
* ``origin="ai"``: anything IRIS/the model generated. These are ALWAYS stored as ``draft`` and never quizzed until
  the owner approves them (``approve``). The origin cannot be overridden by the caller's data.
Time is passed in (epoch seconds) so tests need no clock. Storage: hub DB via ``memory._connect``.
"""
from __future__ import annotations

import csv
import io
import math
import sqlite3
import time

from hub import memory

MAX_FRONT = 1000
MAX_BACK = 4000
MAX_IMPORT = 2000
DAY = 86400.0
AGAIN_DELAY_S = 600.0     # a failed card comes back in the same session

# --------------------------------------------------------------------------- FSRS-4 (default parameters)
W = (0.4, 0.6, 2.4, 5.8, 4.93, 0.94, 0.86, 0.01, 1.49, 0.14, 0.94, 2.18, 0.05, 0.34, 1.26, 0.29, 2.61)
REQUEST_RETENTION = 0.9
AGAIN, HARD, GOOD, EASY = 1, 2, 3, 4
GRADES = {"again": AGAIN, "hard": HARD, "good": GOOD, "easy": EASY}


def _clamp_d(d: float) -> float:
    return min(10.0, max(1.0, d))


def init_difficulty(rating: int) -> float:
    return _clamp_d(W[4] - W[5] * (rating - 3))


def retrievability(elapsed_days: float, stability: float) -> float:
    return (1 + elapsed_days / (9 * stability)) ** -1


def next_difficulty(d: float, rating: int) -> float:
    nd = d - W[6] * (rating - 3)
    return _clamp_d(W[7] * init_difficulty(GOOD) + (1 - W[7]) * nd)


def next_recall_stability(d: float, s: float, r: float, rating: int) -> float:
    hard = W[15] if rating == HARD else 1.0
    easy = W[16] if rating == EASY else 1.0
    return s * (1 + math.exp(W[8]) * (11 - d) * s ** -W[9] * (math.exp(W[10] * (1 - r)) - 1) * hard * easy)


def next_forget_stability(d: float, s: float, r: float) -> float:
    return W[11] * d ** -W[12] * ((s + 1) ** W[13] - 1) * math.exp(W[14] * (1 - r))


def interval_days(stability: float) -> int:
    return max(1, round(stability * 9 * (1 / REQUEST_RETENTION - 1)))


def schedule(card: dict, rating: int, now: float) -> dict:
    """New scheduling fields (stability, difficulty, due, last_review, reps, lapses) after ``rating``."""
    if rating not in (AGAIN, HARD, GOOD, EASY):
        raise ValueError("rating must be 1-4")
    reps, lapses = card.get("reps", 0), card.get("lapses", 0)
    if not reps or not card.get("stability"):
        s, d = W[rating - 1], init_difficulty(rating)
    else:
        elapsed = max(0.0, (now - card["last_review"]) / DAY)
        r = retrievability(elapsed, card["stability"])
        d = next_difficulty(card["difficulty"], rating)
        if rating == AGAIN:
            s = min(card["stability"], next_forget_stability(d, card["stability"], r))
            lapses += 1
        else:
            s = next_recall_stability(card["difficulty"], card["stability"], r, rating)
    s = max(0.1, s)
    due = now + (AGAIN_DELAY_S if rating == AGAIN else interval_days(s) * DAY)
    return {"stability": s, "difficulty": d, "due": due, "last_review": now, "reps": reps + 1, "lapses": lapses}


# --------------------------------------------------------------------------- storage
_SCHEMA = """CREATE TABLE IF NOT EXISTS cards (
    id INTEGER PRIMARY KEY AUTOINCREMENT, deck TEXT NOT NULL, front TEXT NOT NULL, back TEXT NOT NULL,
    source TEXT NOT NULL DEFAULT '', status TEXT NOT NULL DEFAULT 'active', stability REAL NOT NULL DEFAULT 0,
    difficulty REAL NOT NULL DEFAULT 0, due REAL NOT NULL DEFAULT 0, last_review REAL NOT NULL DEFAULT 0,
    reps INTEGER NOT NULL DEFAULT 0, lapses INTEGER NOT NULL DEFAULT 0, created REAL NOT NULL,
    UNIQUE (deck, front))"""


def _conn() -> sqlite3.Connection:
    c = memory._connect()
    c.execute(_SCHEMA)
    return c


def _deck(name: object) -> str:
    return " ".join(str(name or "").split())[:60] or "default"


def _clean(s: object, limit: int) -> str:
    return "\n".join(line.rstrip() for line in str(s or "").strip().splitlines())[:limit].strip()


def add_cards(deck: object, pairs: list[tuple[str, str]], *, origin: str = "owner", source: str = "",
              now: float | None = None) -> dict:
    """Store ``(front, back)`` pairs. ``origin='ai'`` (or anything but 'owner') is forced to draft."""
    now = time.time() if now is None else now
    status = "active" if origin == "owner" else "draft"
    deck = _deck(deck)
    added = dupes = bad = 0
    with _conn() as c:
        for front, back in pairs[:MAX_IMPORT]:
            f, b = _clean(front, MAX_FRONT), _clean(back, MAX_BACK)
            if not f or not b:
                bad += 1
                continue
            cur = c.execute("INSERT OR IGNORE INTO cards (deck, front, back, source, status, due, created) "
                            "VALUES (?,?,?,?,?,?,?)", (deck, f, b, source[:200], status, now, now))
            if cur.rowcount:
                added += 1
            else:
                dupes += 1
    return {"ok": True, "deck": deck, "added": added, "duplicates": dupes, "skipped": bad, "status": status}


def parse_qa(text: str) -> list[tuple[str, str]]:
    """``Q :: A`` lines and ``#card`` blocks (first line = front, the rest until a blank line = back)."""
    out: list[tuple[str, str]] = []
    lines = str(text or "").splitlines()
    i = 0
    while i < len(lines):
        line = lines[i].strip()
        if line.lower().startswith("#card"):
            block: list[str] = []
            i += 1
            while i < len(lines) and lines[i].strip():
                block.append(lines[i].strip())
                i += 1
            if len(block) >= 2:
                out.append((block[0], "\n".join(block[1:])))
            continue
        if " :: " in line:
            q, a = line.split(" :: ", 1)
            if q.strip() and a.strip():
                out.append((q.strip(), a.strip()))
        i += 1
    return out


def parse_csv(text: str) -> list[tuple[str, str]]:
    """Two columns: front, back. A header row named front/question is skipped."""
    out: list[tuple[str, str]] = []
    for n, row in enumerate(csv.reader(io.StringIO(str(text or "")))):
        if len(row) < 2:
            continue
        if n == 0 and row[0].strip().lower() in ("front", "question", "q"):
            continue
        out.append((row[0], row[1]))
    return out


def parse_any(text: str, name: str = "") -> list[tuple[str, str]]:
    return parse_csv(text) if name.lower().endswith(".csv") else parse_qa(text)


def list_drafts(deck: str | None = None) -> list[dict]:
    sql, params = "SELECT id, deck, front, back, source FROM cards WHERE status='draft'", []
    if deck:
        sql, params = sql + " AND deck=?", [_deck(deck)]
    with _conn() as c:
        return [dict(r) for r in c.execute(sql + " ORDER BY id", params)]


def _set_drafts(ids: list, status: str | None) -> int:
    clean = [int(i) for i in ids if isinstance(i, int) and not isinstance(i, bool)]
    n = 0
    with _conn() as c:
        for i in clean:
            if status is None:
                n += c.execute("DELETE FROM cards WHERE id=? AND status='draft'", (i,)).rowcount
            else:
                n += c.execute("UPDATE cards SET status=? WHERE id=? AND status='draft'", (status, i)).rowcount
    return n


def approve(ids: list) -> int:
    """Owner review: draft -> active. Only drafts change; active cards are untouched."""
    return _set_drafts(ids, "active")


def reject(ids: list) -> int:
    return _set_drafts(ids, None)


def get(card_id: int) -> dict | None:
    with _conn() as c:
        r = c.execute("SELECT * FROM cards WHERE id=?", (card_id,)).fetchone()
    return dict(r) if r else None


def due_cards(deck: str | None, now: float, limit: int = 50, new_limit: int = 10) -> list[dict]:
    """Active cards: reviewed-and-due first (oldest due first), then up to ``new_limit`` never-seen cards."""
    where, params = "status='active'", []
    if deck:
        where, params = where + " AND deck=?", [_deck(deck)]
    with _conn() as c:
        rev = [dict(r) for r in c.execute(
            f"SELECT * FROM cards WHERE {where} AND reps>0 AND due<=? ORDER BY due LIMIT ?", params + [now, limit])]
        new = [dict(r) for r in c.execute(
            f"SELECT * FROM cards WHERE {where} AND reps=0 ORDER BY id LIMIT ?", params + [new_limit])]
    return (rev + new)[:limit]


def review(card_id: int, rating: int, now: float | None = None) -> dict:
    now = time.time() if now is None else now
    card = get(card_id)
    if card is None or card["status"] != "active":
        raise LookupError("no such active card")
    upd = schedule(card, rating, now)
    with _conn() as c:
        c.execute("UPDATE cards SET stability=?, difficulty=?, due=?, last_review=?, reps=?, lapses=? WHERE id=?",
                  (upd["stability"], upd["difficulty"], upd["due"], upd["last_review"], upd["reps"],
                   upd["lapses"], card_id))
    return upd


def deck_counts() -> list[dict]:
    with _conn() as c:
        return [dict(r) for r in c.execute(
            "SELECT deck, SUM(status='active') AS active, SUM(status='draft') AS drafts FROM cards "
            "GROUP BY deck ORDER BY deck")]

