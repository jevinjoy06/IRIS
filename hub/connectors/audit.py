"""Connector audit log: every connector call (who / what / when / ok), arguments redacted.

Stored in the hub database table ``connector_audit``. Payloads are never stored raw: strings are redacted
(hub.logs), long values truncated, and only a size is kept for results. Never raises into a tool call.
"""
from __future__ import annotations

import json
import logging
import time
from datetime import datetime, timezone

from hub import logs, memory

log = logging.getLogger("iris.connectors.audit")

_MAX_STR = 200
_MAX_ARGS = 1500
_ready: set[str] = set()


def _conn():
    conn = memory._connect()
    key = str(memory._db_path())
    if key not in _ready:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS connector_audit (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts REAL NOT NULL,
                day TEXT NOT NULL,
                connector TEXT NOT NULL,
                tool TEXT NOT NULL,
                cap TEXT NOT NULL,
                actor TEXT NOT NULL,
                session_id TEXT,
                decision TEXT NOT NULL,
                ok INTEGER NOT NULL,
                error TEXT,
                args TEXT,
                result_size INTEGER
            )""")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_connector_audit_c ON connector_audit(connector, day)")
        conn.commit()
        _ready.add(key)
    return conn


def _shrink(obj, depth: int = 0):
    if isinstance(obj, str):
        s = logs.redact(obj)
        return s if len(s) <= _MAX_STR else s[:_MAX_STR] + f"...[{len(s)} chars]"
    if isinstance(obj, dict) and depth < 4:
        return {str(k)[:60]: _shrink(v, depth + 1) for k, v in list(obj.items())[:30]}
    if isinstance(obj, (list, tuple)) and depth < 4:
        return [_shrink(v, depth + 1) for v in list(obj)[:20]]
    if isinstance(obj, (int, float, bool)) or obj is None:
        return obj
    return str(type(obj).__name__)


def redact_args(args) -> str:
    try:
        text = json.dumps(_shrink(args), ensure_ascii=True, default=str)
    except Exception:  # noqa: BLE001
        text = "{}"
    return text if len(text) <= _MAX_ARGS else text[:_MAX_ARGS] + "...[truncated]"


def today() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def record(connector: str, tool: str, *, cap: str, actor: str = "agent", session_id: str | None = None,
           decision: str = "ALLOW", ok: bool, error: str | None = None, args=None, result_size: int = 0) -> None:
    try:
        err = logs.redact(error)[:300] if error else None
        with _conn() as conn:
            conn.execute(
                "INSERT INTO connector_audit (ts, day, connector, tool, cap, actor, session_id, decision, ok, error,"
                " args, result_size) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (time.time(), today(), connector, tool, cap, actor, session_id, decision, int(bool(ok)), err,
                 redact_args(args or {}), int(result_size)))
    except Exception as e:  # noqa: BLE001 - audit trouble must not break the call (but is logged)
        log.warning("connector audit write failed: %s", type(e).__name__)


def recent(limit: int = 100, connector: str | None = None) -> list[dict]:
    limit = max(1, min(int(limit), 500))
    try:
        with _conn() as conn:
            if connector:
                rows = conn.execute("SELECT * FROM connector_audit WHERE connector=? ORDER BY id DESC LIMIT ?",
                                    (connector, limit)).fetchall()
            else:
                rows = conn.execute("SELECT * FROM connector_audit ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
    except Exception as e:  # noqa: BLE001
        log.warning("connector audit read failed: %s", type(e).__name__)
        return []
    out = []
    for r in rows:
        d = dict(r)
        d["ok"] = bool(d["ok"])
        out.append(d)
    return out


def count_today(connector: str, *, writes_only: bool = False) -> int:
    """Calls (or writes) that actually reached the provider today (ALLOW decisions)."""
    try:
        q = "SELECT COUNT(*) FROM connector_audit WHERE connector=? AND day=? AND decision='ALLOW'"
        if writes_only:
            q += " AND cap='write'"
        with _conn() as conn:
            return int(conn.execute(q, (connector, today())).fetchone()[0])
    except Exception as e:  # noqa: BLE001
        log.warning("connector audit count failed: %s", type(e).__name__)
        return 0
