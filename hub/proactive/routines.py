"""Routine mining: find "you usually do X around this time on these days".

Deliberately simple and explainable (no ML): activity rows are reduced to one
occurrence per (pattern, local day); each pattern gets a recency-weighted
weekday profile and a circular mean/spread of its time of day.

Row shape (same as the contract's activity event):
  {ts, kind, title, device, tool, data}; `ts` may be ISO-8601, epoch seconds,
or a datetime (naive values are treated as local time).

Candidate shape:
  {"pattern": str, "weekday_mask": [bool x7, Mon..Sun], "typical_hour": float,
   "confidence": 0..1, "support": int, "spread_h": float, "last_seen": iso}

confidence = regularity * tightness * support_factor, where
  regularity     = recency-weighted days seen / recency-weighted opportunities
                   on the pattern's weekdays (opportunities only count the
                   period the history actually covers),
  tightness      = 1 - time-of-day std-dev / 3h (clipped at 0),
  support_factor = min(1, support / (2 * min_support)),
  recency        = 0.5 ** (days since last seen / half-life); opportunities
                   are counted from the pattern's own first sighting.
"""
from __future__ import annotations

import math
import re
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from typing import Any, Iterable

# Kinds that describe IRIS's own internals, never user routines.
IGNORED_KINDS = {"signal", "thought", "plan", "step_started", "step_result",
                 "task_started", "task_finished", "task_failed", "proactive"}


def parse_ts(ts: Any) -> datetime | None:
    """Parse a row timestamp into a naive *local* datetime, or None."""
    try:
        if isinstance(ts, datetime):
            dt = ts
        elif isinstance(ts, bool):
            return None
        elif isinstance(ts, (int, float)):
            return datetime.fromtimestamp(float(ts))
        elif isinstance(ts, str):
            dt = datetime.fromisoformat(ts.strip().replace("Z", "+00:00"))
        else:
            return None
    except (ValueError, OverflowError, OSError):
        return None
    if dt.tzinfo is not None:
        dt = dt.astimezone().replace(tzinfo=None)
    return dt


_NUM = re.compile(r"\d+")
_WS = re.compile(r"\s+")


def normalize(text: str) -> str:
    return _WS.sub(" ", _NUM.sub("#", text.lower())).strip()[:80]


def pattern_of(row: dict) -> str | None:
    """Pattern label for a row, or None if the row is not routine material."""
    if not isinstance(row, dict):
        return None
    data = row.get("data") if isinstance(row.get("data"), dict) else {}
    explicit = data.get("pattern")
    label = explicit if isinstance(explicit, str) and explicit.strip() else row.get("title")
    if not isinstance(label, str) or not label.strip():
        return None
    return normalize(label) or None


def rows_from_window_samples(samples: Iterable[dict]) -> list[dict]:
    """Adapt foreground-window samples ({ts, process, window}) to activity rows."""
    rows = []
    for s in samples:
        if not isinstance(s, dict):
            continue
        proc = str(s.get("process") or "").strip()
        if not proc:
            continue
        name = proc[:-4] if proc.lower().endswith(".exe") else proc
        rows.append({"ts": s.get("ts"), "kind": "window", "title": f"opens {name}",
                     "device": s.get("device"), "tool": None,
                     "data": {"window": s.get("window")}})
    return rows


def _circular_stats(hours: list[float], weights: list[float]) -> tuple[float, float]:
    """Weighted circular mean (hours, 0-24) and std-dev (hours)."""
    tw = sum(weights)
    sx = sum(w * math.cos(h / 24 * 2 * math.pi) for h, w in zip(hours, weights)) / tw
    sy = sum(w * math.sin(h / 24 * 2 * math.pi) for h, w in zip(hours, weights)) / tw
    r = min(1.0, math.hypot(sx, sy))
    mean = (math.atan2(sy, sx) / (2 * math.pi) * 24) % 24
    std = math.sqrt(-2 * math.log(r)) * 24 / (2 * math.pi) if r > 1e-9 else 12.0
    return mean, std


