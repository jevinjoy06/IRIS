"""Per-turn trace records (OP-01): where did the time go in one turn.

A :class:`TurnTrace` lives in a contextvar for the duration of ``brain.process_turn``;
``with trace.span("triage"):`` records a named, timed span. One row per turn is written
at the end to ``turn_traces`` (spans as JSON). Spans hold names, sizes and timings only,
never prompt or tool text; every attribute is truncated and passed through ``logs.redact``.

Read it with ``python -m hub trace --last 20 | --stats | --slow 10`` (works with the hub
down) or ``GET /api/traces`` (auth). Tracing never raises into a turn.
"""
from __future__ import annotations

import contextlib
import contextvars
import json
import logging
import os
import sqlite3
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from hub import logs

log = logging.getLogger("iris.trace")

RETENTION_DAYS = 14
RETENTION_ROWS = 20_000
MAX_SPANS = 200
MAX_ATTR_CHARS = 120
MAX_ATTRS = 12

_SCHEMA = """
CREATE TABLE IF NOT EXISTS turn_traces (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id    TEXT,
    turn          INTEGER,
    started_at    TEXT NOT NULL,
    mode          TEXT,
    triage        TEXT,
    served_by     TEXT,
    outcome       TEXT,
    total_ms      INTEGER,
    prompt_tokens INTEGER,
    eval_tokens   INTEGER,
    spans         TEXT NOT NULL DEFAULT '[]'
);
CREATE INDEX IF NOT EXISTS idx_turn_traces_started ON turn_traces(started_at);
"""


def enabled() -> bool:
    return os.environ.get("IRIS_TRACE", "1").strip().lower() not in ("0", "false", "no", "off")


def _clean_attrs(attrs: dict) -> dict:
    out: dict = {}
    for k, v in list(attrs.items())[:MAX_ATTRS]:
        key = str(k)[:40]
        if isinstance(v, bool) or v is None or isinstance(v, (int, float)):
            out[key] = v
        else:
            out[key] = logs.redact(str(v)[:MAX_ATTR_CHARS])
    return out


@dataclass
class TurnTrace:
    session_id: str | None = None
    turn: int = 0
    mode: str = "text"
    triage: str | None = None
    served_by: str | None = None
    outcome: str = "ok"
    prompt_tokens: int = 0
    eval_tokens: int = 0
    spans: list[dict] = field(default_factory=list)
    _t0: float = field(default_factory=time.monotonic)
    started_at: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat(timespec="seconds"))

    def add_span(self, name: str, start: float, end: float, attrs: dict | None = None) -> None:
        if len(self.spans) >= MAX_SPANS:
            return
        self.spans.append({"name": str(name)[:60], "start_ms": round((start - self._t0) * 1000),
                           "dur_ms": max(0, round((end - start) * 1000)),
                           "attrs": _clean_attrs(attrs or {})})

    def total_ms(self) -> int:
        return round((time.monotonic() - self._t0) * 1000)


_current: contextvars.ContextVar[TurnTrace | None] = contextvars.ContextVar("iris_turn_trace", default=None)


def current() -> TurnTrace | None:
    return _current.get()


def begin(session_id: str | None, turn: int, mode: str = "text"):
    """Start a trace for this task context. Returns ``(trace, token)`` for :func:`finish`."""
    tr = TurnTrace(session_id=session_id, turn=int(turn or 0), mode=mode)
    return tr, _current.set(tr)


@contextlib.contextmanager
def span(name: str, **attrs):
    """Time a block. Exceptions still close the span (and propagate). No-op without a trace."""
    tr = _current.get()
    if tr is None:
        yield
        return
    t = time.monotonic()
    try:
        yield
    except BaseException as e:
        attrs["error"] = type(e).__name__
        raise
    finally:
        tr.add_span(name, t, time.monotonic(), attrs)


def record_span(name: str, dur_s: float, **attrs) -> None:
    """Record an already-measured span that ended now (model_swap, tool, fallback). No-op without a trace."""
    tr = _current.get()
    if tr is None:
        return
    end = time.monotonic()
    tr.add_span(name, end - max(0.0, float(dur_s)), end, attrs)


