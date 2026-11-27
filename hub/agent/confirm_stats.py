"""Read-only statistics over confirmation activity rows (how often IRIS asks, why,
and how often the answer is yes). Used by ``python -m hub doctor`` and
``scripts/confirm_stats.py``. Opens SQLite read-only; never writes.
"""
from __future__ import annotations

import json
import re
import sqlite3
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path

_SINCE = re.compile(r"^\s*(\d+)\s*([smhd])\s*$", re.IGNORECASE)
_UNIT = {"s": 1, "m": 60, "h": 3600, "d": 86400}


def parse_since(text: str) -> float:
    """'24h' / '90m' / '7d' / '3600s' -> seconds. Raises ValueError otherwise."""
    m = _SINCE.match(text or "")
    if not m:
        raise ValueError(f"bad --since {text!r} (use e.g. 90m, 24h, 7d)")
    return int(m.group(1)) * _UNIT[m.group(2).lower()]


def _load(db_path: Path, since_s: float) -> list[tuple[str, str, dict]]:
    cutoff = (datetime.now(timezone.utc) - timedelta(seconds=since_s)).isoformat()
    uri = f"file:{Path(db_path).as_posix()}?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=5)
    try:
        rows = conn.execute(
            "SELECT kind, tool, data FROM activity WHERE kind IN "
            "('confirmation_requested','confirmation_resolved') AND ts >= ? ORDER BY ts",
            (cutoff,)).fetchall()
    finally:
        conn.close()
    out = []
    for kind, tool, data in rows:
        try:
            d = json.loads(data or "{}")
        except (TypeError, ValueError):
            d = {}
        out.append((kind, tool or d.get("tool") or "?", d if isinstance(d, dict) else {}))
    return out


def compute(db_path: Path, since_s: float = 86400) -> dict:
    """Aggregate. ``asked`` counts requests actually shown to a human decision
    (everything except auto_scope); approvals include scope grants."""
    rows = _load(db_path, since_s)
    requests: dict[str, dict] = {}
    resolved: dict[str, dict] = {}
    for kind, tool, d in rows:
        cid = d.get("confirm_id")
        if not cid:
            continue
        (requests if kind == "confirmation_requested" else resolved)[cid] = {**d, "tool": tool}
    by_reason: Counter = Counter()
    by_tool: Counter = Counter()
    approved_by_reason: Counter = Counter()
    approved_by_tool: Counter = Counter()
    decisions: Counter = Counter()
    asked = 0
    for cid, req in requests.items():
        res = resolved.get(cid, {})
        decision = res.get("decision", "unresolved")
        decisions[decision] += 1
        if decision == "auto_scope":
            continue
        asked += 1
        ok = decision == "approved"
        by_tool[req["tool"]] += 1
        approved_by_tool[req["tool"]] += ok
        for reason in req.get("reasons") or ["?"]:
            by_reason[reason] += 1
            approved_by_reason[reason] += ok
    by_rule: Counter = Counter()
    for r, n in by_reason.items():
        if r.startswith("rule:") and r not in ("rule:deny", "rule:error"):
            by_rule[r[5:]] = n
    return {
        "by_rule": dict(by_rule),
        "asked": asked, "approved": decisions["approved"], "auto_scope": decisions["auto_scope"],
        "denied": decisions["denied"], "timeout": decisions["timeout"],
        "unresolved": decisions["unresolved"],
        "by_reason": dict(by_reason), "approved_by_reason": dict(approved_by_reason),
        "by_tool": dict(by_tool), "approved_by_tool": dict(approved_by_tool),
    }


def _pct(n: int, d: int) -> str:
    return f"{100 * n / d:5.1f}%" if d else "    - "


def _table(title: str, total: dict, ok: dict) -> list[str]:
    lines = [title, f"  {'what':<34}{'asked':>7}{'approved':>10}{'%yes':>8}"]
    for key, n in sorted(total.items(), key=lambda kv: -kv[1]):
        lines.append(f"  {key:<34}{n:>7}{ok.get(key, 0):>10}{_pct(ok.get(key, 0), n):>8}")
    if not total:
        lines.append("  (none)")
    return lines


def render(stats: dict, since_label: str = "24h") -> str:
    a = stats["asked"]
    lines = [f"Confirmations in the last {since_label}: {a} asked, {stats['approved']} approved "
             f"({_pct(stats['approved'], a).strip()}), {stats['denied']} denied, "
             f"{stats['timeout']} timed out, {stats['auto_scope']} auto-approved by task scope, "
             f"{stats['unresolved']} unanswered", ""]
    lines += _table("By reason code", stats["by_reason"], stats["approved_by_reason"]) + [""]
    lines += _table("By tool", stats["by_tool"], stats["approved_by_tool"])
    if stats.get("by_rule"):
        lines += ["", "Asked because of your rules"]
        lines += [f"  {rid:<34}{n:>7}" for rid, n in sorted(stats["by_rule"].items(), key=lambda kv: -kv[1])]
    return "\n".join(lines)


def doctor_summary(db_path: Path, since_s: float = 86400) -> tuple[str, str]:
    """(detail line, hint) for the doctor: 'N asked, M approved, K denied/timeouts; top reasons'."""
    s = compute(db_path, since_s)
    top = sorted(s["by_reason"].items(), key=lambda kv: -kv[1])[:3]
    tops = ", ".join(f"{k} x{v}" for k, v in top) or "none"
    detail = (f"confirmations in last 24 h: {s['asked']} asked, {s['approved']} approved, "
              f"{s['denied'] + s['timeout']} denied/timeouts; top reasons: {tops}")
    hint = ""
    if s["asked"] >= 10 and s["approved"] / s["asked"] > 0.9:
        hint = ("Nearly every prompt was approved: run scripts/confirm_stats.py to see which "
                "reason/tool to relax.")
    return detail, hint
