"""Hash-chained, append-only audit log (design section 13.4).

    audit.record(actor, action, object_type, object_id, ...) -> seq
    i = audit.intent(action, ...)      # BEFORE an unattended side effect (invariant I4)
    audit.result(i, ok=True, ...)      # AFTER it; ``pending_intents()`` lists intents with no result (a crash)
    audit.verify() -> VerifyResult     # recomputes the chain; an edited, deleted or re-ordered row is detected

Each row stores ``prev_hash`` and ``hash = sha256(prev_hash | canonical row)``. The API only appends. This detects
tampering by the agent or by bugs; it does not claim to resist an attacker with local admin (same stance as
docs/AUTH.md). Table ``audit_log`` is created by ``init_tables`` (registered in ``runtime.COMPONENTS``) and lazily
by every function, so the CLI works with the hub down. Timestamps come from ``hub.clock`` (testbed-friendly).

REST for it (``/api/audit``, ``/api/audit/verify``) belongs to C11; the CLI (``python -m hub autonomy audit verify``)
is here.
"""
from __future__ import annotations

import hashlib
import json
import logging
import sqlite3
from dataclasses import dataclass
from typing import Any

from hub import clock as hub_clock
from hub import memory

log = logging.getLogger("iris.autonomy.audit")

GENESIS = "0" * 64
ACTORS = frozenset({"user", "iris", "system"})
DECISIONS = frozenset({"ALLOW", "ASK", "DENY"})
_MAX_STR = 500
_listeners: list = []
_MAX_DETAIL = 4000

_SCHEMA = """
CREATE TABLE IF NOT EXISTS audit_log (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    actor TEXT NOT NULL,
    action TEXT NOT NULL,
    object_type TEXT NOT NULL DEFAULT '',
    object_id TEXT NOT NULL DEFAULT '',
    initiator TEXT NOT NULL DEFAULT '',
    source TEXT NOT NULL DEFAULT '',
    taint TEXT NOT NULL DEFAULT '',
    decision TEXT NOT NULL DEFAULT '',
    grant_id TEXT NOT NULL DEFAULT '',
    level TEXT NOT NULL DEFAULT '',
    detail_json TEXT NOT NULL DEFAULT '{}',
    prev_hash TEXT NOT NULL,
    hash TEXT NOT NULL
)"""
_FIELDS = ("ts", "actor", "action", "object_type", "object_id", "initiator", "source", "taint", "decision",
           "grant_id", "level", "detail_json")


def init_tables(conn: sqlite3.Connection) -> None:
    conn.execute(_SCHEMA)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_audit_ts ON audit_log(ts)")


COMPONENT = {"name": "audit", "init_tables": init_tables}


def _clip(value: Any, depth: int = 0) -> Any:
    """Bound everything that lands in a row: long strings are cut, nesting is limited."""
    if isinstance(value, str):
        return value if len(value) <= _MAX_STR else value[:_MAX_STR] + "..."
    if isinstance(value, (int, float, bool)) or value is None:
        return value
    if depth >= 3:
        return str(value)[:_MAX_STR]
    if isinstance(value, dict):
        return {str(k)[:80]: _clip(v, depth + 1) for k, v in list(value.items())[:40]}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [_clip(v, depth + 1) for v in list(value)[:40]]
    return str(value)[:_MAX_STR]