def annotate(**fields) -> None:
    """Set turn-level fields (triage, served_by, mode) on the current trace."""
    tr = _current.get()
    if tr is None:
        return
    for k, v in fields.items():
        if k in ("triage", "served_by", "mode", "outcome"):
            setattr(tr, k, None if v is None else str(v)[:80])


def record_fast_path(session_id: str | None, matched_by: str, slots: dict | None, *, mode: str = "text",
                     dur_s: float = 0.0, ok: bool = True, tool: str | None = None) -> None:
    """P04b: a turn answered by the deterministic command layer never enters ``brain.process_turn``, so it records its
    own one-span trace: ``triage = "intent"``, span ``fast_path`` with ``matched_by`` (``intent:<id>``), the parsed slot
    values and the tool. Slot values are numbers or an exact app name (intents.py guarantees it); everything still goes
    through ``_clean_attrs`` (truncate + redact). Never raises."""
    if not enabled():
        return
    try:
        tr = TurnTrace(session_id=session_id, mode=mode if mode in ("text", "voice") else "text", triage="intent",
                       outcome="ok" if ok else "failed")
        attrs = {"matched_by": str(matched_by)[:60], "ok": bool(ok)}
        if tool:
            attrs["tool"] = tool
        for k, v in list((slots or {}).items())[:6]:
            attrs["slot_" + str(k)[:30]] = v
        end = time.monotonic()
        tr.add_span("fast_path", end - max(0.0, float(dur_s)), end, attrs)
        from hub import memory
        conn = memory._connect()
        try:
            save(conn, tr)
        finally:
            conn.close()
    except Exception as e:  # noqa: BLE001 - observability only
        log.info("fast-path trace not saved: %s", e)


def add_tokens(prompt: int = 0, eval_: int = 0) -> None:
    tr = _current.get()
    if tr is not None:
        tr.prompt_tokens += max(0, int(prompt or 0))
        tr.eval_tokens += max(0, int(eval_ or 0))


def init_tables(conn: sqlite3.Connection) -> None:
    conn.executescript(_SCHEMA)


def save(conn: sqlite3.Connection, tr: TurnTrace) -> int:
    init_tables(conn)
    cur = conn.execute(
        "INSERT INTO turn_traces(session_id, turn, started_at, mode, triage, served_by, outcome,"
        " total_ms, prompt_tokens, eval_tokens, spans) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        (tr.session_id, tr.turn, tr.started_at, tr.mode, tr.triage, tr.served_by, tr.outcome,
         tr.total_ms(), tr.prompt_tokens, tr.eval_tokens, json.dumps(tr.spans)))
    purge(conn)
    conn.commit()
    return int(cur.lastrowid)


def purge(conn: sqlite3.Connection, now: datetime | None = None) -> None:
    cutoff = ((now or datetime.now(timezone.utc)) - timedelta(days=RETENTION_DAYS)).isoformat(timespec="seconds")
    conn.execute("DELETE FROM turn_traces WHERE started_at < ?", (cutoff,))
    conn.execute("DELETE FROM turn_traces WHERE id <= (SELECT MAX(id) FROM turn_traces) - ?", (RETENTION_ROWS,))


def finish(token, tr: TurnTrace, outcome: str = "ok") -> None:
    """End the trace and persist it. Never raises: observability must not break a turn."""
    try:
        tr.outcome = outcome
        _current.reset(token)
    except (ValueError, RuntimeError) as e:  # reset from a different context
        log.debug("trace reset skipped: %s", e)
    if not enabled():
        return
    try:
        from hub import memory
        conn = memory._connect()
        try:
            save(conn, tr)
        finally:
            conn.close()
    except Exception as e:  # noqa: BLE001 - observability only
        log.info("trace not saved: %s", e)


# ------------------------------------------------------------------ reading
def _row(r) -> dict:
    d = dict(r)
    try:
        d["spans"] = json.loads(d.get("spans") or "[]")
    except (TypeError, ValueError):
        d["spans"] = []
    return logs.redact_obj(d)


