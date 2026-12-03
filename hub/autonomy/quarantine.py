"""Memory quarantine-on-write (R15, invariant I14).

A fact that originates from a tainted or low-trust source (web, file, email, calendar, MCP, tool output, voice,
a non-user initiator, a tainted goal/trigger episode) is NOT written to ``facts``. It lands in
``memory_quarantine`` with its source, taint and the vet result, and is never read by ``build_memory_context``
or any recall path. It leaves quarantine only by:

  * ``promote(id)``  - an authenticated admin/owner action -> ``memory.write_fact(source="user_confirmed")``
  * ``corroborate(content)`` - the owner independently states the same fact in a trusted turn
  * ``discard(id)`` / expiry (``QUARANTINE_DAYS``, 14) / the 200-row cap (oldest expire)

States: quarantined -> promoted | discarded | expired. A row's taint is write-once (never decreases).
Every status change writes an ``audit_log`` row. Tables are created lazily and by ``init_tables`` (additive).
"""
from __future__ import annotations

import contextvars
import json
import logging
import re
import sqlite3
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any

from hub import clock as hub_clock
from hub import memory
from hub import memory_quality as mq

log = logging.getLogger("iris.autonomy.quarantine")

QUARANTINE_DAYS = 14
MAX_ROWS = 200
MAX_CONTENT = mq.MAX_FACT_CHARS
LOW_TRUST_KINDS = frozenset({"email", "calendar", "web", "file", "mcp", "tool", "tool_output", "feed",
                             "voice", "voice_low", "system_metric", "clipboard", "private"})
STATUSES = ("quarantined", "promoted", "discarded", "expired")