def _digest(prev_hash: str, row: dict[str, Any]) -> str:
    body = json.dumps([row[f] for f in _FIELDS], ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(f"{prev_hash}|{body}".encode("utf-8")).hexdigest()


def record(actor: str, action: str, object_type: str = "", object_id: Any = "", *, initiator: str = "",
           source: str = "", taint: str = "", decision: str = "", grant_id: Any = "", level: Any = "",
           detail: "dict | None" = None) -> int:
    """Append one row and return its ``seq``. Raises ValueError on a malformed actor/decision/action."""
    if actor not in ACTORS:
        raise ValueError(f"audit actor must be one of {sorted(ACTORS)}")
    if not isinstance(action, str) or not action.strip():
        raise ValueError("audit action is required")
    if decision and decision not in DECISIONS:
        raise ValueError(f"audit decision must be one of {sorted(DECISIONS)} or empty")
    detail_json = json.dumps(_clip(detail or {}), ensure_ascii=False, sort_keys=True)
    if len(detail_json) > _MAX_DETAIL:
        detail_json = json.dumps({"truncated": detail_json[:_MAX_DETAIL // 2]})
    row = {
        "ts": hub_clock.get().now().isoformat(timespec="milliseconds"), "actor": actor, "action": action[:120],
        "object_type": str(object_type)[:60], "object_id": str(object_id)[:120], "initiator": str(initiator)[:40],
        "source": str(source)[:60], "taint": str(taint)[:20], "decision": decision, "grant_id": str(grant_id or "")[:60],
        "level": str(level if level is not None else "")[:10], "detail_json": detail_json,
    }
    conn = memory._connect()
    try:
        init_tables(conn)
        conn.execute("BEGIN IMMEDIATE")  # serialises writers so two rows can never share a prev_hash
        last = conn.execute("SELECT hash FROM audit_log ORDER BY seq DESC LIMIT 1").fetchone()
        prev = last["hash"] if last else GENESIS
        digest = _digest(prev, row)
        cur = conn.execute(
            f"INSERT INTO audit_log ({', '.join(_FIELDS)}, prev_hash, hash) VALUES ({', '.join('?' * len(_FIELDS))}, ?, ?)",
            (*[row[f] for f in _FIELDS], prev, digest))
        seq = int(cur.lastrowid)
        conn.commit()
        _notify(seq, row)
        return seq
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def add_listener(fn) -> None:
    """``fn(seq, row)`` after every committed row (the testbed trace uses it). A failing listener is ignored."""
    if fn not in _listeners:
        _listeners.append(fn)


def remove_listener(fn) -> None:
    if fn in _listeners:
        _listeners.remove(fn)


def _notify(seq: int, row: dict) -> None:
    for fn in list(_listeners):
        try:
            fn(seq, dict(row))
        except Exception:  # noqa: BLE001 - observers must never break the audit write
            log.exception("audit listener failed")


def intent(action: str, object_type: str = "", object_id: Any = "", **kw: Any) -> int:
    """The row written BEFORE an unattended side effect. Pair it with ``result``."""
    kw.setdefault("actor", "iris")
    actor = kw.pop("actor")
    return record(actor, f"intent:{action}", object_type, object_id, **kw)


def result(intent_seq: int, ok: bool, *, detail: "dict | None" = None) -> int:
    """The row written AFTER the side effect; references its intent row."""
    conn = memory._connect()
    try:
        init_tables(conn)
        row = conn.execute("SELECT * FROM audit_log WHERE seq = ?", (intent_seq,)).fetchone()
    finally:
        conn.close()
    if row is None or not str(row["action"]).startswith("intent:"):
        raise ValueError(f"audit seq {intent_seq} is not an intent row")
    return record(row["actor"], "result:" + str(row["action"])[len("intent:"):], row["object_type"], row["object_id"],
                  initiator=row["initiator"], source=row["source"], taint=row["taint"], grant_id=row["grant_id"],
                  detail={**(detail or {}), "intent_seq": intent_seq, "ok": bool(ok)})


def pending_intents() -> list[dict]:
    """Intent rows with no matching result row (work that may have been in flight when the hub died)."""
    conn = memory._connect()
    try:
        init_tables(conn)
        rows = conn.execute("SELECT * FROM audit_log WHERE action LIKE 'intent:%' ORDER BY seq").fetchall()
        done = {json.loads(r["detail_json"]).get("intent_seq")
                for r in conn.execute("SELECT detail_json FROM audit_log WHERE action LIKE 'result:%'")}
    finally:
        conn.close()
    return [_public(r) for r in rows if r["seq"] not in done]


def _public(row: sqlite3.Row) -> dict:
    out = {k: row[k] for k in ("seq", *_FIELDS)}
    try:
        out["detail"] = json.loads(out.pop("detail_json") or "{}")
    except json.JSONDecodeError:
        out["detail"] = {}
    return out


def recent(limit: int = 50, since: str | None = None) -> list[dict]:
    """Newest first. ``since`` is an ISO timestamp."""
    limit = max(1, min(int(limit), 500))
    conn = memory._connect()
    try:
        init_tables(conn)
        if since:
            rows = conn.execute("SELECT * FROM audit_log WHERE ts >= ? ORDER BY seq DESC LIMIT ?", (since, limit))
        else:
            rows = conn.execute("SELECT * FROM audit_log ORDER BY seq DESC LIMIT ?", (limit,))
        return [_public(r) for r in rows.fetchall()]
    finally:
        conn.close()


@dataclass
class VerifyResult:
    ok: bool
    count: int
    bad_seq: int | None = None
    reason: str = ""

    def as_dict(self) -> dict:
        return {"ok": self.ok, "count": self.count, "bad_seq": self.bad_seq, "reason": self.reason}


def verify() -> VerifyResult:
    """Walk the chain in seq order. A gap in ``seq`` (deleted row), an edited field or a broken link is reported."""
    conn = memory._connect()
    try:
        init_tables(conn)
        rows = conn.execute("SELECT * FROM audit_log ORDER BY seq").fetchall()
        top = conn.execute("SELECT seq FROM sqlite_sequence WHERE name = 'audit_log'").fetchone()
    finally:
        conn.close()
    if top is not None and (not rows or top["seq"] > rows[-1]["seq"]):
        return VerifyResult(False, len(rows), int(top["seq"]), "trailing row(s) were deleted")
    prev, expect_seq = GENESIS, None
    for r in rows:
        if expect_seq is not None and r["seq"] != expect_seq:
            return VerifyResult(False, len(rows), r["seq"], f"row(s) missing before seq {r['seq']}")
        if r["prev_hash"] != prev:
            return VerifyResult(False, len(rows), r["seq"], "chain link broken (a row was removed or re-ordered)")
        if _digest(prev, {f: r[f] for f in _FIELDS}) != r["hash"]:
            return VerifyResult(False, len(rows), r["seq"], "row contents do not match their hash (edited)")
        prev, expect_seq = r["hash"], r["seq"] + 1
    return VerifyResult(True, len(rows))
