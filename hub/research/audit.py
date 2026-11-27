"""Research audit log (design 3.8): one row per research request, owner-viewable, no fetched content.

Stored per request: time, subject tier, decision, stated purpose (redacted), reason codes, drift
events, source *domains* contacted, egress classes, query count, outcome. Never page text, never
raw queries, never the request text. SQLite, migration-safe (CREATE IF NOT EXISTS + additive
``_add_column`` + a ``schema_version`` row), append-only apart from retention pruning and the one
``finish`` update that fills in outcome/sources after the work ran.

Not the live ``iris.db``: callers pass a path (tests use a temp file); the default is
``<data_dir>/research_audit.db``.

Owner-facing entry points for the API/UI: ``AuditLog.list_requests``, ``AuditLog.summary``,
``AuditLog.get_retention_days`` / ``set_retention_days``.
"""
from __future__ import annotations

import json
import logging
import re
import sqlite3
import threading
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Sequence
from urllib.parse import urlsplit

log = logging.getLogger("iris.research.audit")

SCHEMA_VERSION = 2
DEFAULT_RETENTION_DAYS = 365
MIN_RETENTION_DAYS = 1
MAX_RETENTION_DAYS = 3650
PURPOSE_MAX = 200

_REDACT = (
    (re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+"), "[email]"),
    (re.compile(r"\+?\(?\d[\d\s().-]{7,}\d"), "[number]"),
    (re.compile(r"https?://\S+"), "[url]"),
)

_COLUMNS = {
    "request_id": "TEXT", "ts": "TEXT NOT NULL", "actor": "TEXT", "pillar": "TEXT", "tier": "TEXT NOT NULL",
    "action": "TEXT", "purpose_code": "TEXT", "purpose_text": "TEXT", "reasons": "TEXT",
    "drift_events": "INTEGER NOT NULL DEFAULT 0", "drift_kinds": "TEXT", "sources": "TEXT", "egress": "TEXT",
    "queries_sent": "INTEGER NOT NULL DEFAULT 0", "outcome": "TEXT",
}


def redact(text: str | None, limit: int = PURPOSE_MAX) -> str:
    out = text or ""
    for pat, rep in _REDACT:
        out = pat.sub(rep, out)
    return re.sub(r"\s+", " ", out).strip()[:limit]


def _domains(sources: Iterable[str] | None) -> list[str]:
    seen: list[str] = []
    for s in sources or ():
        s = str(s).strip()
        host = (urlsplit(s if "//" in s else f"//{s}").hostname or "").lower()
        if host and host not in seen:
            seen.append(host)
    return seen[:50]


def default_path() -> Path:
    from hub import paths
    return paths.data_dir() / "research_audit.db"


class AuditLog:
    def __init__(self, path: str | Path | None = None, *, clock: Callable[[], datetime] | None = None) -> None:
        self.path = Path(path) if path is not None else default_path()
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._lock = threading.Lock()
        self.migrate()

    # ------------------------------------------------------------ storage
    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.path))
        conn.row_factory = sqlite3.Row
        return conn

    def migrate(self) -> None:
        """Idempotent: safe on a fresh file, an old-schema file and a current file."""
        with self._lock, self._connect() as conn:
            conn.execute("CREATE TABLE IF NOT EXISTS audit_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
            conn.execute("CREATE TABLE IF NOT EXISTS research_audit (id INTEGER PRIMARY KEY AUTOINCREMENT)")
            have = {r["name"] for r in conn.execute("PRAGMA table_info(research_audit)").fetchall()}
            for col, decl in _COLUMNS.items():
                if col not in have:
                    # NOT NULL without default cannot be added to a populated table: relax for ALTER
                    conn.execute(f"ALTER TABLE research_audit ADD COLUMN {col} "
                                 f"{decl.replace('NOT NULL', '') if 'DEFAULT' not in decl else decl}")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_research_audit_ts ON research_audit(ts)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_research_audit_tier ON research_audit(tier)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_research_audit_req ON research_audit(request_id)")
            conn.execute("INSERT OR REPLACE INTO audit_meta(key, value) VALUES ('schema_version', ?)", (str(SCHEMA_VERSION),))
            conn.execute("INSERT OR IGNORE INTO audit_meta(key, value) VALUES ('retention_days', ?)",
                         (str(DEFAULT_RETENTION_DAYS),))

    # ------------------------------------------------------------ retention
    def get_retention_days(self) -> int:
        with self._connect() as conn:
            row = conn.execute("SELECT value FROM audit_meta WHERE key='retention_days'").fetchone()
        try:
            return max(MIN_RETENTION_DAYS, min(MAX_RETENTION_DAYS, int(row["value"])))
        except (TypeError, ValueError, KeyError):
            return DEFAULT_RETENTION_DAYS

    def set_retention_days(self, days: int) -> int:
        if isinstance(days, bool) or not isinstance(days, int) or not MIN_RETENTION_DAYS <= days <= MAX_RETENTION_DAYS:
            raise ValueError(f"retention must be an integer {MIN_RETENTION_DAYS}-{MAX_RETENTION_DAYS} days")
        with self._lock, self._connect() as conn:
            conn.execute("INSERT OR REPLACE INTO audit_meta(key, value) VALUES ('retention_days', ?)", (str(days),))
        return self.prune()

    def prune(self, now: datetime | None = None) -> int:
        """Delete rows older than the retention setting. Returns how many were removed."""
        cutoff = ((now or self._clock()) - timedelta(days=self.get_retention_days())).isoformat()
        with self._lock, self._connect() as conn:
            return conn.execute("DELETE FROM research_audit WHERE ts < ?", (cutoff,)).rowcount

    # ------------------------------------------------------------ write
    def record(self, *, tier: str, action: str, actor: str = "owner", pillar: str = "deep_search",
               request_id: str | None = None, purpose_code: str | None = None, purpose_text: str | None = None,
               reasons: Sequence[str] = (), drift_events: int = 0, drift_kinds: Sequence[str] = (),
               sources: Iterable[str] | None = None, egress: Sequence[str] = (), queries_sent: int = 0,
               outcome: str | None = None) -> str:
        rid = request_id or uuid.uuid4().hex[:16]
        with self._lock, self._connect() as conn:
            conn.execute(
                """INSERT INTO research_audit (request_id, ts, actor, pillar, tier, action, purpose_code, purpose_text,
                   reasons, drift_events, drift_kinds, sources, egress, queries_sent, outcome)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (rid, self._clock().isoformat(), actor, pillar, tier, action, purpose_code,
                 redact(purpose_text) or None, json.dumps(list(reasons)), int(drift_events),
                 json.dumps(list(drift_kinds)), json.dumps(_domains(sources)), json.dumps(list(egress)),
                 int(queries_sent), outcome))
        return rid

    def finish(self, request_id: str, *, outcome: str, sources: Iterable[str] | None = None,
               egress: Sequence[str] | None = None, queries_sent: int | None = None) -> bool:
        """Fill in what the work actually did (domains only, never content). Returns False if unknown id."""
        sets, args = ["outcome=?"], [outcome]
        if sources is not None:
            sets.append("sources=?"); args.append(json.dumps(_domains(sources)))
        if egress is not None:
            sets.append("egress=?"); args.append(json.dumps(list(egress)))
        if queries_sent is not None:
            sets.append("queries_sent=?"); args.append(int(queries_sent))
        args.append(request_id)
        with self._lock, self._connect() as conn:
            return conn.execute(f"UPDATE research_audit SET {', '.join(sets)} WHERE request_id=?", args).rowcount > 0

    # ------------------------------------------------------------ read (owner-viewable)
    @staticmethod
    def _row(r: sqlite3.Row) -> dict[str, Any]:
        d = dict(r)
        for k in ("reasons", "drift_kinds", "sources", "egress"):
            try:
                d[k] = json.loads(d.get(k) or "[]")
            except (TypeError, ValueError):
                d[k] = []
        return d

    def list_requests(self, *, limit: int = 100, offset: int = 0, tier: str | None = None,
                      action: str | None = None, since: str | None = None, person_lookups_only: bool = False) -> list[dict]:
        """Newest first. ``person_lookups_only`` = the "every person lookup IRIS did" view."""
        where, args = [], []
        if tier:
            where.append("tier=?"); args.append(tier)
        if action:
            where.append("action=?"); args.append(action)
        if since:
            where.append("ts>=?"); args.append(since)
        if person_lookups_only:
            where.append("tier IN ('purpose_bound_professional','declined')")
        sql = "SELECT * FROM research_audit" + (" WHERE " + " AND ".join(where) if where else "") + \
              " ORDER BY ts DESC, id DESC LIMIT ? OFFSET ?"
        args += [max(1, min(int(limit), 1000)), max(0, int(offset))]
        with self._connect() as conn:
            return [self._row(r) for r in conn.execute(sql, args).fetchall()]

    def summary(self) -> dict[str, Any]:
        with self._connect() as conn:
            rows = conn.execute("SELECT tier, action, COUNT(*) AS n FROM research_audit GROUP BY tier, action").fetchall()
            total = conn.execute("SELECT COUNT(*) AS n FROM research_audit").fetchone()["n"]
        return {"total": total, "retention_days": self.get_retention_days(),
                "by_tier_action": [{"tier": r["tier"], "action": r["action"], "count": r["n"]} for r in rows]}