def _select(conn: sqlite3.Connection, order: str, limit: int) -> list[dict]:
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(f"SELECT * FROM turn_traces ORDER BY {order} DESC LIMIT ?",
                            (max(1, min(int(limit), 500)),)).fetchall()
    except sqlite3.OperationalError:  # table not created yet
        return []
    return [_row(r) for r in rows]


def recent(conn: sqlite3.Connection, limit: int = 20) -> list[dict]:
    return _select(conn, "id", limit)


def last_for_session(conn: sqlite3.Connection, session_id: str) -> dict | None:
    """The newest saved trace of ``session_id`` (the previous turn, for the "why?" explainer), or None."""
    conn.row_factory = sqlite3.Row
    try:
        r = conn.execute("SELECT * FROM turn_traces WHERE session_id = ? ORDER BY id DESC LIMIT 1",
                         (session_id,)).fetchone()
    except sqlite3.OperationalError:
        return None
    return _row(r) if r else None


def slowest(conn: sqlite3.Connection, limit: int = 10) -> list[dict]:
    return _select(conn, "total_ms", limit)


def percentile(values: list[float], p: float) -> float:
    """Nearest-rank percentile; 0 for no data."""
    if not values:
        return 0.0
    s = sorted(values)
    rank = -(-p * len(s) // 100)  # ceil(p/100 * n)
    return float(s[max(0, min(len(s) - 1, int(rank) - 1))])


def parse_since(text: str | None) -> timedelta | None:
    """'24h', '7d', '30m' -> timedelta; None for empty. ValueError on junk."""
    if not text:
        return None
    t = text.strip().lower()
    units = {"m": 60, "h": 3600, "d": 86400}
    if len(t) < 2 or t[-1] not in units or not t[:-1].isdigit():
        raise ValueError(f"bad duration {text!r} (use 30m, 24h, 7d)")
    return timedelta(seconds=int(t[:-1]) * units[t[-1]])


def _pp(vals: list[float]) -> dict:
    return {"n": len(vals), "p50": percentile(vals, 50), "p95": percentile(vals, 95)}


def stats(conn: sqlite3.Connection, since: timedelta | None = None) -> dict:
    """p50/p95 total, per span name and per triage class."""
    conn.row_factory = sqlite3.Row
    q = "SELECT triage, total_ms, spans FROM turn_traces"
    args: tuple = ()
    if since is not None:
        q += " WHERE started_at >= ?"
        args = ((datetime.now(timezone.utc) - since).isoformat(timespec="seconds"),)
    try:
        rows = conn.execute(q, args).fetchall()
    except sqlite3.OperationalError:
        return {"turns": 0, "total": _pp([]), "stages": {}, "classes": {}}
    totals: list[float] = []
    stages: dict[str, list[float]] = {}
    classes: dict[str, list[float]] = {}
    for r in rows:
        totals.append(r["total_ms"] or 0)
        classes.setdefault(r["triage"] or "unknown", []).append(r["total_ms"] or 0)
        try:
            spans = json.loads(r["spans"] or "[]")
        except (TypeError, ValueError):
            spans = []
        for s in spans:
            stages.setdefault(str(s.get("name")), []).append(s.get("dur_ms") or 0)
    return {"turns": len(rows), "total": _pp(totals),
            "stages": {k: _pp(v) for k, v in sorted(stages.items())},
            "classes": {k: _pp(v) for k, v in sorted(classes.items())}}


def waterfall(tr: dict, width: int = 30) -> str:
    """ASCII waterfall for one trace dict (as returned by :func:`recent`)."""
    total = max(1, tr.get("total_ms") or 1)
    lines = [f"#{tr.get('id')} {tr.get('started_at')} turn={tr.get('turn')} {tr.get('triage') or '-'} "
             f"{tr.get('outcome')} total={tr.get('total_ms')}ms model={tr.get('served_by') or '-'}"]
    for s in tr.get("spans", []):
        off = min(width - 1, int(s.get("start_ms", 0) / total * width))
        ln = max(1, int(s.get("dur_ms", 0) / total * width))
        bar = " " * off + "#" * min(ln, width - off)
        lines.append(f"  {str(s.get('name')):<14}{s.get('dur_ms', 0):>7}ms |{bar:<{width}}|")
    return "\n".join(lines)
