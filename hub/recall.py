"""Local recall index (synthesis R6 P10a): "what did we decide about the lab report last week?" answered from SQLite FTS5.

Pure storage + query; the hooks that feed it (``memory.save_turn``, capture create, vault sync, forget/wipe) are P10b and the
tool/REST surface is P10c. Nothing here reaches the network or a model.

Rules this module enforces itself, so every caller gets them:
  * kinds are ``turn`` (user / assistant text ONLY, never raw tool output), ``capture``, ``note``, ``fact``;
  * an off-record session is never indexed (``index_turn(..., off_record=True)`` is a no-op that reports False);
  * every row stores a ``taint``: ``none`` | ``low`` | ``strict`` | ``file``. Notes and captures are always ``file``; a turn keeps
    the taint of the task that produced it; an unknown value is stored as ``strict`` (fail closed). ``source_for`` maps a
    row to the ``untrusted_source`` a tool result must carry so recalled text re-taints the task like any file read;
  * the query string is data: every token is quoted, so FTS5 operators (``NEAR``, ``-``, ``"``, ``*``, ``:``) are inert;
  * deletes are by exact ref / kind / time range, and ``wipe`` empties the index; ``memory_forget`` and the privacy
    center call these (P10b);
  * if FTS5 is not compiled into this Python (``fts5_available()`` is False) the same table is a plain table and ``search``
    does a capped LIKE scan; ``doctor_warning()`` says so.
"""
from __future__ import annotations

import logging
import re
import sqlite3
import time
from typing import Any, Iterable, Sequence

from hub import memory

log = logging.getLogger("iris.recall")

KINDS = ("turn", "capture", "note", "fact")
TAINTS = ("none", "low", "strict", "file")
MAX_ROW_CHARS = 2000              # a long note is split into chunks of at most this many characters
MAX_TEXT = 200_000                # per indexed item
MAX_QUERY = 200
LIMIT = 8
SNIPPET = 240
FALLBACK_SCAN = 2000              # rows examined by the LIKE fallback, newest first

_force_fallback = False           # tests flip this to exercise the no-FTS5 path

_SCHEMA_META = ("CREATE TABLE IF NOT EXISTS recall_meta (kind TEXT NOT NULL, ref TEXT NOT NULL, mtime REAL NOT NULL, "
                "rows INTEGER NOT NULL DEFAULT 0, PRIMARY KEY (kind, ref))")


# ---------------------------------------------------------------------------------------------------- setup

def fts5_available(conn: sqlite3.Connection | None = None) -> bool:
    """True when this sqlite3 can create an FTS5 table (checked in a throw-away in-memory database)."""
    if _force_fallback:
        return False
    try:
        c = sqlite3.connect(":memory:")
        try:
            c.execute("CREATE VIRTUAL TABLE t USING fts5(x)")
        finally:
            c.close()
        return True
    except sqlite3.Error:
        return False


def _is_fts(conn: sqlite3.Connection) -> bool:
    row = conn.execute("SELECT sql FROM sqlite_master WHERE name='recall_fts'").fetchone()
    return bool(row and row[0] and "fts5" in row[0].lower())


def init_tables(conn: sqlite3.Connection) -> None:
    if conn.execute("SELECT 1 FROM sqlite_master WHERE name='recall_fts'").fetchone() is None:
        if fts5_available():
            conn.execute("CREATE VIRTUAL TABLE recall_fts USING fts5("
                         "kind UNINDEXED, ref UNINDEXED, ts UNINDEXED, text, taint UNINDEXED, tokenize='unicode61')")
        else:
            conn.execute("CREATE TABLE recall_fts (kind TEXT, ref TEXT, ts REAL, text TEXT, taint TEXT)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_recall_ref ON recall_fts(kind, ref)")
    conn.execute(_SCHEMA_META)


def _conn() -> sqlite3.Connection:
    conn = memory._connect()
    init_tables(conn)
    return conn


def doctor_warning() -> str | None:
    """A line for ``python -m hub doctor`` when search is on the slow path, else None."""
    if fts5_available():
        return None
    return "SQLite FTS5 is not available in this Python: recall uses a slower LIKE scan (capped)."


# ---------------------------------------------------------------------------------------------------- indexing

def norm_taint(kind: str, taint: object) -> str:
    if kind in ("note", "capture"):
        return "file"
    return taint if isinstance(taint, str) and taint in TAINTS else "strict"


