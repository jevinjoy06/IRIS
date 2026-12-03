import contextlib
import contextvars
import json
import logging
import re
import sqlite3
import sys
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Literal

log = logging.getLogger("iris.memory")

Tier = Literal["core", "relevant", "archive"]

_DB_PATH: Path | None = None


def _db_path() -> Path:
    if _DB_PATH is not None:
        return _DB_PATH
    from hub import paths
    return paths.db_path()


def _connect() -> sqlite3.Connection:
    conn = sqlite3.connect(str(_db_path()))
    conn.row_factory = sqlite3.Row
    try:
        from hub.semantic import store as _sem_store
        _sem_store.heal(conn)   # ME-01: triggers without their table would make every fact DELETE/UPDATE fail
    except Exception as e:  # noqa: BLE001 - a read-only / locked DB must not break the connection; recall still works
        log.debug("semantic heal skipped: %s", type(e).__name__)
    return conn


def _add_column(conn: sqlite3.Connection, table: str, column: str, decl: str) -> None:
    cols = {r["name"] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}
    if column not in cols:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {decl}")


def _migrate_continuity(conn: sqlite3.Connection) -> None:
    """Conversation continuity: which device said a turn, and whose thread a session is."""
    _add_column(conn, "turns", "device", "TEXT")
    _add_column(conn, "sessions", "user_id", "TEXT NOT NULL DEFAULT 'owner'")


def _migrate_provenance(conn: sqlite3.Connection) -> None:
    """Fact provenance (additive, nullable: old rows read as source 'legacy')."""
    _add_column(conn, "facts", "source", "TEXT")            # user_said|user_confirmed|inferred
    _add_column(conn, "facts", "source_turn_id", "INTEGER")
    _add_column(conn, "facts", "last_confirmed", "TEXT")
    _add_column(conn, "facts", "expires_at", "TEXT")        # inferred facts lapse unless re-confirmed
    _add_column(conn, "facts", "sensitive", "TEXT")         # P03b: comma list of memory_sensitive categories


class CredentialRefused(ValueError):
    """Passwords, PINs and keys are never stored, explicit or not."""


# Forward-only schema versioning, stored in SQLite's PRAGMA user_version. Bump it when init_db
# gains a migration. An older hub refuses a database stamped by a NEWER hub (a rollback must
# restore a pre-upgrade backup instead of silently running old code on a migrated schema).
SCHEMA_VERSION = 1


class SchemaTooNewError(RuntimeError):
    pass


def check_schema_version(conn: sqlite3.Connection) -> int:
    """Return the DB's user_version; raise SchemaTooNewError if it is newer than this code."""
    found = conn.execute("PRAGMA user_version").fetchone()[0]
    if found > SCHEMA_VERSION:
        raise SchemaTooNewError(
            f"database schema v{found} is newer than this hub (v{SCHEMA_VERSION}); "
            "restore a backup taken before the upgrade: python -m hub backup --list / --restore FILE")
    return found


def _snapshot_before_migration() -> None:
    """If an existing database is older than SCHEMA_VERSION, keep a copy before migrating it.
    Best-effort: a failed snapshot is logged and never blocks startup."""
    try:
        path = _db_path()
        if not Path(path).is_file():
            return
        from hub import paths
        probe = sqlite3.connect(paths.sqlite_ro_uri(path), uri=True)
        try:
            found = probe.execute("PRAGMA user_version").fetchone()[0]
            has_data = probe.execute("SELECT 1 FROM sqlite_master WHERE name='facts'").fetchone()
        finally:
            probe.close()
        if has_data and found < SCHEMA_VERSION:
            from hub import backup
            backup.pre_migration_snapshot(Path(path))
    except Exception as exc:  # noqa: BLE001
        print(f"[iris] pre-migration snapshot failed: {exc}", file=sys.stderr, flush=True)


def _recover_damaged_db() -> str | None:
    """A damaged database file is quarantined and replaced from the newest good backup (never raises).
    Returns the recovery status ("ok", "restored", "salvaged", ...), None when nothing was checked."""
    try:
        from hub import db_recovery
        path = Path(_db_path())
        if path.is_file():
            return db_recovery.recover_if_corrupt(path, path.parent / "backups").get("status")
    except Exception as exc:  # noqa: BLE001
        print(f"[iris] database recovery check failed: {exc}", file=sys.stderr, flush=True)
    return None