# Set by a goal/trigger/schedule runner so memory writes inside an unattended episode are routed too.
episode: contextvars.ContextVar["WriteContext | None"] = contextvars.ContextVar("iris_memq_episode", default=None)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS memory_quarantine (
    id INTEGER PRIMARY KEY AUTOINCREMENT, content TEXT NOT NULL, proposed_tier TEXT, importance REAL,
    source_kind TEXT NOT NULL, source_ref TEXT, taint TEXT NOT NULL, reason TEXT NOT NULL, vet_json TEXT,
    created_at TEXT NOT NULL, expires_at TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('quarantined','promoted','discarded','expired')),
    decided_at TEXT, decided_by TEXT, promoted_fact_id INTEGER)"""


# Forgetting: a row that became a fact is a second copy of its text, so it goes when the fact goes. Pure SQL, so every
# delete path (forget, REST, forget-last, expiry, upkeep cascade, CLI purge) is covered.
_FORGET_TRIGGER = """
CREATE TRIGGER IF NOT EXISTS facts_quarantine_forget AFTER DELETE ON facts
BEGIN DELETE FROM memory_quarantine WHERE promoted_fact_id = OLD.id; END"""
# A digest quotes held items (ref "quarantine:<id>"): when the item goes, so does that digest's text.
_DIGEST_TRIGGER = """
CREATE TRIGGER IF NOT EXISTS memq_digest_forget AFTER DELETE ON memory_quarantine
BEGIN UPDATE digests SET text = '', sections_json = '{}'
      WHERE instr(sections_json, '"quarantine:' || OLD.id || '"') > 0; END"""
# A promoted fact is written right after its row is decided (a corroborating one before). A "linked" fact created later
# than this is another fact that reused the id (an older hub's wipe reset the ids and kept these rows).
_REUSED_AFTER_S = 60


def _has(conn: sqlite3.Connection, table: str) -> bool:
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone() is not None


def link_digests(conn: sqlite3.Connection) -> None:
    """Install the digest trigger once both tables exist (whichever is created second calls this)."""
    if _has(conn, "digests") and _has(conn, "memory_quarantine"):
        conn.execute(_DIGEST_TRIGGER)


def init_tables(conn: sqlite3.Connection) -> None:
    conn.execute(_SCHEMA)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_memq_status ON memory_quarantine(status, created_at)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_memq_fact ON memory_quarantine(promoted_fact_id)")
    if _has(conn, "facts"):
        conn.execute(_FORGET_TRIGGER)
    link_digests(conn)


def repair_links(conn: sqlite3.Connection, *, salvaged: bool = False) -> None:
    """Startup repair of rows an older hub left behind, run ONCE per database: drop rows whose fact is gone, or whose
    fact id now belongs to a newer fact. After a salvage a missing fact was lost, not forgotten, and the held text may be
    the only copy: keep it and only cut the link, so a reused id cannot claim it."""
    conn.execute("CREATE TABLE IF NOT EXISTS memory_repairs (name TEXT PRIMARY KEY, done_at TEXT NOT NULL)")
    missing = "promoted_fact_id IS NOT NULL AND promoted_fact_id NOT IN (SELECT id FROM facts)"
    if salvaged:
        conn.execute(f"UPDATE memory_quarantine SET promoted_fact_id = NULL WHERE {missing}")
    elif conn.execute("SELECT 1 FROM memory_repairs WHERE name = 'quarantine_links'").fetchone() is None:
        conn.execute(f"DELETE FROM memory_quarantine WHERE {missing}")
        conn.execute(
            "DELETE FROM memory_quarantine WHERE id IN (SELECT q.id FROM memory_quarantine q JOIN facts f "
            "ON f.id = q.promoted_fact_id WHERE julianday(f.created_at) - julianday(q.decided_at) > ?)",
            (_REUSED_AFTER_S / 86400.0,))
    conn.execute("INSERT OR IGNORE INTO memory_repairs (name, done_at) VALUES ('quarantine_links', ?)", (_iso(_now()),))


def held_texts(conn: sqlite3.Connection, table: str = "memory_quarantine") -> list[tuple[int, str]]:
    """``(id, content)`` of ``table`` (this one or ``facts``) read tolerantly: bad bytes are replaced and non-text rows
    skipped, so one damaged row cannot block a delete."""
    return [(r[0], bytes(r[1]).decode("utf-8", "replace")) for r in conn.execute(
        f"SELECT id, CAST(content AS BLOB) FROM {table} WHERE typeof(content) = 'text'")]


def _copy_key(text: str) -> str:
    """Same statement, for DELETION: case, spacing and trailing sentence punctuation only ("C" is not "C++")."""
    return " ".join(text.split()).casefold().rstrip(" .,;:!?…")


def _link_key(text: str) -> str:
    """Same statement, for LINKING a held row to a fact (a link means the row is deleted with the fact): as
    ``_copy_key`` but also ignoring punctuation between words and a leading "the". Symbols and decimals are kept."""
    t = " ".join(str(text).replace("’", "'").split()).casefold()
    t = " ".join(re.sub(r"[.,;:!?…]+(?=\s|$)", "", t).split())
    return t[4:] if t.startswith("the ") else t


def _link_for(conn: sqlite3.Connection, fact_id: int | None, held: str) -> int | None:
    """``fact_id`` if that fact says what the held row says, else None (a looser merge must not link them)."""
    row = conn.execute("SELECT content FROM facts WHERE id = ?", (fact_id,)).fetchone()
    key = _link_key(held)
    return fact_id if row is not None and key and _link_key(row[0]) == key else None


def unlink(conn: sqlite3.Connection, fact_id: int) -> None:
    """For a delete that is NOT the owner forgetting: the held rows stay, no longer tied to the fact."""
    init_tables(conn)
    conn.execute("UPDATE memory_quarantine SET promoted_fact_id = NULL WHERE promoted_fact_id = ?", (fact_id,))


def forget_copies(conn: sqlite3.Connection, contents: list[str]) -> int:
    """The owner deleted facts saying ``contents``: drop every other held copy of the same statement (waiting,
    discarded or expired ones too). A statement another stored fact still makes is left alone."""
    init_tables(conn)
    keys = {_copy_key(c) for c in contents} - {""}
    held = [(i, _copy_key(t)) for i, t in held_texts(conn)] if keys else []
    wanted = keys & {k for _, k in held}
    if wanted:
        wanted -= {_copy_key(t) for _, t in held_texts(conn, "facts")}
    ids = [(i,) for i, k in held if k in wanted]
    conn.executemany("DELETE FROM memory_quarantine WHERE id = ?", ids)
    return len(ids)


COMPONENT = {"name": "quarantine", "init_tables": init_tables}


@dataclass
class WriteContext:
    """Where a candidate fact came from."""
    source_kind: str = "user"          # user | email | web | tool | voice | goal | ...
    initiator: str = "user"
    tainted: bool = False
    taint: str = ""                    # sticky taint label(s), e.g. "web,file"
    source_ref: str = ""
    extra: dict[str, Any] = field(default_factory=dict)


def peek_session_taint(session_id: str | None) -> set[str]:
    """Live taint sources of a session WITHOUT consuming a task slot (read-only view of hub.agent.taint)."""
    from hub.agent import taint
    if not session_id:
        return set()
    entry = taint._marks.get(session_id) or {}
    now = hub_clock.get().monotonic()
    live = set()
    for src, info in entry.items():
        _lvl, ttl, max_tasks = taint.SOURCES[src]
        if now - info["ts"] <= ttl and info["tasks"] < max_tasks:
            live.add(src)
    return live


def context_for(session_id: str | None, *, voice: bool = False, clipboard: bool = False,
                source_ref: str = "") -> WriteContext:
    """Context for a write at a call site: an unattended episode context wins; else the session's live taint."""
    ep = episode.get()
    if ep is not None:
        return ep
    if not session_id:
        # no session id = no way to read the taint: an unattended/unknown caller must not write trusted facts
        return WriteContext(source_kind="unknown", initiator="unknown", tainted=True, taint="unknown",
                            source_ref=source_ref)
    live = peek_session_taint(session_id)
    if voice:
        live = live | {"voice"}
    if clipboard:
        live = live | {"clipboard"}
    if live:
        return WriteContext(source_kind=sorted(live)[0], tainted=True, taint=",".join(sorted(live)),
                            source_ref=source_ref)
    return WriteContext(source_ref=source_ref)


