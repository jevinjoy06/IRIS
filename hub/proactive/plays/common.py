"""Small helpers shared by plays: activity-row parsing and task summaries."""
from __future__ import annotations

from datetime import datetime
from typing import Any

FAILED_OUTCOMES = frozenset({"failed", "timed_out"})


def parse_ts(value: Any) -> datetime | None:
    """ISO string (as stored in the activity table) -> aware local datetime."""
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.astimezone()


def task_runs(rows: list[dict], since: datetime, until: datetime | None = None) -> list[dict]:
    """Finished tasks in (since, until]: [{task_id, title, outcome, failed, ts, duration_s, source, device}].

    ``rows`` are activity rows in any order. Duration comes from the matching task_started row."""
    started: dict[str, datetime] = {}
    meta: dict[str, dict] = {}
    for r in rows:
        if r.get("kind") == "task_started" and r.get("task_id"):
            ts = parse_ts(r.get("ts"))
            if ts:
                started[r["task_id"]] = ts
                meta[r["task_id"]] = r.get("data") or {}
    out = []
    for r in rows:
        if r.get("kind") not in ("task_finished", "task_failed"):
            continue
        ts = parse_ts(r.get("ts"))
        if ts is None or ts <= since or (until is not None and ts > until):
            continue
        data = r.get("data") or {}
        outcome = data.get("outcome") or ("done" if r["kind"] == "task_finished" else "failed")
        tid = r.get("task_id") or ""
        st = started.get(tid)
        out.append({
            "task_id": tid, "title": str(r.get("title") or "task"), "outcome": outcome,
            "failed": outcome in FAILED_OUTCOMES or r["kind"] == "task_failed", "ts": ts,
            "duration_s": (ts - st).total_seconds() if st else None,
            "source": (meta.get(tid) or {}).get("source", "user"), "device": r.get("device"),
        })
    out.sort(key=lambda t: t["ts"])
    return out


def human_duration(seconds: float) -> str:
    s = int(max(0, round(seconds)))
    if s < 60:
        return f"{s} seconds"
    m = s // 60
    if m < 60:
        return f"{m} minute{'s' if m != 1 else ''}"
    h, m = divmod(m, 60)
    return f"{h} hour{'s' if h != 1 else ''}" + (f" {m} min" if m else "")