def mine_routines(
    rows: Iterable[dict],
    now: datetime,
    *,
    lookback_days: int = 56,
    half_life_days: float = 21.0,
    min_support: int = 3,
    min_confidence: float = 0.3,
    max_spread_h: float = 3.0,
    kinds: set[str] | None = None,
) -> list[dict]:
    """Return routine candidates, best first."""
    cutoff = now - timedelta(days=lookback_days)
    # pattern -> day -> earliest datetime that day
    seen: dict[str, dict[date, datetime]] = defaultdict(dict)
    earliest: datetime | None = None
    for row in rows:
        if not isinstance(row, dict):
            continue
        kind = row.get("kind")
        if kinds is not None and kind not in kinds:
            continue
        if kinds is None and kind in IGNORED_KINDS:
            continue
        dt = parse_ts(row.get("ts"))
        if dt is None or dt > now or dt < cutoff:
            continue
        pat = pattern_of(row)
        if pat is None:
            continue
        earliest = dt if earliest is None or dt < earliest else earliest
        cur = seen[pat].get(dt.date())
        if cur is None or dt < cur:
            seen[pat][dt.date()] = dt

    if earliest is None:
        return []
    today = now.date()
    decay = lambda d: 0.5 ** (max(0, (today - d).days) / half_life_days)  # noqa: E731

    out: list[dict] = []
    for pat, days in seen.items():
        support = len(days)
        if support < min_support:
            continue
        # opportunities are counted from the pattern's own first sighting
        first = min(days)
        all_days = [first + timedelta(days=i) for i in range((today - first).days + 1)]
        # weekday mask: weekday d counts if the pattern showed up on >= 2 of
        # its occurrences and >= 40% of the covered ones.
        by_wd_seen: dict[int, int] = defaultdict(int)
        for d in days:
            by_wd_seen[d.weekday()] += 1
        by_wd_opp: dict[int, int] = defaultdict(int)
        for d in all_days:
            by_wd_opp[d.weekday()] += 1
        mask = [by_wd_seen[w] >= 2 and by_wd_seen[w] / max(1, by_wd_opp[w]) >= 0.4 for w in range(7)]
        if not any(mask):
            continue
        in_mask = {d: dt for d, dt in days.items() if mask[d.weekday()]}
        support_m = len(in_mask)
        if support_m < min_support:
            continue
        hours = [dt.hour + dt.minute / 60 + dt.second / 3600 for dt in in_mask.values()]
        weights = [decay(d) for d in in_mask]
        mean, std = _circular_stats(hours, weights)
        if std > max_spread_h:
            continue
        opp_w = sum(decay(d) for d in all_days if mask[d.weekday()])
        regularity = min(1.0, sum(weights) / opp_w) if opp_w > 0 else 0.0
        tightness = max(0.0, 1.0 - std / max_spread_h)
        support_factor = min(1.0, support_m / (2 * min_support))
        recency = decay(max(in_mask))
        conf = round(regularity * tightness * support_factor * recency, 3)
        if conf < min_confidence:
            continue
        out.append({
            "pattern": pat,
            "weekday_mask": mask,
            "typical_hour": round(mean, 2),
            "confidence": conf,
            "support": support_m,
            "spread_h": round(std, 2),
            "last_seen": max(in_mask.values()).isoformat(timespec="minutes"),
        })
    out.sort(key=lambda c: (-c["confidence"], -c["support"], c["pattern"]))
    return out


def due_routines(
    candidates: Iterable[dict],
    now: datetime,
    *,
    within_min: float = 15.0,
    min_confidence: float = 0.5,
    done_today: set[str] | None = None,
) -> list[dict]:
    """Candidates whose typical time falls in [now, now + within_min].

    A routine already performed today (`done_today`, pattern labels) is skipped.
    Each result is a copy with `minutes_until` added, soonest first.
    """
    done = done_today or set()
    now_min = now.hour * 60 + now.minute + now.second / 60
    out: list[dict] = []
    for c in candidates:
        try:
            if c["confidence"] < min_confidence or c["pattern"] in done:
                continue
            if not c["weekday_mask"][now.weekday()]:
                continue
            delta = c["typical_hour"] * 60 - now_min
            if 0 <= delta <= within_min:
                item = dict(c)
                item["minutes_until"] = round(delta, 1)
                out.append(item)
        except (KeyError, IndexError, TypeError):
            continue
    out.sort(key=lambda c: c["minutes_until"])
    return out


def done_today(rows: Iterable[dict], now: datetime, **kw: Any) -> set[str]:
    """Pattern labels already seen today (for `due_routines(done_today=...)`)."""
    out = set()
    for row in rows:
        if not isinstance(row, dict) or row.get("kind") in IGNORED_KINDS:
            continue
        dt = parse_ts(row.get("ts"))
        if dt is not None and dt.date() == now.date() and dt <= now:
            p = pattern_of(row)
            if p:
                out.add(p)
    return out