def should_quarantine(ctx: WriteContext | None) -> bool:
    if ctx is None:
        return False
    return bool(ctx.tainted or ctx.initiator != "user" or ctx.source_kind in LOW_TRUST_KINDS)


def _now():
    return hub_clock.get().now()


def _iso(dt) -> str:
    return dt.isoformat(timespec="seconds")


def _conn() -> sqlite3.Connection:
    conn = memory._connect()
    init_tables(conn)
    return conn


def _audit(action: str, row_id: int, taint: str, actor: str, detail: dict | None = None) -> None:
    try:
        from hub.autonomy import audit
        audit.record(actor if actor in audit.ACTORS else "system", action, "memory_quarantine", row_id,
                     taint=taint, detail=detail or {})
    except Exception as e:  # noqa: BLE001 - audit trouble must not lose the quarantine decision
        log.warning("quarantine audit failed: %s", e)


def expire_due() -> int:
    """Mark rows past ``expires_at`` expired; returns how many."""
    now = _iso(_now())
    with _conn() as conn:
        rows = conn.execute("SELECT id, taint FROM memory_quarantine WHERE status='quarantined' AND expires_at <= ?",
                            (now,)).fetchall()
        for r in rows:
            conn.execute("UPDATE memory_quarantine SET status='expired', decided_at=?, decided_by='system' WHERE id=?",
                         (now, r["id"]))
    for r in rows:
        _audit("quarantine.expire", r["id"], r["taint"], "system")
    return len(rows)


def add(content: str, ctx: WriteContext, *, tier: str = "relevant", importance: float = 0.5,
        reason: str = "low_trust_source", vet: dict | None = None) -> int:
    """Store a candidate in quarantine (never in ``facts``). Enforces the row cap by expiring the oldest."""
    content = " ".join(str(content).split())[:MAX_CONTENT]
    if not content:
        raise ValueError("empty content")
    expire_due()
    now = _now()
    ts = _iso(now)
    with _conn() as conn:
        n = conn.execute("SELECT COUNT(*) FROM memory_quarantine WHERE status='quarantined'").fetchone()[0]
        evicted = []
        if n >= MAX_ROWS:
            evicted = conn.execute("SELECT id, taint FROM memory_quarantine WHERE status='quarantined' "
                                   "ORDER BY created_at ASC, id ASC LIMIT ?", (n - MAX_ROWS + 1,)).fetchall()
            for r in evicted:
                conn.execute("UPDATE memory_quarantine SET status='expired', decided_at=?, decided_by='system' "
                             "WHERE id=?", (ts, r["id"]))
        cur = conn.execute(
            "INSERT INTO memory_quarantine (content, proposed_tier, importance, source_kind, source_ref, taint, "
            "reason, vet_json, created_at, expires_at, status) VALUES (?,?,?,?,?,?,?,?,?,?, 'quarantined')",
            (content, tier, importance, ctx.source_kind[:40], ctx.source_ref[:200],
             (ctx.taint or ctx.source_kind)[:60], reason[:80], json.dumps(vet or {}, default=str), ts,
             _iso(now + timedelta(days=QUARANTINE_DAYS))))
        row_id = cur.lastrowid
    for r in evicted:
        _audit("quarantine.expire", r["id"], r["taint"], "system", {"why": "cap"})
    _audit("quarantine.add", row_id, ctx.taint or ctx.source_kind, "system",
           {"source_kind": ctx.source_kind, "reason": reason})
    return row_id


def route(content: str, ctx: WriteContext | None, *, tier: str = "relevant", importance: float = 0.5,
          user_text: str | None = None, tool_names=None) -> dict:
    """Decide where a candidate goes. Runs BEFORE ``memory_quality.vet``.

    ``{"action": "write"}``: trusted, caller continues with vet + write_fact.
    ``{"action": "quarantined", "id"}``: stored in quarantine only.
    ``{"action": "drop", "reason"}``: structurally bad (e.g. a hallucinated system metric), stored nowhere.
    """
    if not should_quarantine(ctx):
        return {"action": "write"}
    verdict = mq.vet(content, tier, importance, user_text=user_text, tool_names=tool_names, require_evidence=False)
    if not verdict["ok"]:
        return {"action": "drop", "reason": verdict["reason"]}
    qid = add(content, ctx, tier=verdict["tier"], importance=verdict["importance"], vet=verdict)
    try:   # P03b toast: never carries the (tainted) text, only that something is held for review
        from hub import events
        events.emit_activity("memory_quarantined", "Held for review", persist=False, data={"quarantine_id": qid})
    except Exception as e:  # noqa: BLE001 - observability only
        log.debug("memory_quarantined event skipped: %s", e)
    return {"action": "quarantined", "id": qid}


