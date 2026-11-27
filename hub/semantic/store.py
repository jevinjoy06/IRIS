"""Vector store for ME-01: derived data in the existing SQLite DB (additive, idempotent, versioned).

Tables (created by ``ensure_schema``; nothing existing is altered or rewritten):
  * ``sem_vectors(kind, ref_id, model, dim, vec BLOB float16, text_hash, updated_at)``  PRIMARY KEY (kind, ref_id, model)
  * ``sem_meta(key, value)``  holds ``schema_version``
  * triggers on ``facts`` / ``procedures``: a DELETE, or an UPDATE of the embedded text, removes that row's vectors, so a
    deleted or edited fact can never be recalled through a stale vector (privacy), whichever code path changed it. The
    backfill re-embeds edited rows later.

Embeddings are rebuildable: ``purge_other_models`` drops vectors of any other model id or dimension (a model swap rebuilds, it
never mixes spaces). Cosine is only computed over at most ``cap`` live candidate rows (past the cap: an importance / recency / stripe mix),
in chunks under a deadline. Each vector carries the hash of its source text, verified when written and when read.
"""
from __future__ import annotations

import hashlib
import logging
import math
import sqlite3
import struct
import time
from typing import Sequence

log = logging.getLogger("iris.semantic")

SCHEMA_VERSION = 1
KINDS = ("fact", "procedure")
MAX_SCAN_NUMPY = 20000     # candidate vectors scored per query when numpy is importable (20000 x 384 float16 = 15 MB)
MAX_SCAN_PURE = 600        # ... and in pure Python (documented cap: no O(all rows) per turn)
SCAN_CHUNK = 512           # rows scored between deadline checks
MIN_DIM, MAX_DIM = 1, 2048  # a model-declared embedding size outside this is refused

_DDL = (
    "CREATE TABLE IF NOT EXISTS sem_meta (key TEXT PRIMARY KEY, value TEXT)",
    "CREATE TABLE IF NOT EXISTS sem_vectors (kind TEXT NOT NULL, ref_id INTEGER NOT NULL, model TEXT NOT NULL, "
    "dim INTEGER NOT NULL, vec BLOB NOT NULL, text_hash TEXT NOT NULL, updated_at REAL NOT NULL, "
    "PRIMARY KEY (kind, ref_id, model))",
    "CREATE INDEX IF NOT EXISTS idx_sem_vectors_model ON sem_vectors(kind, model, dim)",
)
_TRIGGERS = (
    ("facts", "sem_facts_del", "AFTER DELETE ON facts",
     "DELETE FROM sem_vectors WHERE kind='fact' AND ref_id=OLD.id"),
    ("facts", "sem_facts_upd", "AFTER UPDATE OF content ON facts",
     "DELETE FROM sem_vectors WHERE kind='fact' AND ref_id=OLD.id"),
    ("procedures", "sem_proc_del", "AFTER DELETE ON procedures",
     "DELETE FROM sem_vectors WHERE kind='procedure' AND ref_id=OLD.id"),
    ("procedures", "sem_proc_upd", "AFTER UPDATE OF goal, keywords ON procedures",
     "DELETE FROM sem_vectors WHERE kind='procedure' AND ref_id=OLD.id"),
)


def _has(conn: sqlite3.Connection, typ: str, name: str) -> bool:
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type=? AND name=?", (typ, name)).fetchone() is not None