def init_db() -> None:
    salvaged = _recover_damaged_db() == "salvaged"
    _snapshot_before_migration()
    with _connect() as conn:
        check_schema_version(conn)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS facts (
                id           INTEGER PRIMARY KEY AUTOINCREMENT,
                tier         TEXT    NOT NULL CHECK(tier IN ('core','relevant','archive')),
                content      TEXT    NOT NULL,
                importance   REAL    NOT NULL DEFAULT 0.5,
                tags         TEXT    NOT NULL DEFAULT '[]',
                access_count INTEGER NOT NULL DEFAULT 0,
                last_accessed TEXT,
                created_at   TEXT    NOT NULL
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS turns (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                session_id  TEXT    NOT NULL,
                role        TEXT    NOT NULL CHECK(role IN ('user','assistant','tool')),
                content     TEXT    NOT NULL,
                tool_name   TEXT,
                created_at  TEXT    NOT NULL
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS sessions (
                session_id      TEXT    PRIMARY KEY,
                label           TEXT,
                status          TEXT    NOT NULL DEFAULT 'open' CHECK(status IN ('open','warm','closed')),
                summary         TEXT,
                created_at      TEXT    NOT NULL,
                last_active_at  TEXT    NOT NULL
            )
        """)
        _init_agent_tables(conn)
        _migrate_continuity(conn)
        _migrate_provenance(conn)
        from hub.semantic import store as _sem_store     # ME-01: additive derived-data tables + cleanup triggers
        _sem_store.ensure_schema(conn)
        from hub import memory_upkeep as _upkeep         # ME-04: additive columns, journal tables, forget-cascade trigger
        _upkeep.ensure_schema(conn)
        _ensure_personal_schema(conn)                    # PM-01: additive profile tables + triggers (empty while unused)
        from hub.autonomy import quarantine as _quarantine
        _quarantine.init_tables(conn)                    # R15 table + forget-cascade trigger, before any fact delete
        _quarantine.repair_links(conn, salvaged=salvaged)
        conn.execute(f"PRAGMA user_version = {int(SCHEMA_VERSION)}")


def _ensure_personal_schema(conn: sqlite3.Connection) -> None:
    """PM-01 hook: the one guarded call. A failure leaves the rest of the schema intact and is logged (type only)."""
    try:
        from hub.personal import store as _personal_store
        _personal_store.ensure_schema(conn)
    except Exception as e:  # noqa: BLE001 - the personal model is optional; it must never stop the hub from starting
        log.warning("personal-model schema skipped: %s", type(e).__name__)


def _init_agent_tables(conn: sqlite3.Connection) -> None:
    """Tables for the agent layer (activity timeline, learned procedures,
    scheduled tasks, settings). CREATE IF NOT EXISTS keeps this an idempotent
    migration for existing iris.db files."""
    conn.execute("""
        CREATE TABLE IF NOT EXISTS activity (
            id        TEXT PRIMARY KEY,
            ts        TEXT NOT NULL,
            task_id   TEXT,
            kind      TEXT NOT NULL,
            title     TEXT NOT NULL,
            detail    TEXT,
            device    TEXT,
            tool      TEXT,
            ok        INTEGER,
            data      TEXT NOT NULL DEFAULT '{}'
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_activity_ts ON activity(ts)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_activity_task ON activity(task_id)")
    # Safe migration: older iris.db files have no session_id on activity. Nullable;
    # populated going forward (events.py reads it from a contextvar the turn sets).
    cols = {r[1] for r in conn.execute("PRAGMA table_info(activity)").fetchall()}
    if "session_id" not in cols:
        conn.execute("ALTER TABLE activity ADD COLUMN session_id TEXT")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_activity_session ON activity(session_id)")
    conn.execute("""
        CREATE TABLE IF NOT EXISTS procedures (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            goal          TEXT NOT NULL,
            steps         TEXT NOT NULL DEFAULT '[]',
            tools         TEXT NOT NULL DEFAULT '[]',
            keywords      TEXT NOT NULL DEFAULT '',
            success_count INTEGER NOT NULL DEFAULT 1,
            last_used     TEXT,
            created_at    TEXT NOT NULL
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS schedules (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            goal        TEXT NOT NULL,
            next_run    TEXT NOT NULL,
            interval_s  INTEGER,
            enabled     INTEGER NOT NULL DEFAULT 1,
            last_run    TEXT,
            created_at  TEXT NOT NULL
        )
    """)
    _add_column(conn, "schedules", "taint", "TEXT NOT NULL DEFAULT 'none'")   # W3: the creating context's taint
    conn.execute("""
        CREATE TABLE IF NOT EXISTS settings (
            key   TEXT PRIMARY KEY,
            value TEXT NOT NULL
        )
    """)


# Activity timeline (written by hub/events.py)
def insert_activity(event: dict) -> None:
    with _connect() as conn:
        conn.execute(
            """INSERT INTO activity (id, ts, task_id, kind, title, detail, device, tool, ok, data,
                                    session_id)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                event["id"], event["ts"], event.get("task_id"), event["kind"],
                event["title"], event.get("detail"), event.get("device"),
                event.get("tool"),
                None if event.get("ok") is None else int(bool(event["ok"])),
                json.dumps(event.get("data") or {}, default=str),
                event.get("session_id"),
            ),
        )


def _activity_row(row: sqlite3.Row) -> dict:
    d = dict(row)
    d["ok"] = None if d["ok"] is None else bool(d["ok"])
    try:
        d["data"] = json.loads(d["data"] or "{}")
    except json.JSONDecodeError:
        d["data"] = {}
    if isinstance(d["data"], dict) and d["data"].get("outcome"):
        d["outcome"] = d["data"]["outcome"]
    return d


def list_activity(limit: int = 100, task_id: str | None = None) -> list[dict]:
    """Most recent activity first."""
    limit = max(1, min(int(limit), 1000))
    with _connect() as conn:
        if task_id:
            rows = conn.execute(
                "SELECT * FROM activity WHERE task_id = ? ORDER BY ts DESC LIMIT ?",
                (task_id, limit),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM activity ORDER BY ts DESC LIMIT ?", (limit,)
            ).fetchall()
    return [_activity_row(r) for r in rows]


def list_tasks(limit: int = 50) -> list[dict]:
    """Tasks derived from activity: one row per task_id with its start/end events."""
    limit = max(1, min(int(limit), 500))
    with _connect() as conn:
        rows = conn.execute(
            """SELECT task_id, MIN(ts) AS started_at, MAX(ts) AS updated_at,
                      COUNT(*) AS events,
                      SUM(CASE WHEN kind = 'step_started' THEN 1 ELSE 0 END) AS steps
               FROM activity WHERE task_id IS NOT NULL
               GROUP BY task_id ORDER BY started_at DESC LIMIT ?""",
            (limit,),
        ).fetchall()
        tasks = []
        for r in rows:
            start = conn.execute(
                "SELECT title, data FROM activity WHERE task_id = ? AND kind = 'task_started' LIMIT 1",
                (r["task_id"],),
            ).fetchone()
            end = conn.execute(
                """SELECT kind, detail, ok, data FROM activity WHERE task_id = ?
                   AND kind IN ('task_finished','task_failed') ORDER BY ts DESC LIMIT 1""",
                (r["task_id"],),
            ).fetchone()
            status = "running"
            outcome = None
            if end is not None:
                status = "finished" if end["kind"] == "task_finished" else "failed"
                try:
                    outcome = json.loads(end["data"] or "{}").get("outcome")
                except json.JSONDecodeError:
                    outcome = None
                if outcome is None:  # rows written before outcomes existed
                    outcome = "done" if (end["kind"] == "task_finished" and end["ok"] != 0) else "failed"
            source = None
            if start is not None:
                try:
                    source = json.loads(start["data"] or "{}").get("source")
                except json.JSONDecodeError:
                    source = None
            tasks.append({
                "task_id": r["task_id"],
                "goal": start["title"] if start else None,
                "source": source,
                "status": status,
                "outcome": outcome,
                "result": end["detail"] if end else None,
                "started_at": r["started_at"],
                "updated_at": r["updated_at"],
                "steps": r["steps"],
                "events": r["events"],
            })
    return tasks


def _norm_key(content: str) -> str:
    """Dedup key: lower-case, punctuation/space-insensitive, a leading "the" ignored. Words (incl. "not") kept."""
    import re
    t = re.sub(r"[^\w\s]", "", content.lower().replace("’", "'"))
    t = re.sub(r"\s+", " ", t).strip()
    return t[4:] if t.startswith("the ") else t


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


_LIVE = "(expires_at IS NULL OR expires_at > ?)"


def write_fact(
    content: str,
    tier: Tier = "relevant",
    importance: float = 0.5,
    tags: list[str] | None = None,
    *,
    source: str | None = None,
    source_turn_id: int | None = None,
    expires_at: str | None = None,
    sensitive: str | None = None,
    source_label: str | None = None,
) -> int:
    """Insert or merge a fact. A repeat of an existing fact (same text, or near-identical
    wording) re-confirms it: importance is bumped, expiry cleared if the new write is not
    itself expiring, and a stronger source wins (user_said beats inferred)."""
    if tier not in ("core", "relevant", "archive"):
        raise ValueError(f"invalid tier {tier!r}: must be one of core, relevant, archive")
    from hub import memory_quality as _mq
    cats = _mq.sensitive_categories(content) if sensitive is None else {c for c in sensitive.split(",") if c}
    if _mq.suspect_reason(content) == "secret":  # key/SSN-shaped text with no cue word: still never stored
        raise CredentialRefused(_mq.CREDENTIAL_MESSAGE)
    if "credential" in cats:  # backstop for every caller (REST, onboarding, quarantine promote), not just vet()
        raise CredentialRefused(_mq.CREDENTIAL_MESSAGE)
    sensitive_col = ",".join(sorted(cats)) or None
    now = _now()
    if expires_at is None and source in ("user_said", "user_confirmed"):
        # R3-06: a scope phrase ("this week", "until Friday") makes a user-stated fact lapse. Never for inferred
        # facts (they already carry their own TTL) and never overrides an explicit expires_at.
        from hub import memory_quality
        scoped = memory_quality.temporal_scope(content)
        expires_at = scoped.isoformat() if scoped else None
    tags_json = json.dumps(tags or [])
    rank = {"inferred": 0, "legacy": 0, None: 0, "user_said": 1, "user_confirmed": 2}
    key = _norm_key(content)
    with _connect() as conn:
        # Merge ONLY on exact normalized equality (case, punctuation, leading "the" ignored; negations
        # are kept, so "has internet" and "does not have internet" never merge). Near matches get their
        # own row, so a fuzzy hit can never launder provenance, tier or expiry.
        existing = None
        for row in conn.execute(
                "SELECT id, content, importance, tier, source, expires_at FROM facts WHERE tier != 'archive'"):
            if _norm_key(row["content"]) == key:
                existing = row
                break
        if existing:
            keep_src = source if rank.get(source, 0) > rank.get(existing["source"], 0) else existing["source"]
            new_expiry = existing["expires_at"] if (expires_at and existing["expires_at"]) else expires_at
            if keep_src in ("user_said", "user_confirmed"):
                new_expiry = expires_at if source in ("user_said", "user_confirmed") else None
            conn.execute(
                "UPDATE facts SET importance = ?, tier = ?, last_accessed = ?, source = ?, last_confirmed = ?, "
                "expires_at = ?, sensitive = COALESCE(?, sensitive) WHERE id = ?",
                (max(existing["importance"], importance),
                 tier if (tier == "core" and keep_src in ("user_said", "user_confirmed")) else existing["tier"],
                 now, keep_src, now if source else None, new_expiry, sensitive_col, existing["id"]),
            )
            return existing["id"]

        cur = conn.execute(
            """INSERT INTO facts (tier, content, importance, tags, created_at, source, source_turn_id,
                                  last_confirmed, expires_at, sensitive)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (tier, content, importance, tags_json, now, source, source_turn_id,
             now if source in ("user_said", "user_confirmed") else None, expires_at, sensitive_col),
        )
        fact_id = cur.lastrowid
    _semantic_dirty()
    _emit_saved(fact_id, content, source_label or source, bool(sensitive_col))
    return fact_id


def _semantic_dirty() -> None:
    """Wake the ME-01 backfiller (no-op when it is not running). Never raises."""
    try:
        from hub.semantic import backfill
        backfill.notify_dirty()
    except Exception:  # noqa: BLE001
        pass


def _emit_saved(fact_id: int, content: str, source: str | None, sensitive: bool) -> None:
    """P03b toast event for a NEW fact (published only, not persisted: the fact row is the record). Never raises."""
    try:
        from hub import events
        # a sensitive fact's text never rides the (broadcast) activity topic: the toast says only that something was saved
        preview = "" if sensitive else " ".join(str(content).split())[:80]
        events.emit_activity("memory_saved", "Saved to memory", persist=False,
                             data={"fact_id": fact_id, "preview": preview, "source": source or "legacy",
                                   "sensitive": sensitive})
    except Exception as e:  # noqa: BLE001 - observability only
        log.debug("memory_saved event skipped: %s", e)


def _clean_rows(rows, include_sensitive: bool = True) -> list:
    """Read-time defense in depth: drop facts that fail the quality filter (older rows
    written before it existed, or edited in by hand). ``include_sensitive=False`` (proactive, digest, research
    prompts; P03b) also drops facts flagged sensitive, and rows that predate the flag but classify as sensitive."""
    from hub import memory_quality as mq
    rows = [r for r in rows if mq.suspect_reason(r["content"]) is None]
    if not include_sensitive:
        rows = [r for r in rows if not r["sensitive"] and not mq.sensitive_categories(r["content"])]
    return rows


def get_core_facts(limit: int = 20, include_sensitive: bool = True) -> list[str]:
    return [r["content"] for r in _core_rows(limit, include_sensitive)]


def _core_rows(limit: int = 20, include_sensitive: bool = True) -> list:
    with _connect() as conn:
        rows = conn.execute(
            f"SELECT id, content, sensitive FROM facts WHERE tier = 'core' AND {_LIVE} "
            "ORDER BY importance DESC, created_at DESC LIMIT ?",
            (_now(), limit * 2),
        ).fetchall()
    rows = _clean_rows(rows, include_sensitive)[:limit]
    if rows:
        _bump_access([r["id"] for r in rows])
    return rows


def search_facts(query: str, limit: int = 10, include_sensitive: bool = True) -> list[str]:
    """Keyword search across live, non-archived facts."""
    return [r[2] for r in _search_rows(query, limit, include_sensitive)]


def prompt_facts(query: str = "", limit: int = 10) -> list[str]:
    """Facts safe for proactive, digest and research prompts: never anything flagged sensitive (P03b)."""
    return recall_facts(query, limit, include_sensitive=False)


def _search_rows(query: str, limit: int = 10, include_sensitive: bool = True) -> list[tuple]:
    terms = query.lower().split()
    now = _now()
    with _connect() as conn:
        rows = conn.execute(
            "SELECT id, content, sensitive, importance, created_at, last_accessed, last_confirmed FROM facts "
            f"WHERE tier != 'archive' AND {_LIVE}", (now,)
        ).fetchall()
    rows = _clean_rows(rows, include_sensitive)

    scored = []
    for row in rows:
        text = row["content"].lower()
        hits = sum(1 for t in terms if t in text)
        if hits:
            scored.append((hits, row["id"], row["content"]))

    scored.sort(key=lambda x: x[0], reverse=True)
    recency = {int(r["id"]): _recency(r) for r in rows}
    top = _hybrid_rows(query, rows, scored, limit, now) or scored[:limit]
    top = _prefer_newest(top, rows, recency)
    if top:
        _bump_access([r[1] for r in top])
    return top


def _recency(row) -> tuple[str, int]:
    """When a fact was last STATED (a re-confirmation counts), then its id: newer sorts higher."""
    return (str(row["last_confirmed"] or row["created_at"] or ""), int(row["id"]))


_SUBJECT_SPLIT = re.compile(r"\s+(?:is|are|was|were|=)\s+|:\s+", re.I)


def _subject(content: str) -> frozenset[str] | None:
    """The thing a statement is about ("User's locker code" in "User's locker code is 3537"), or None when the
    fact is not of the "<subject> is <value>" shape."""
    parts = _SUBJECT_SPLIT.split(str(content), maxsplit=1)
    if len(parts) != 2 or not parts[1].strip():
        return None
    key = _fact_tokens(parts[0])
    return key or None


def _prefer_newest(top: list[tuple], rows: list, recency: dict) -> list[tuple]:
    """A restated fact ("my locker code is 6595", later "... is 3537") supersedes the older value for recall: the
    newest statement of a subject takes the best rank any statement of it had, and older statements of that subject
    follow it. The stored rows are never changed (the old value stays visible in the privacy centre)."""
    if len(top) < 1:
        return top
    by_id = {int(r["id"]): r for r in rows}
    subj = {i: _subject(r["content"]) for i, r in by_id.items()}
    groups: dict[frozenset, list[int]] = {}
    for i, k in subj.items():
        if k is not None:
            groups.setdefault(k, []).append(i)
    out = list(top)
    for pos, item in enumerate(out):
        k = subj.get(int(item[1]))
        members = groups.get(k) if k is not None else None
        if not members or len(members) < 2:
            continue
        newest = max(members, key=lambda i: recency[i])
        if int(item[1]) == newest or newest in {int(x[1]) for x in out[:pos]}:
            continue
        if newest not in {int(x[1]) for x in out}:
            out[pos] = (item[0], newest, by_id[newest]["content"])    # the newest statement takes the older one's place
        else:    # already ranked lower: swap, newest first
            j = next(n for n, x in enumerate(out) if int(x[1]) == newest)
            out[pos], out[j] = out[j], out[pos]
    return out


def _hybrid_rows(query: str, rows: list, scored: list[tuple], limit: int, now_iso: str) -> list[tuple] | None:
    """ME-01: fuse the keyword hits with embedding hits (None = semantic search off/unavailable: keyword result stands).
    Only rows that already passed the live / quality / sensitivity filters can be returned."""
    if not query.strip():
        return None
    try:
        from hub.semantic import hybrid
        if not hybrid.enabled():
            return None
        now = datetime.now(timezone.utc)
        meta = {}
        for r in rows:
            ref = r["last_accessed"] or r["created_at"]
            try:
                age = (now - datetime.fromisoformat(ref)).total_seconds() / 86400.0
            except (TypeError, ValueError):
                age = 365.0
            meta[int(r["id"])] = (float(r["importance"]), age)
        ranked = hybrid.fuse("fact", query, [int(r[1]) for r in scored], meta, limit, now_iso)
    except Exception as e:  # noqa: BLE001 - recall must never fail because of the optional semantic layer
        log.warning("hybrid recall skipped: %s", type(e).__name__)
        return None
    if ranked is None:
        return None
    text = {int(r["id"]): r["content"] for r in rows}
    return [(round(sc, 5), i, text[i]) for i, sc in ranked]


_ALL_QUERIES = {"", "*", "all", "everything", "about me", "me", "what you know about me", "all facts"}


def recall_facts(query: str, limit: int = 10, include_sensitive: bool = True) -> list[str]:
    """memory_recall backend: an empty/'about me' query lists everything known (core first)."""
    if query.strip().lower() in _ALL_QUERIES:
        core = get_core_facts(limit, include_sensitive)
        with _connect() as conn:
            rows = conn.execute(
                f"SELECT id, content, sensitive FROM facts WHERE tier = 'relevant' AND {_LIVE} "
                "ORDER BY importance DESC, created_at DESC LIMIT ?", (_now(), limit * 2)).fetchall()
        rest = [r["content"] for r in _clean_rows(rows, include_sensitive) if r["content"] not in set(core)]
        return (core + rest)[:limit]
    return search_facts(query, limit, include_sensitive)


_FORGET_STOP = frozenset({
    "a", "an", "the", "my", "me", "i", "is", "are", "was", "were", "be", "been", "am", "that", "this", "it", "its",
    "of", "to", "for", "and", "or", "as", "at", "in", "on", "with", "about", "user", "users", "boss", "you", "your",
    "please", "forget", "remember", "fact", "s", "has", "have", "had", "likes", "like", "loves", "love", "prefers",
    "prefer", "named", "called", "being", "does", "do", "did",
})
_UK_US = {"grey": "gray", "colour": "color", "favourite": "favorite", "centre": "center", "theatre": "theater",
          "licence": "license", "programme": "program", "cosy": "cozy", "tyre": "tire"}


def _canon_token(tok: str) -> str:
    """Spelling/number-insensitive form of one word (colour/color, favourite/favorite, plurals, -ise/-ize)."""
    tok = _UK_US.get(tok, tok)
    if len(tok) > 4 and tok.endswith("our"):
        tok = tok[:-3] + "or"
    elif len(tok) > 5 and tok.endswith("ourite"):
        tok = tok[:-6] + "orite"
    if len(tok) > 5 and tok.endswith("ise"):
        tok = tok[:-3] + "ize"
    if len(tok) > 4 and tok.endswith("ies"):
        tok = tok[:-3] + "y"
    elif len(tok) > 3 and tok.endswith("s") and not tok.endswith("ss"):
        tok = tok[:-1]
    return tok


def _fact_tokens(text: str) -> frozenset[str]:
    import re
    words = re.findall(r"[a-z0-9]+", str(text).lower().replace("’", "'"))
    return frozenset(t for t in (_canon_token(w) for w in words) if t not in _FORGET_STOP and len(t) > 1)


_FORGET_CAP = 25
_NEGATIONS = frozenset({"not", "no", "never", "without"})


def forget_facts(query: str, limit: int = 3) -> list[dict]:
    """Delete the facts ``query`` names, INCLUDING every duplicate or reworded variant of them.

    A fact matches when all of the query's key words appear in it (spelling variants such as
    colour/color and plurals folded, filler words ignored). Every other row that is a near-duplicate of a
    match (same key words apart from at most one in four; negations never merge) goes too, in any tier,
    so "forget that my favourite colour is teal" cannot leave "favorite color: teal" behind. ``limit`` caps
    the number of DIRECT matches (default 3); duplicates of those are always removed (hard cap 25 rows).
    Items held for review that contain all the key words and every number of the query go too, whether or not they
    ever became a fact: no fuzzy matching and no cap there.

    Returns what was removed so the assistant can say exactly what it forgot. A held item is reported with tier
    "held" and a placeholder: its text is untrusted and is not handed back."""
    keys = _fact_tokens(query)
    if not keys:
        return []
    with _connect() as conn:
        from hub.autonomy import quarantine
        text = dict(quarantine.held_texts(conn, "facts"))      # tolerant: a damaged row is skipped, not fatal
        rows = [({**dict(r), "content": text[r["id"]]}, _fact_tokens(text[r["id"]]))
                for r in conn.execute("SELECT id, tier, source_turn_id FROM facts") if r["id"] in text]
        matches = [(r, t) for r, t in rows if keys <= t]
        if not (keys & _NEGATIONS):     # "forget that I have a car" must not also drop "does NOT have a car"
            matches = [(r, t) for r, t in matches if not (t & _NEGATIONS)] or matches
        direct = matches[:max(1, limit)]
        if not direct and len(keys) >= 3:      # fuzzy: all but one key word (a mis-spelt or reworded detail)
            need = len(keys) - 1
            direct = [(r, t) for r, t in rows if len(keys & t) >= need and not ((keys ^ t) & _NEGATIONS)][:max(1, limit)]
        chosen = {r["id"]: r for r, _ in direct}
        pool = [t for _, t in direct]
        for r, t in rows:            # one expansion pass: variants of what is being forgotten
            if r["id"] in chosen or not t:
                continue
            for h in pool:
                union = len(t | h)
                if union and len(t & h) / union >= 0.75 and bool(t & _NEGATIONS) == bool(h & _NEGATIONS):
                    chosen[r["id"]] = r
                    break
        hits = list(chosen.values())[:_FORGET_CAP]
        for r in hits:
            conn.execute("DELETE FROM facts WHERE id = ?", (r["id"],))
        held = _forget_held_matching(conn, query, keys, plain_fact=any(not (t & _NEGATIONS) for _, t in matches))
        if hits:
            _forget_held_copies(conn, [r["content"] for r in hits])
    if hits:
        _invalidate_summaries()   # SA-BR06 F4: a forgotten detail must not live on in a derived summary
    try:   # SA-AUT3 F2: only loops derived (by turn link) from the forgotten facts' turns; never a fuzzy text match
        from hub.persona import loops
        linked = [r["source_turn_id"] for r in hits if r["source_turn_id"]]
        n = loops.forget_for_turns(linked) if linked else 0
        # no fact needed: a keyword fallback (owner's loops, same direct-match limit and hard cap) covers loops with no
        # turn link, and every loop when no linked turn was found
        loops.forget_matching(query, limit=limit, unlinked_only=n > 0)
    except Exception:  # noqa: BLE001
        pass
    return ([{"id": r["id"], "content": r["content"], "tier": r["tier"]} for r in hits]
            + [{"id": i, "content": HELD_FORGOTTEN, "tier": "held"} for i in held])


HELD_FORGOTTEN = "(an item held for review, never saved as a fact)"
_NUMBER = re.compile(r"\d+(?:[.,]\d+)*")


def _forget_held_matching(conn: sqlite3.Connection, query: str, keys: frozenset, *, plain_fact: bool) -> list[int]:
    """Delete the held items (any status) that contain every key word of ``query``; returns their ids. The numbers must
    appear as written too, because key words drop single digits ("1.5 units" must not take "15 units" with it). Same
    negation rule as for facts: a plain query leaves negated statements alone if a plain one matched anywhere."""
    from hub.autonomy import quarantine
    quarantine.init_tables(conn)
    numbers = set(_NUMBER.findall(query))
    found = [(i, t) for i, text in quarantine.held_texts(conn)
             if keys <= (t := _fact_tokens(text)) and numbers <= set(_NUMBER.findall(text))]
    if not keys & _NEGATIONS:
        plain = [(i, t) for i, t in found if not t & _NEGATIONS]
        if plain or plain_fact:
            found = plain
    conn.executemany("DELETE FROM memory_quarantine WHERE id = ?", [(i,) for i, _ in found])
    return [i for i, _ in found]


def user_name() -> str | None:
    """The user's first name if a stored fact states it ("User's name is Sam")."""
    import re
    with _connect() as conn:
        rows = conn.execute(f"SELECT content FROM facts WHERE tier != 'archive' AND {_LIVE} "
                            "ORDER BY importance DESC", (_now(),)).fetchall()
    for r in _clean_rows(rows):
        m = re.match(r"(?:the )?(?:user'?s?|my) name is ([A-Z][\w'-]{1,24})\b", r["content"], re.I)
        if m:
            return m.group(1).capitalize()
    return None


EXPIRED_GRACE_DAYS = 30


def purge_expired() -> int:
    """Expired user-stated facts move to ``archive`` (kept 30 days, so the Privacy center can still show them),
    then are erased; expired inferred facts are deleted at once. Returns the number of rows changed."""
    now = _now()
    with _connect() as conn:
        n = conn.execute("UPDATE facts SET tier = 'archive' WHERE expires_at IS NOT NULL AND expires_at <= ? "
                         "AND tier != 'archive' AND source IN ('user_said', 'user_confirmed')", (now,)).rowcount
        n += conn.execute("DELETE FROM facts WHERE expires_at IS NOT NULL AND expires_at <= ? "
                          "AND tier != 'archive'", (now,)).rowcount
        # Archived-on-expiry rows are a short grace window, not a permanent copy: erase them after 30 days.
        cutoff = (datetime.now(timezone.utc) - timedelta(days=EXPIRED_GRACE_DAYS)).isoformat()
        return n + conn.execute("DELETE FROM facts WHERE expires_at IS NOT NULL AND expires_at <= ?", (cutoff,)).rowcount


def _bump_access(ids: list[int]) -> None:
    if not ids:
        return
    now = datetime.now(timezone.utc).isoformat()
    placeholders = ",".join("?" * len(ids))
    with _connect() as conn:
        conn.execute(
            f"""UPDATE facts
                SET access_count = access_count + 1, last_accessed = ?
                WHERE id IN ({placeholders})""",
            [now, *ids],
        )
        _reweight_on_use(conn, ids)


_user_turn_recall: contextvars.ContextVar[bool] = contextvars.ContextVar("iris_user_turn_recall", default=False)


@contextlib.contextmanager
def user_turn_recall():
    """Mark recalls made inside this block as coming from a USER turn (the only recalls ME-04 re-weighting counts)."""
    tok = _user_turn_recall.set(True)
    try:
        yield
    finally:
        _user_turn_recall.reset(tok)


REWEIGHT_DAY_CAP = 0.1      # most importance one fact can gain from recalls in one UTC day
REWEIGHT_LIFE_CAP = 0.3     # most it can ever gain from recalls


def _reweight_on_use(conn: sqlite3.Connection, ids: list[int]) -> None:
    """ME-04: a recall hit during a USER turn nudges importance up. No-op unless the upkeep is enabled and applying (so
    default behaviour is unchanged), outside a user turn (autonomous / tool / proactive recalls), and for pinned,
    hand-edited, core and archived facts. Per fact: at most REWEIGHT_DAY_CAP a day and REWEIGHT_LIFE_CAP over its life,
    and never above the source cap. Never raises: recall must not fail on this."""
    try:
        if not ids or not _user_turn_recall.get():
            return
        from hub import memory_upkeep as upkeep
        bump = upkeep.reweight_bump()
        if bump <= 0:
            return
        cfg = upkeep.config()
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        rows = conn.execute(
            "SELECT id, importance, source, rw_day, rw_day_bump, rw_total FROM facts "
            f"WHERE id IN ({','.join('?' * len(ids))}) AND pinned = 0 AND user_edited = 0 AND tier = 'relevant'", ids).fetchall()
        for r in rows:
            cap = cfg.cap_user if r["source"] in ("user_said", "user_confirmed", "legacy", None) else cfg.cap_inferred
            day_used = float(r["rw_day_bump"] or 0) if r["rw_day"] == today else 0.0
            add = min(bump, REWEIGHT_DAY_CAP - day_used, REWEIGHT_LIFE_CAP - float(r["rw_total"] or 0),
                      cap - float(r["importance"]))
            if add <= 1e-9:
                continue
            conn.execute("UPDATE facts SET importance = importance + ?, rw_day = ?, rw_day_bump = ?, rw_total = rw_total + ? "
                         "WHERE id = ?", (add, today, day_used + add, add, r["id"]))
    except Exception as e:  # noqa: BLE001
        log.debug("reweight skipped: %s", type(e).__name__)


_context_fact_ids: contextvars.ContextVar[list[int]] = contextvars.ContextVar("iris_context_fact_ids", default=[])


def take_context_fact_ids() -> list[int]:
    """IDs of the facts the last ``build_memory_context`` in this task context injected (R3-07). Reads and clears."""
    ids = list(_context_fact_ids.get())
    _context_fact_ids.set([])
    return ids


_TENTATIVE_HOURS = 24


def _tentative(fact: str) -> str:
    return (f"{fact} (time-scoped, expires soon: if it matters, check with a short question such as "
            "\"are you still ...?\" instead of stating it as certain)")


def _expiring_soon(ids: list[int]) -> set[int]:
    """Injected facts whose ``expires_at`` falls within the next 24 h (R3-06 tentative rendering)."""
    if not ids:
        return set()
    horizon = (datetime.now(timezone.utc) + timedelta(hours=_TENTATIVE_HOURS)).isoformat()
    try:
        with _connect() as conn:
            rows = conn.execute(f"SELECT id FROM facts WHERE id IN ({','.join('?' * len(ids))}) "
                                "AND expires_at IS NOT NULL AND expires_at <= ?", [*ids, horizon]).fetchall()
    except sqlite3.Error:
        return set()
    return {int(r["id"]) for r in rows}


def build_memory_context(query: str, include_sensitive: bool = True) -> str:
    core_rows = _core_rows(include_sensitive=include_sensitive)
    core = [r["content"] for r in core_rows]
    rel_rows = _search_rows(query, limit=10, include_sensitive=include_sensitive)
    core_set = set(core)
    rel_rows = [r for r in rel_rows if r[2] not in core_set]
    relevant = [r[2] for r in rel_rows]
    _context_fact_ids.set([int(r["id"]) for r in core_rows] + [int(r[1]) for r in rel_rows])
    soon = _expiring_soon([int(r["id"]) for r in core_rows] + [int(r[1]) for r in rel_rows])
    by_text = {r["content"]: int(r["id"]) for r in core_rows} | {r[2]: int(r[1]) for r in rel_rows}
    core = [_tentative(f) if by_text.get(f) in soon else f for f in core]
    relevant = [_tentative(f) if by_text.get(f) in soon else f for f in relevant]

    parts: list[str] = []
    if core:
        parts.append("## Things you told me (core)\n" + "\n".join(f"- {f}" for f in core))
    if relevant:
        parts.append("## Things you told me (relevant)\n" + "\n".join(f"- {f}" for f in relevant))
    if parts:
        parts.append("(These are facts the user shared about themselves. They are not facts about IRIS, "
                     "its abilities or the current machine state; never treat them as such.)")
    return "\n\n".join(parts)


# Session and turn management
def start_session(user_id: str = "owner") -> str:
    """Create a new conversation session and return its UUID."""
    session_id = str(uuid.uuid4())
    now = datetime.now(timezone.utc).isoformat()
    with _connect() as conn:
        conn.execute(
            """INSERT INTO sessions (session_id, created_at, last_active_at, user_id)
               VALUES (?, ?, ?, ?)""",
            (session_id, now, now, user_id),
        )
    return session_id


def save_turn(
    session_id: str,
    role: str,
    content: str,
    tool_name: str | None = None,
    device: str | None = None,
) -> int:
    now = datetime.now(timezone.utc).isoformat()
    with _connect() as conn:
        cur = conn.execute(
            """INSERT INTO turns (session_id, role, content, tool_name, created_at, device)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (session_id, role, content, tool_name, now, device),
        )
        return cur.lastrowid


def get_session_turns(session_id: str, limit: int = 20) -> list[dict]:
    with _connect() as conn:
        rows = conn.execute(
            """SELECT id, role, content, tool_name, created_at, device
               FROM turns
               WHERE session_id = ?
               ORDER BY created_at ASC
               LIMIT ?""",
            (session_id, limit),
        ).fetchall()
    return [dict(row) for row in rows]


def get_recent_turns(session_id: str, limit: int = 200) -> list[dict]:
    """The LAST ``limit`` user/assistant turns of a session, oldest first (a long
    shared thread must window from its tail, not freeze at its head)."""
    with _connect() as conn:
        rows = conn.execute(
            """SELECT id, role, content, tool_name, created_at, device FROM (
                   SELECT id, role, content, tool_name, created_at, device
                   FROM turns
                   WHERE session_id = ? AND role IN ('user', 'assistant')
                   ORDER BY id DESC LIMIT ?)
               ORDER BY id ASC""",
            (session_id, limit),
        ).fetchall()
    return [dict(row) for row in rows]


# Facts REST API functions
def get_fact(fact_id: int) -> dict | None:
    with _connect() as conn:
        row = conn.execute(
            "SELECT * FROM facts WHERE id = ?",
            (fact_id,),
        ).fetchone()
    if row:
        return dict(row)
    return None


def list_facts(include_archived: bool = False) -> list[dict]:
    with _connect() as conn:
        if include_archived:
            rows = conn.execute(
                "SELECT * FROM facts ORDER BY importance DESC"
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM facts WHERE tier != 'archive' ORDER BY importance DESC"
            ).fetchall()
    return [dict(row) for row in rows]


def update_fact(
    fact_id: int,
    content: str | None = None,
    tier: str | None = None,
    importance: float | None = None,
    tags: list[str] | None = None,
    pinned: bool | None = None,
) -> bool:
    """Edit a fact BY HAND (REST / dashboard / repair intents). Any edit marks it ``user_edited`` so the ME-04 upkeep
    never merges, decays or archives it; ``pinned`` is the explicit exemption."""
    if all(x is None for x in [content, tier, importance, tags, pinned]):
        return False

    updates: list[str] = ["user_edited = 1"]
    params: list = []
    if pinned is not None:
        updates.append("pinned = ?")
        params.append(1 if pinned else 0)

    if content is not None:
        from hub import memory_quality as mq
        cats = mq.sensitive_categories(content)
        if "credential" in cats:   # editing a fact must not launder a secret into memory
            return False
        updates.append("content = ?")
        params.append(content)
        updates.append("sensitive = ?")
        params.append(",".join(sorted(cats)) or None)
    if tier is not None:
        updates.append("tier = ?")
        params.append(tier)
    if importance is not None:
        updates.append("importance = ?")
        params.append(importance)
    if tags is not None:
        updates.append("tags = ?")
        params.append(json.dumps(tags))

    params.append(fact_id)
    with _connect() as conn:
        prior = conn.execute("SELECT merged_into FROM facts WHERE id = ?", (fact_id,)).fetchone() if tier else None
        cur = conn.execute(
            f"UPDATE facts SET {', '.join(updates)} WHERE id = ?",
            params,
        )
        if cur.rowcount and prior is not None and prior["merged_into"] is not None and tier != "archive":
            # ME-04 F5: the owner took this fact back out of the archive. It stops being a merged-away copy, so deleting
            # its former keeper can no longer delete it.
            conn.execute("UPDATE facts SET merged_into = NULL, archived_by = NULL WHERE id = ?", (fact_id,))
            conn.execute("UPDATE facts SET merged_from = replace(merged_from, ',' || ? || ',', ',') WHERE id = ?",
                         (fact_id, prior["merged_into"]))
        return cur.rowcount > 0


def delete_fact(fact_id: int, *, forgetting: bool = True) -> bool:
    """Delete one fact. ``forgetting`` (the owner asked for this) also removes its held-for-review text; an automatic
    replacement passes False and every held item stays."""
    with _connect() as conn:
        from hub.autonomy import quarantine
        row = conn.execute("SELECT CAST(content AS BLOB) FROM facts WHERE id = ? AND typeof(content) = 'text'",
                           (fact_id,)).fetchone()          # tolerant: a damaged row can still be deleted
        if not forgetting:
            quarantine.unlink(conn, fact_id)
        cur = conn.execute("DELETE FROM facts WHERE id = ?", (fact_id,))
        gone = cur.rowcount > 0
        if gone and forgetting and row is not None:
            _forget_held_copies(conn, [bytes(row[0]).decode("utf-8", "replace")])
    if gone:
        _invalidate_summaries()
    return gone


def _forget_held_copies(conn: sqlite3.Connection, contents: list[str]) -> None:
    """Quarantine rows linked to a deleted fact go by trigger; this drops unlinked copies of the same statement."""
    from hub.autonomy import quarantine
    quarantine.forget_copies(conn, contents)


# What a credential that may not read sensitive text gets in its place.
SENSITIVE_HIDDEN = "[sensitive: hidden on this device]"


def is_sensitive(fact: dict) -> bool:
    """Flagged sensitive, or (a row older than the flag) classified as sensitive now."""
    from hub import memory_quality as mq
    return bool(fact.get("sensitive")) or bool(mq.sensitive_categories(fact.get("content") or ""))


def redact_sensitive(fact: dict) -> dict:
    """The fact row without its text (content, the free-text tags and the pointer to the turn it came from) when it is
    sensitive, marked ``redacted``."""
    if not is_sensitive(fact):
        return fact
    return {**fact, "content": SENSITIVE_HIDDEN, "tags": "[]", "source_turn_id": None, "redacted": True}


def _invalidate_summaries() -> None:
    """Drop the rolling conversation summaries (derived copies of old turns); they rebuild lazily. Never raises."""
    try:
        from hub import summarize
        summarize.invalidate_all()
    except Exception as e:  # noqa: BLE001 - forgetting a fact must not fail because of this
        logging.getLogger("iris.memory").warning("summary invalidation skipped: %s", e)


# Conversations REST API functions
def list_conversations(limit: int = 20, user_id: str | None = None) -> list[dict]:
    """Conversations that have turns, most recently active first. Besides the
    original keys: label/status, ``last_at`` and ``devices`` (names that spoke)."""
    where, params = "", []
    if user_id is not None:
        where, params = "WHERE COALESCE(s.user_id, 'owner') = ?", [user_id]
    with _connect() as conn:
        rows = conn.execute(
            f"""SELECT
                   t.session_id AS session_id,
                   (SELECT content FROM turns WHERE session_id = t.session_id AND role = 'user' ORDER BY created_at ASC LIMIT 1) as first_message,
                   COUNT(*) as turn_count,
                   MIN(t.created_at) as created_at,
                   MAX(t.created_at) as last_at,
                   s.label as label,
                   s.status as status,
                   COALESCE(s.user_id, 'owner') as user_id,
                   (SELECT GROUP_CONCAT(d, char(31)) FROM (
                       SELECT DISTINCT device AS d FROM turns
                       WHERE session_id = t.session_id AND device IS NOT NULL AND device != '')) as devices_raw
               FROM turns t LEFT JOIN sessions s ON s.session_id = t.session_id
               {where}
               GROUP BY t.session_id
               ORDER BY last_at DESC
               LIMIT ?""",
            (*params, limit),
        ).fetchall()
    out = []
    for row in rows:
        d = dict(row)
        raw = d.pop("devices_raw", None)
        d["devices"] = raw.split("\x1f") if raw else []
        out.append(d)
    return out


def get_resumable_session(max_age_s: float, user_id: str = "owner") -> str | None:
    """The user's most recent session if it is not closed and its last activity
    (last turn, else creation) is within ``max_age_s``; else None."""
    with _connect() as conn:
        row = conn.execute(
            """SELECT s.session_id, s.status,
                      COALESCE((SELECT MAX(created_at) FROM turns WHERE session_id = s.session_id),
                               s.created_at) AS last_at
               FROM sessions s
               WHERE COALESCE(s.user_id, 'owner') = ?
               ORDER BY last_at DESC LIMIT 1""",
            (user_id,),
        ).fetchone()
    if row is None or row["status"] == "closed":
        return None
    try:
        last = datetime.fromisoformat(row["last_at"])
    except (TypeError, ValueError):
        return None
    if last.tzinfo is None:
        last = last.replace(tzinfo=timezone.utc)
    age = (datetime.now(timezone.utc) - last).total_seconds()
    return row["session_id"] if age <= max_age_s else None


def reopen_session(session_id: str) -> None:
    """Make a (warm/closed) session the live thread again."""
    now = datetime.now(timezone.utc).isoformat()
    with _connect() as conn:
        conn.execute("UPDATE sessions SET status = 'open', last_active_at = ? WHERE session_id = ?",
                     (now, session_id))


def delete_empty_session(session_id: str) -> bool:
    """Drop a session row that never got a turn (e.g. replaced by hello:new)."""
    with _connect() as conn:
        n = conn.execute("SELECT COUNT(*) FROM turns WHERE session_id = ?", (session_id,)).fetchone()[0]
        if n:
            return False
        conn.execute("DELETE FROM sessions WHERE session_id = ?", (session_id,))
    return True


def get_recent_sessions(limit: int = 5) -> list[str]:
    with _connect() as conn:
        rows = conn.execute(
            """SELECT session_id
               FROM turns
               GROUP BY session_id
               ORDER BY MAX(created_at) DESC
               LIMIT ?""",
            (limit,),
        ).fetchall()
    return [row["session_id"] for row in rows]


def _forget_profile_derived(conn: sqlite3.Connection, turn_ids: list, since: str | None = None) -> dict:
    """SA-PM1 H3: profile items / evidence / history / signals derived from turns that are about to be deleted go with them.
    The second sanctioned edge into hub.personal (see tests/personal/test_pm0304_guard.py): it only DELETES rows and reads no
    profile text. Returns counts (empty when the profile schema is absent)."""
    try:
        from hub.personal import store as _profile
        return _profile.forget_derived(conn, turn_ids, since=since)
    except sqlite3.Error as e:   # schema missing on an old database: nothing derived to remove
        log.debug("profile forget skipped: %s", type(e).__name__)
        return {}


def delete_conversation(session_id: str) -> int:
    """Delete a conversation's turns; when there were any, also its session row and activity."""
    with _connect() as conn:
        _forget_profile_derived(conn, [r["id"] for r in conn.execute(
            "SELECT id FROM turns WHERE session_id = ?", (session_id,))])     # SA-PM1 H3 (before the turns go)
        cur = conn.execute("DELETE FROM turns WHERE session_id = ?", (session_id,))
        n = cur.rowcount
        if n:
            conn.execute("DELETE FROM sessions WHERE session_id = ?", (session_id,))
            conn.execute("DELETE FROM activity WHERE session_id = ?", (session_id,))
    try:   # TL-02: attachments die with their conversation (never raises)
        from hub import attachments
        attachments.delete_conversation(session_id)
    except Exception:  # noqa: BLE001
        pass
    if n:
        try:   # SA-AUT3 F2: loops / self-eval rows / flags derived from that conversation go with it
            from hub.persona import loops
            loops.forget_session(session_id)
        except Exception:  # noqa: BLE001
            pass
    return n


PURGED_TURN = "[attachment content purged]"


def scrub_attachment_turns(att_ids: list[str] | None = None) -> int:
    """TL-02 M2: remove extracted attachment text that an OLDER hub version persisted. New rows already hold only a
    count placeholder; this scrubs (a) ``attachment_read`` tool turns that mention one of ``att_ids`` and (b) any
    ``attachment_read`` step_result activity row whose title is not the content-free ``read <label>: N chars`` form.
    Returns the number of rows changed. Never raises."""
    changed = 0
    try:
        with _connect() as conn:
            for att_id in att_ids or []:
                cur = conn.execute(
                    "UPDATE turns SET content = ? WHERE role = 'tool' AND tool_name = 'attachment_read' "
                    "AND content != ? AND content NOT LIKE '[attachment %' AND instr(content, ?) > 0",
                    (PURGED_TURN, PURGED_TURN, att_id))
                changed += cur.rowcount
            cur = conn.execute(
                "UPDATE activity SET title = 'attachment_read result (content not kept)', detail = NULL "
                "WHERE tool = 'attachment_read' AND kind = 'step_result' AND title NOT LIKE 'read %' "
                "AND title NOT LIKE 'attachment_read %'")
            changed += cur.rowcount
    except sqlite3.Error as e:
        log.warning("attachment turn scrub failed: %s", type(e).__name__)
    return changed


def is_test_session(session_id: str) -> bool:
    """True for a live-device-check thread (label starts with LIVE-TEST): no summaries,
    labels or fact extraction are derived from it."""
    try:
        sess = get_session(session_id)
    except sqlite3.Error:
        return False
    label = (sess or {}).get("label")
    return isinstance(label, str) and label.startswith("LIVE-TEST")


def label_session(session_id: str, label: str) -> None:
    """Set the label for a session."""
    with _connect() as conn:
        conn.execute(
            "UPDATE sessions SET label = ? WHERE session_id = ?",
            (label, session_id),
        )


def close_session(session_id: str, summary: str | None = None) -> None:
    """Close a session and optionally set its summary."""
    from hub.agent import taint
    taint.clear(session_id)  # injected-content taint doesn't outlive the session
    now = datetime.now(timezone.utc).isoformat()
    with _connect() as conn:
        conn.execute(
            """UPDATE sessions
               SET status = 'closed', summary = ?, last_active_at = ?
               WHERE session_id = ?""",
            (summary, now, session_id),
        )


def set_session_warm(session_id: str) -> None:
    """Mark a session as warm (user stepped away but resumable)."""
    now = datetime.now(timezone.utc).isoformat()
    with _connect() as conn:
        conn.execute(
            """UPDATE sessions
               SET status = 'warm', last_active_at = ?
               WHERE session_id = ?""",
            (now, session_id),
        )


def update_session_last_active(session_id: str) -> None:
    """Update the last_active_at timestamp for a session."""
    now = datetime.now(timezone.utc).isoformat()
    with _connect() as conn:
        conn.execute(
            "UPDATE sessions SET last_active_at = ? WHERE session_id = ?",
            (now, session_id),
        )


def get_session(session_id: str) -> dict | None:
    """Get session metadata by ID."""
    with _connect() as conn:
        row = conn.execute(
            "SELECT * FROM sessions WHERE session_id = ?",
            (session_id,),
        ).fetchone()
    return dict(row) if row else None


def search_sessions(query: str, limit: int = 5) -> list[dict]:
    """Keyword search across label + summary of non-open sessions."""
    terms = query.lower().split()
    with _connect() as conn:
        rows = conn.execute(
            """SELECT session_id, label, summary, status, last_active_at
               FROM sessions
               WHERE status IN ('warm', 'closed')
               ORDER BY last_active_at DESC""",
        ).fetchall()

    scored = []
    for row in rows:
        text = ""
        if row["label"]:
            text += row["label"].lower()
        if row["summary"]:
            text += " " + row["summary"].lower()
        hits = sum(1 for t in terms if t in text)
        if hits > 0:
            scored.append((hits, dict(row)))

    scored.sort(key=lambda x: x[0], reverse=True)
    return [s[1] for s in scored[:limit]]


# ---------------------------------------------------------------------------------------------------------------
# Memory receipts (R3-07): which fact IDs were injected into each turn's prompt. IDs only, never text.

def _init_turn_facts(conn: sqlite3.Connection) -> None:
    conn.execute("""CREATE TABLE IF NOT EXISTS turn_facts (
        id         INTEGER PRIMARY KEY AUTOINCREMENT,
        session_id TEXT NOT NULL,
        batch      TEXT NOT NULL,
        fact_id    INTEGER,
        created_at TEXT NOT NULL)""")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_turn_facts_session ON turn_facts(session_id, id)")


def record_turn_facts(session_id: str, fact_ids: list[int]) -> None:
    """One batch per answered turn. An empty batch still writes a marker row so "the last turn" never reads an
    older turn's facts. Off-the-record turns call this with ``[]``."""
    import uuid
    batch, now = uuid.uuid4().hex, _now()
    ids = sorted({int(i) for i in fact_ids}) or [None]
    with _connect() as conn:
        _init_turn_facts(conn)
        conn.executemany("INSERT INTO turn_facts(session_id, batch, fact_id, created_at) VALUES (?,?,?,?)",
                         [(session_id, batch, i, now) for i in ids])
        conn.execute("DELETE FROM turn_facts WHERE id <= (SELECT MAX(id) FROM turn_facts) - 5000")


def turn_facts(session_id: str) -> list[dict]:
    """Facts injected into the LAST answered turn of ``session_id``, with provenance. Archived, deleted, expired
    and quality-suspect facts are dropped (a receipt never reveals what the prompt builder would not inject)."""
    from hub import memory_quality as mq
    with _connect() as conn:
        _init_turn_facts(conn)
        last = conn.execute("SELECT batch FROM turn_facts WHERE session_id = ? ORDER BY id DESC LIMIT 1",
                            (session_id,)).fetchone()
        if not last:
            return []
        rows = conn.execute(
            f"""SELECT f.id, f.content, f.sensitive, f.tier, f.source, f.created_at, f.source_turn_id,
                       t.created_at AS turn_at, t.device AS device
                FROM turn_facts tf JOIN facts f ON f.id = tf.fact_id
                LEFT JOIN turns t ON t.id = f.source_turn_id
                WHERE tf.batch = ? AND f.tier != 'archive' AND (f.expires_at IS NULL OR f.expires_at > ?)
                ORDER BY f.importance DESC, f.id""", (last["batch"], _now())).fetchall()
    return [dict(r) for r in rows if mq.suspect_reason(r["content"]) is None]


def archive_fact(fact_id: int) -> bool:
    """Receipt "forget that" / "that's outdated": move to ``archive`` (kept for the Privacy center, never injected)."""
    return update_fact(int(fact_id), tier="archive")


def last_confirmation(session_id: str) -> dict | None:
    """The most recent confirmation request of this session as ``{tool, reason}`` (for the "why did you ask" answer)."""
    with _connect() as conn:
        row = conn.execute("SELECT tool, data FROM activity WHERE session_id = ? AND kind = 'confirmation_requested' "
                           "ORDER BY ts DESC LIMIT 1", (session_id,)).fetchone()
    if not row:
        return None
    try:
        reasons = json.loads(row["data"] or "{}").get("reasons") or []
    except (TypeError, ValueError):
        reasons = []
    reason = "tainted" if any("taint" in str(r) for r in reasons) else None
    return {"tool": row["tool"], "reason": reason, "taint_source": None}
