"""Egress ledger: every outbound request IRIS makes on the owner's behalf, by domain, tool, bytes and time.

Sources: ``record()`` (one line each in web_fetch / web_search / http_request) and the connector audit log
(``hub.connectors.audit``). Only the host name is stored, never the path or query. ``record`` never raises: a
ledger fault must not break a tool call.
"""
from __future__ import annotations

import logging
import time
from urllib.parse import urlsplit

from hub import memory

log = logging.getLogger("iris.privacy.egress")

_SCHEMA = """CREATE TABLE IF NOT EXISTS egress_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL NOT NULL, domain TEXT NOT NULL, tool TEXT NOT NULL,
    bytes INTEGER NOT NULL DEFAULT 0, ok INTEGER NOT NULL DEFAULT 1)"""
_ready: set[str] = set()


def _conn():
    conn = memory._connect()
    key = str(memory._db_path())
    if key not in _ready:
        conn.execute(_SCHEMA)
        conn.execute("CREATE INDEX IF NOT EXISTS idx_egress_ts ON egress_events(ts)")
        conn.commit()
        _ready.add(key)
    return conn


def domain_of(target: object) -> str:
    """The lower-case host of a URL or bare host name; '' when there is none. No path, query or credentials."""
    if not isinstance(target, str) or not target.strip():
        return ""
    t = target.strip()
    try:
        host = urlsplit(t if "://" in t else "//" + t).hostname or ""
    except ValueError:
        return ""
    return host.lower()[:253]


def record(domain: object, nbytes: object, tool: str, ok: bool = True) -> None:
    """Append one ledger line. ``domain`` may be a URL (reduced to its host). Never raises."""
    try:
        host = domain_of(domain)
        if not host:
            return
        n = int(nbytes) if isinstance(nbytes, (int, float)) and not isinstance(nbytes, bool) else 0
        conn = _conn()
        try:
            with conn:
                conn.execute("INSERT INTO egress_events (ts, domain, tool, bytes, ok) VALUES (?,?,?,?,?)",
                             (time.time(), host, str(tool)[:60], max(0, n), int(bool(ok))))
        finally:
            conn.close()
    except Exception as e:  # noqa: BLE001 - the ledger must never break a tool call
        log.warning("egress ledger write failed: %s", type(e).__name__)


def _connector_rows(since: float, limit: int) -> list[dict]:
    from hub.connectors import audit
    out = []
    for r in audit.recent(limit):
        if r.get("decision") != "ALLOW" or float(r.get("ts") or 0) < since:
            continue
        out.append({"ts": float(r["ts"]), "domain": f"connector:{r['connector']}", "tool": r["tool"],
                    "bytes": int(r.get("result_size") or 0), "ok": bool(r.get("ok")), "source": "connector"})
    return out


def ledger(limit: int = 200, since: float = 0.0) -> list[dict]:
    """Newest first: web/http requests plus allowed connector calls."""
    limit = max(1, min(int(limit), 1000))
    try:
        conn = _conn()
        try:
            rows = conn.execute("SELECT ts, domain, tool, bytes, ok FROM egress_events WHERE ts >= ? "
                                "ORDER BY id DESC LIMIT ?", (since, limit)).fetchall()
        finally:
            conn.close()
    except Exception as e:  # noqa: BLE001
        log.warning("egress ledger read failed: %s", type(e).__name__)
        rows = []
    out = [{"ts": r["ts"], "domain": r["domain"], "tool": r["tool"], "bytes": r["bytes"], "ok": bool(r["ok"]),
            "source": "web"} for r in rows]
    out += _connector_rows(since, limit)
    out.sort(key=lambda e: e["ts"], reverse=True)
    return out[:limit]


def summary(since: float = 0.0) -> list[dict]:
    """Per domain and tool: calls, bytes, last time. Biggest talkers first."""
    agg: dict[tuple[str, str], dict] = {}
    for e in ledger(1000, since):
        a = agg.setdefault((e["domain"], e["tool"]), {"domain": e["domain"], "tool": e["tool"], "calls": 0,
                                                      "bytes": 0, "last_ts": 0.0})
        a["calls"] += 1
        a["bytes"] += e["bytes"]
        a["last_ts"] = max(a["last_ts"], e["ts"])
    return sorted(agg.values(), key=lambda a: (-a["calls"], a["domain"]))