def ensure_schema(conn: sqlite3.Connection) -> None:
    """Create/upgrade the semantic tables. Idempotent; a no-op (read only) when already at SCHEMA_VERSION."""
    ok = _has(conn, "table", "sem_vectors") and _has(conn, "table", "sem_meta")
    if ok:
        row = conn.execute("SELECT value FROM sem_meta WHERE key='schema_version'").fetchone()
        ok = bool(row) and int(row[0]) >= SCHEMA_VERSION
        ok = ok and all(_has(conn, "trigger", t[1]) or not _has(conn, "table", t[0]) for t in _TRIGGERS)
    if ok:
        return
    for ddl in _DDL:
        conn.execute(ddl)
    for table, name, when, body in _TRIGGERS:
        if _has(conn, "table", table) and not _has(conn, "trigger", name):
            conn.execute(f"CREATE TRIGGER {name} {when} BEGIN {body}; END")
    conn.execute("INSERT INTO sem_meta(key, value) VALUES ('schema_version', ?) "
                 "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (str(SCHEMA_VERSION),))
    conn.commit()


def drop_semantic(conn: sqlite3.Connection) -> None:
    """Remove the semantic layer in ONE step: the triggers first, then the tables (never a table with live triggers)."""
    for _t, name, _w, _b in _TRIGGERS:
        conn.execute(f"DROP TRIGGER IF EXISTS {name}")
    conn.execute("DROP TABLE IF EXISTS sem_vectors")
    conn.execute("DROP TABLE IF EXISTS sem_meta")
    conn.commit()


def heal(conn: sqlite3.Connection) -> bool:
    """If our triggers survive but ``sem_vectors`` is gone (partial restore, manual cleanup) every facts DELETE / UPDATE
    would fail with "no such table". Recreate the table (and the rest) at once. One cheap query when all is well."""
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='trigger' AND name LIKE 'sem!_%' ESCAPE '!' AND NOT EXISTS "
        "(SELECT 1 FROM sqlite_master WHERE type='table' AND name='sem_vectors') LIMIT 1").fetchone()
    if row is None:
        return False
    ensure_schema(conn)
    return True


def text_hash(text: str) -> str:
    return hashlib.sha1(text.encode("utf-8", "replace")).hexdigest()[:16]


def encode(vec: Sequence[float]) -> bytes:
    return struct.pack(f"<{len(vec)}e", *vec)


def decode(blob: bytes) -> list[float]:
    return list(struct.unpack(f"<{len(blob) // 2}e", blob))


def finite_vector(vec: Sequence[float]) -> bool:
    """True when every component is a finite number that float16 can hold (no inf/NaN/overflow)."""
    return all(math.isfinite(x) and abs(x) <= 65504.0 for x in vec)


def current_text(conn: sqlite3.Connection, kind: str, ref_id: int) -> str | None:
    """The text the vector of (kind, ref_id) must have been made from (None = the row is gone). Mirrors ``pending``."""
    if kind == "fact":
        row = conn.execute("SELECT content FROM facts WHERE id=?", (int(ref_id),)).fetchone()
    elif kind == "procedure":
        row = conn.execute("SELECT goal || ' ' || COALESCE(keywords, '') FROM procedures WHERE id=?",
                           (int(ref_id),)).fetchone()
    else:
        return None
    return None if row is None else str(row[0])


def put(conn: sqlite3.Connection, kind: str, ref_id: int, model: str, vec: Sequence[float], text: str) -> bool:
    """Store a vector made from ``text``. Returns False (nothing stored) when the vector is not finite or when the row's
    text no longer hashes to ``text`` (it was edited while we were embedding): a vector for old text is never kept for
    new text. The insert opens the write transaction first, so no edit can slip in between the re-read and the commit."""
    if not MIN_DIM <= len(vec) <= MAX_DIM:
        raise ValueError(f"embedding size {len(vec)} outside {MIN_DIM}..{MAX_DIM}")
    if not finite_vector(vec):
        return False
    conn.execute(
        "INSERT INTO sem_vectors(kind, ref_id, model, dim, vec, text_hash, updated_at) VALUES (?,?,?,?,?,?,?) "
        "ON CONFLICT(kind, ref_id, model) DO UPDATE SET dim=excluded.dim, vec=excluded.vec, "
        "text_hash=excluded.text_hash, updated_at=excluded.updated_at",
        (kind, int(ref_id), model, len(vec), encode(vec), text_hash(text), time.time()))
    cur = current_text(conn, kind, ref_id)
    if cur is None or text_hash(cur) != text_hash(text):
        conn.execute("DELETE FROM sem_vectors WHERE kind=? AND ref_id=? AND model=?", (kind, int(ref_id), model))
        return False
    return True


