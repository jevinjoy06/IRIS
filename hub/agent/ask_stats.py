"""How chatty is IRIS? Counts only, never turn text (human-voice design 5.4).

Read-only: the SQLite file is opened with ``mode=ro``. Used by ``scripts/ask_rate.py`` and ``python -m hub doctor``.
"""
from __future__ import annotations

import json
import re
import sqlite3
import statistics
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path

from hub import paths
from hub.agent.confirm_stats import parse_since
from hub.persona import lint

__all__ = ["compute", "doctor_line", "parse_since", "format_report"]


def _per100(n: int, total: int) -> float:
    return round(100.0 * n / total, 1) if total else 0.0


def _words(text: str) -> int:
    return len(re.findall(r"\S+", text or ""))


def compute(db_path: Path, since_s: float = 86400, session: str | None = None) -> dict:
    cutoff = (datetime.now(timezone.utc) - timedelta(seconds=since_s)).isoformat()
    conn = sqlite3.connect(paths.sqlite_ro_uri(db_path), uri=True, timeout=5)
    try:
        q = "SELECT session_id, role, content FROM turns WHERE role IN ('user','assistant') AND created_at >= ?"
        args: list = [cutoff]
        if session:
            q += " AND session_id = ?"
            args.append(session)
        turns = conn.execute(q + " ORDER BY id", args).fetchall()
        act = conn.execute("SELECT kind, tool, title FROM activity WHERE ts >= ?", (cutoff,)).fetchall()
    finally:
        conn.close()
    asst = [c or "" for _s, r, c in turns if r == "assistant"]
    users = [c or "" for _s, r, c in turns if r == "user"]
    # The previous user message sets the length allowance for each assistant reply (the "match his length" rule).
    over = 0
    last_user = ""
    for _s, role, content in turns:
        if role == "user":
            last_user = content or ""
        elif _words(content or "") > max(12, 2.5 * _words(last_user)):
            over += 1
    n = len(asst)
    banned: Counter = Counter()
    asks = generic = closers = 0
    for text in asst:
        if lint.question_count(text):
            asks += 1
        h = lint.hits(text, "GCR")
        if any(g == "G" for g, _ in h):
            generic += 1
        if any(g == "C" for g, _ in h):
            closers += 1
        for _g, pat in h:
            banned[pat] += 1
    ask_user_calls = sum(1 for k, tool, _t in act if tool == "ask_user" and k == "step_started")
    cards = sum(1 for k, _tool, _t in act if k == "confirmation_requested")
    guard = sum(1 for k, _tool, t in act if k == "thought" and "generic question" in (t or "").lower())
    trims = sum(1 for k, _tool, t in act if k == "thought" and "closing offer" in (t or "").lower())
    return {
        "assistant_turns": n, "user_turns": len(users),
        "asks_per_100": _per100(asks, n), "generic_per_100": _per100(generic, n), "closers_per_100": _per100(closers, n),
        "banned": dict(banned),
        "median_assistant_words": statistics.median([_words(t) for t in asst]) if asst else 0,
        "median_user_words": statistics.median([_words(t) for t in users]) if users else 0,
        "over_length_share": round(over / n, 3) if n else 0.0,
        "ask_user_per_100": _per100(ask_user_calls, n),
        "approval_cards_per_100": _per100(cards, n),     # reported separately: cards are safety, not chattiness
        "generic_guard_per_100": _per100(guard, n), "closer_trim_per_100": _per100(trims, n),
    }


def doctor_line(db_path: Path, since_s: float = 86400) -> str:
    s = compute(db_path, since_s)
    return f"asks/100 (24h): {s['asks_per_100']:g}, generic: {s['generic_per_100']:g}"


def format_report(s: dict) -> str:
    rows = [
        f"assistant turns: {s['assistant_turns']} (user turns: {s['user_turns']})",
        f"asks per 100: {s['asks_per_100']:g}   generic asks per 100: {s['generic_per_100']:g}   closers per 100: {s['closers_per_100']:g}",
        f"median words: assistant {s['median_assistant_words']:g}, user {s['median_user_words']:g}; over the length rule: {s['over_length_share'] * 100:.0f}%",
        f"ask_user calls per 100: {s['ask_user_per_100']:g}   approval cards per 100 (safety, separate): {s['approval_cards_per_100']:g}",
        f"generic-question guard per 100: {s['generic_guard_per_100']:g}   closer trims per 100: {s['closer_trim_per_100']:g}",
    ]
    if s["banned"]:
        rows.append("banned phrase hits: " + json.dumps(s["banned"], sort_keys=True))
    return "\n".join(rows)