def source_for(kind: str, taint: object) -> str | None:
    """``untrusted_source`` a tool result for this hit must carry: file for notes/captures, else by stored taint
    (``low`` -> file = LOW taint, ``strict``/unknown -> private = STRICT, ``none`` -> None)."""
    t = norm_taint(kind, taint)
    if t in ("file", "low"):
        return "file"
    if t == "strict":
        return "private"
    return None


def _chunks(text: str) -> list[str]:
    text = text.strip()
    if len(text) <= MAX_ROW_CHARS:
        return [text]
    out, i = [], 0
    while i < len(text) and len(out) < MAX_TEXT // MAX_ROW_CHARS:
        j = min(i + MAX_ROW_CHARS, len(text))
        if j < len(text):
            k = text.rfind(" ", i + MAX_ROW_CHARS // 2, j)
            j = k if k > 0 else j
        out.append(text[i:j].strip())
        i = j
    return [c for c in out if c]


def _put(conn: sqlite3.Connection, kind: str, ref: str, ts: float, text: str, taint: str) -> int:
    conn.execute("DELETE FROM recall_fts WHERE kind=? AND ref=?", (kind, ref))
    parts = _chunks(text[:MAX_TEXT])
    for p in parts:
        conn.execute("INSERT INTO recall_fts(kind, ref, ts, text, taint) VALUES (?,?,?,?,?)", (kind, ref, float(ts), p, taint))
    return len(parts)


def index(kind: str, ref: object, text: object, *, ts: float | None = None, taint: object = "none",
          mtime: float | None = None, off_record: bool = False, role: str | None = None,
          conn: sqlite3.Connection | None = None) -> bool:
    """Index (or re-index) one item; returns whether anything was stored. Never raises for bad input: False.

    ``role`` is required for ``turn`` and must be ``user`` or ``assistant`` (tool output is never indexed)."""
    if kind not in KINDS or off_record:
        return False
    if kind == "turn" and role not in ("user", "assistant"):
        return False
    if not isinstance(text, str) or not text.strip() or ref is None or not str(ref):
        return False
    own = conn is None
    c = conn or _conn()
    try:
        if not own:
            init_tables(c)
        n = _put(c, kind, str(ref), time.time() if ts is None else ts, text, norm_taint(kind, taint))
        c.execute("INSERT OR REPLACE INTO recall_meta(kind, ref, mtime, rows) VALUES (?,?,?,?)",
                  (kind, str(ref), float(mtime if mtime is not None else (ts or time.time())), n))
        if own:
            c.commit()
        return n > 0
    except sqlite3.Error:
        log.warning("recall index failed for %s", kind, exc_info=True)
        return False
    finally:
        if own:
            c.close()


def index_turn(ref: object, role: str, text: object, *, ts: float | None = None, taint: object = "none",
               off_record: bool = False, conn: sqlite3.Connection | None = None) -> bool:
    return index("turn", ref, text, ts=ts, taint=taint, off_record=off_record, role=role, conn=conn)


def needs_reindex(kind: str, ref: object, mtime: float, conn: sqlite3.Connection | None = None) -> bool:
    """For the vault scan: True when ``ref`` is unknown or its mtime changed (a cheap check, no text read)."""
    own = conn is None
    c = conn or _conn()
    try:
        row = c.execute("SELECT mtime FROM recall_meta WHERE kind=? AND ref=?", (kind, str(ref))).fetchone()
        return row is None or abs(float(row[0]) - float(mtime)) > 1e-6
    finally:
        if own:
            c.close()


# ---------------------------------------------------------------------------------------------------- deletion

def delete_ref(kind: str, ref: object, conn: sqlite3.Connection | None = None) -> int:
    own = conn is None
    c = conn or _conn()
    try:
        n = c.execute("DELETE FROM recall_fts WHERE kind=? AND ref=?", (kind, str(ref))).rowcount
        c.execute("DELETE FROM recall_meta WHERE kind=? AND ref=?", (kind, str(ref)))
        if own:
            c.commit()
        return max(n, 0)
    finally:
        if own:
            c.close()


def delete_since(since: float, kinds: Sequence[str] | None = None, conn: sqlite3.Connection | None = None) -> int:
    """Remove rows indexed with ``ts >= since`` (the privacy centre's "forget the last N minutes")."""
    ks = [k for k in (kinds or KINDS) if k in KINDS]
    if not ks:
        return 0
    own = conn is None
    c = conn or _conn()
    try:
        q = ",".join("?" * len(ks))
        refs = c.execute(f"SELECT DISTINCT kind, ref FROM recall_fts WHERE kind IN ({q}) AND CAST(ts AS REAL) >= ?",
                         (*ks, float(since))).fetchall()
        n = c.execute(f"DELETE FROM recall_fts WHERE kind IN ({q}) AND CAST(ts AS REAL) >= ?", (*ks, float(since))).rowcount
        for k, r in refs:
            c.execute("DELETE FROM recall_meta WHERE kind=? AND ref=?", (k, r))
        if own:
            c.commit()
        return max(n, 0)
    finally:
        if own:
            c.close()


def wipe(conn: sqlite3.Connection | None = None) -> int:
    """Empty the whole index (privacy wipe). Returns the number of rows removed."""
    own = conn is None
    c = conn or _conn()
    try:
        n = c.execute("SELECT COUNT(*) FROM recall_fts").fetchone()[0]
        c.execute("DELETE FROM recall_fts")
        c.execute("DELETE FROM recall_meta")
        if own:
            c.commit()
        return int(n)
    finally:
        if own:
            c.close()


# ---------------------------------------------------------------------------------------------------- query

_TOKEN_RE = re.compile(r"\w+", re.UNICODE)


def _tokens(query: object) -> list[str]:
    if not isinstance(query, str):
        return []
    return _TOKEN_RE.findall(query[:MAX_QUERY].casefold())[:12]


def _snippet(text: str, toks: Sequence[str]) -> str:
    low = text.casefold()
    pos = min((p for p in (low.find(t) for t in toks) if p >= 0), default=0)
    start = max(0, pos - SNIPPET // 3)
    s = text[start:start + SNIPPET].replace("\n", " ").strip()
    return ("…" if start else "") + s


def search(query: object, *, kind: str | None = None, since: float | None = None, limit: int = LIMIT,
           conn: sqlite3.Connection | None = None) -> list[dict]:
    """BM25-ranked hits ``{kind, ref, ts, snippet, taint, untrusted_source}``, at most ``limit`` (max 8) rows.

    All query tokens must appear; if that finds nothing, any token may match. A blank query returns []."""
    toks = _tokens(query)
    if not toks or (kind is not None and kind not in KINDS):
        return []
    limit = max(1, min(int(limit or LIMIT), LIMIT))
    own = conn is None
    c = conn or _conn()
    try:
        fts = _is_fts(c)
        for joiner in (" AND ", " OR "):
            rows = _run(c, fts, toks, joiner, kind, since, limit)
            if rows or len(toks) == 1:
                break
        return [{"kind": r[0], "ref": r[1], "ts": float(r[2]), "snippet": _snippet(r[3], toks), "taint": norm_taint(r[0], r[4]),
                 "untrusted_source": source_for(r[0], r[4])} for r in rows]
    except sqlite3.Error:
        log.warning("recall search failed", exc_info=True)
        return []
    finally:
        if own:
            c.close()


def _run(c: sqlite3.Connection, fts: bool, toks: list[str], joiner: str, kind: str | None, since: float | None,
         limit: int) -> list[Any]:
    where, args = [], []
    if kind:
        where.append("kind = ?")
        args.append(kind)
    if since is not None:
        where.append("CAST(ts AS REAL) >= ?")
        args.append(float(since))
    if fts:
        match = joiner.join('"' + t.replace('"', '""') + '"' for t in toks)
        sql = ("SELECT kind, ref, ts, text, taint FROM recall_fts WHERE recall_fts MATCH ?"
               + "".join(" AND " + w for w in where) + " ORDER BY bm25(recall_fts) LIMIT ?")
        return c.execute(sql, (match, *args, limit)).fetchall()
    like = joiner.join("lower(text) LIKE ? ESCAPE '\\'" for _ in toks)
    pats = ["%" + t.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%" for t in toks]
    sql = (f"SELECT kind, ref, ts, text, taint FROM (SELECT * FROM recall_fts"
           + (" WHERE " + " AND ".join(where) if where else "") + f" ORDER BY ts DESC LIMIT {FALLBACK_SCAN}) "
           f"WHERE {like} ORDER BY ts DESC LIMIT ?")
    return c.execute(sql, (*args, *pats, limit)).fetchall()


def stats(conn: sqlite3.Connection | None = None) -> dict:
    own = conn is None
    c = conn or _conn()
    try:
        out: dict[str, Any] = {"fts5": _is_fts(c), "rows": {}}
        for k, n in c.execute("SELECT kind, COUNT(*) FROM recall_fts GROUP BY kind"):
            out["rows"][k] = n
        return out
    finally:
        if own:
            c.close()