def delete(conn: sqlite3.Connection, kind: str, ref_id: int) -> int:
    return conn.execute("DELETE FROM sem_vectors WHERE kind=? AND ref_id=?", (kind, int(ref_id))).rowcount


def purge_other_models(conn: sqlite3.Connection, model: str, dim: int) -> int:
    """Rebuild trigger: drop every vector not made by ``model`` at ``dim`` (they are derived data, never trusted)."""
    return conn.execute("DELETE FROM sem_vectors WHERE model != ? OR dim != ?", (model, int(dim))).rowcount


def purge_orphans(conn: sqlite3.Connection) -> int:
    """Remove vectors whose fact / procedure no longer exists (belt and braces beside the triggers)."""
    n = conn.execute("DELETE FROM sem_vectors WHERE kind='fact' AND ref_id NOT IN (SELECT id FROM facts)").rowcount
    if _has(conn, "table", "procedures"):
        n += conn.execute("DELETE FROM sem_vectors WHERE kind='procedure' "
                          "AND ref_id NOT IN (SELECT id FROM procedures)").rowcount
    return n


def counts(conn: sqlite3.Connection, model: str | None = None) -> dict[str, int]:
    q = "SELECT kind, COUNT(*) FROM sem_vectors" + (" WHERE model=?" if model else "") + " GROUP BY kind"
    return {k: n for k, n in conn.execute(q, (model,) if model else ())}


def pending(conn: sqlite3.Connection, kind: str, model: str, limit: int) -> list[tuple[int, str]]:
    """Up to ``limit`` (id, text) rows of ``kind`` with no vector for ``model`` yet, oldest id first (resumable by design:
    the progress IS the table). Archived facts are not searched, so they are not embedded."""
    if kind == "fact":
        sql = ("SELECT f.id, f.content FROM facts f WHERE f.tier != 'archive' AND NOT EXISTS "
               "(SELECT 1 FROM sem_vectors v WHERE v.kind='fact' AND v.ref_id=f.id AND v.model=?) ORDER BY f.id LIMIT ?")
    elif kind == "procedure":
        sql = ("SELECT p.id, p.goal || ' ' || COALESCE(p.keywords, '') FROM procedures p WHERE NOT EXISTS "
               "(SELECT 1 FROM sem_vectors v WHERE v.kind='procedure' AND v.ref_id=p.id AND v.model=?) "
               "ORDER BY p.id LIMIT ?")
    else:
        return []
    return [(int(r[0]), str(r[1])) for r in conn.execute(sql, (model, int(limit)))]


def pending_count(conn: sqlite3.Connection, model: str) -> int:
    total = 0
    for kind in KINDS:
        if kind == "procedure" and not _has(conn, "table", "procedures"):
            continue
        total += len(pending(conn, kind, model, 1_000_000))
    return total


_STRIPE = "((v.ref_id * 2654435761 + ?) % 1000003)"