def list_items(status: str | None = "quarantined", limit: int = 200) -> list[dict]:
    expire_due()
    if status is not None and status not in STATUSES:
        raise ValueError(f"status must be one of {STATUSES}")
    limit = max(1, min(int(limit), 500))
    with _conn() as conn:
        if status:
            rows = conn.execute("SELECT * FROM memory_quarantine WHERE status=? ORDER BY id DESC LIMIT ?",
                                (status, limit)).fetchall()
        else:
            rows = conn.execute("SELECT * FROM memory_quarantine ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
    return [dict(r) for r in rows]


def count() -> int:
    expire_due()
    with _conn() as conn:
        return conn.execute("SELECT COUNT(*) FROM memory_quarantine WHERE status='quarantined'").fetchone()[0]


class NotFound(LookupError):
    pass


class NotPending(ValueError):
    pass


def _pending(conn: sqlite3.Connection, item_id: int) -> sqlite3.Row:
    r = conn.execute("SELECT * FROM memory_quarantine WHERE id=?", (item_id,)).fetchone()
    if r is None:
        raise NotFound(f"quarantine item {item_id} not found")
    if r["status"] != "quarantined":
        raise NotPending(f"item {item_id} is {r['status']}")
    return r


def promote(item_id: int, decided_by: str = "owner") -> int:
    """Owner confirmation (call only from an authenticated admin action). Returns the new fact id."""
    expire_due()
    with _conn() as conn:
        r = _pending(conn, item_id)
    # never inherit a model-proposed 'core' (always injected into prompts): the owner can raise it later
    tier = r["proposed_tier"] if r["proposed_tier"] in ("relevant", "archive") else "relevant"
    # claim the row first (committed) so two concurrent promotes cannot both write a fact
    with _conn() as conn:
        claimed = conn.execute("UPDATE memory_quarantine SET status='promoted', decided_at=?, decided_by=? "
                               "WHERE id=? AND status='quarantined'", (_iso(_now()), decided_by[:40], item_id))
        if claimed.rowcount != 1:
            raise NotPending(f"quarantine item {item_id} is no longer pending")
    try:
        fact_id = memory.write_fact(content=r["content"], tier=tier, importance=float(r["importance"] or 0.5),
                                    source="user_confirmed")
    except Exception:
        with _conn() as conn:       # the write failed: put the row back so the owner can retry
            conn.execute("UPDATE memory_quarantine SET status='quarantined', decided_at=NULL, decided_by=NULL "
                         "WHERE id=? AND status='promoted' AND promoted_fact_id IS NULL", (item_id,))
        raise
    with _conn() as conn:
        conn.execute("UPDATE memory_quarantine SET promoted_fact_id=? WHERE id=?",
                     (_link_for(conn, fact_id, r["content"]), item_id))
    _audit("quarantine.promote", item_id, r["taint"], "user", {"fact_id": fact_id})
    return fact_id


def discard(item_id: int, decided_by: str = "owner") -> None:
    with _conn() as conn:
        r = _pending(conn, item_id)
        conn.execute("UPDATE memory_quarantine SET status='discarded', decided_at=?, decided_by=? WHERE id=?",
                     (_iso(_now()), decided_by[:40], item_id))
    _audit("quarantine.discard", item_id, r["taint"], "user")


def corroborate(content: str, fact_id: int | None = None) -> int:
    """Call after a TRUSTED user-originated fact was written: matching quarantined rows close as promoted
    (independent corroboration: the owner said it themselves in a clean turn). Returns rows closed."""
    key = memory._norm_key(content)
    with _conn() as conn:
        closed = [r for r in conn.execute("SELECT id, content, taint FROM memory_quarantine WHERE status='quarantined'")
                  if memory._norm_key(r["content"]) == key]
        for r in closed:
            conn.execute("UPDATE memory_quarantine SET status='promoted', decided_at=?, decided_by='corroboration', "
                         "promoted_fact_id=? WHERE id=?",
                         (_iso(_now()), _link_for(conn, fact_id, r["content"]), r["id"]))
    for r in closed:
        _audit("quarantine.promote", r["id"], r["taint"], "system", {"via": "corroboration", "fact_id": fact_id})
    return len(closed)