def _candidates(conn: sqlite3.Connection, kind: str, model: str, dim: int, cap: int, now_iso: str):
    """At most ``cap`` ``(ref_id, vec, text_hash)`` live candidates. Up to ``cap`` rows: all of them. Past it the pick
    interleaves three orders so no single sort key can crowd a real fact out: importance (or success count), recency and a
    pseudo-random stripe (stable within a UTC day, rotating across days)."""
    salt = int(time.time() // 86400)
    if kind == "fact":
        frm = ("FROM sem_vectors v JOIN facts f ON f.id = v.ref_id WHERE v.kind='fact' AND v.model=? AND v.dim=? "
               "AND f.tier != 'archive' AND (f.expires_at IS NULL OR f.expires_at > ?)")
        args: tuple = (model, dim, now_iso)
        orders = ("f.importance DESC, f.id DESC", "f.id DESC", _STRIPE)
    else:
        frm = "FROM sem_vectors v JOIN procedures p ON p.id = v.ref_id WHERE v.kind='procedure' AND v.model=? AND v.dim=?"
        args = (model, dim)
        orders = ("p.success_count DESC, p.id DESC", "p.id DESC", _STRIPE)

    def ids(order: str, limit: int) -> list[int]:
        a = args + ((salt,) if "?" in order else ()) + (limit,)
        return [int(r[0]) for r in conn.execute(f"SELECT v.ref_id {frm} ORDER BY {order} LIMIT ?", a)]

    first = ids(orders[0], cap + 1)
    if len(first) <= cap:
        chosen = first                                           # everything fits: no sampling
    else:
        lists = [first[:cap], ids(orders[1], cap), ids(orders[2], cap)]
        chosen, seen = [], set()
        for pos in range(cap):
            for lst in lists:
                if pos < len(lst) and lst[pos] not in seen and len(chosen) < cap:
                    seen.add(lst[pos])
                    chosen.append(lst[pos])
            if len(chosen) >= cap:
                break
    rows: list = []
    for i in range(0, len(chosen), 500):
        part = chosen[i:i + 500]
        q = ("SELECT ref_id, vec, text_hash FROM sem_vectors WHERE kind=? AND model=? AND dim=? AND ref_id IN ("
             + ",".join("?" * len(part)) + ")")
        rows += conn.execute(q, (kind, model, dim, *part)).fetchall()
    return rows[:cap]


def _score_rows(rows: list, qvec: Sequence[float], dim: int, deadline: float | None):
    """``[(ref_id, cosine, text_hash)]`` for well-formed rows, scored in chunks that check ``deadline`` between chunks
    (so a slow machine stops instead of overrunning); malformed blobs (wrong length) are skipped."""
    try:
        import numpy as np
    except ImportError:
        np = None
    rows = [r for r in rows if len(r[1]) == dim * 2]
    out: list = []
    q = np.asarray(qvec, dtype="float32") if np is not None else None
    for start in range(0, len(rows), SCAN_CHUNK):
        if deadline is not None and time.monotonic() > deadline:
            break
        part = rows[start:start + SCAN_CHUNK]
        if np is not None:
            mat = np.frombuffer(b"".join(r[1] for r in part), dtype="<f2").reshape(len(part), dim).astype("float32")
            with np.errstate(all="ignore"):
                sims = mat @ q
            out += [(int(r[0]), float(sims[i]), r[2]) for i, r in enumerate(part)]
        else:
            for r in part:
                out.append((int(r[0]), sum(a * b for a, b in zip(decode(r[1]), qvec)), r[2]))
    return out


def topk(conn: sqlite3.Connection, kind: str, qvec: Sequence[float], model: str, *, limit: int, min_cosine: float,
         now_iso: str = "", cap: int | None = None, deadline: float | None = None) -> list[tuple[int, float]]:
    """Top ``limit`` (ref_id, cosine) at or above ``min_cosine`` over at most ``cap`` live candidates. Vectors are
    unit length, so cosine is a dot product. ``deadline`` is a ``time.monotonic()`` instant after which scoring stops.
    A candidate whose stored ``text_hash`` no longer matches the row's current text is dropped (and its stale vector
    deleted so the backfill re-embeds it): a vector for old text is never served for new text."""
    dim = len(qvec)
    if not MIN_DIM <= dim <= MAX_DIM or not finite_vector(qvec):
        return []
    try:
        import numpy as np
    except ImportError:
        np = None
    cap = cap or (MAX_SCAN_NUMPY if np is not None else MAX_SCAN_PURE)
    rows = _candidates(conn, kind, model, dim, cap, now_iso)
    scored = [(i, s, h) for i, s, h in _score_rows(rows, qvec, dim, deadline) if math.isfinite(s) and s >= min_cosine]
    scored.sort(key=lambda x: (-x[1], x[0]))
    out: list[tuple[int, float]] = []
    for ref, s, h in scored[:max(limit * 3, limit + 10)]:
        cur = current_text(conn, kind, ref)
        if cur is None or text_hash(cur) != h:
            try:
                conn.execute("DELETE FROM sem_vectors WHERE kind=? AND ref_id=? AND model=?", (kind, ref, model))
            except sqlite3.Error:
                pass                                              # best effort: it is still not served
            continue
        out.append((ref, s))
        if len(out) >= limit:
            break
    return out
