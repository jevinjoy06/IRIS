"""Grade what-if arithmetic. PURE: no network, no files, no Canvas writes; it only computes over data already fetched.

Model (Canvas "current grade" semantics): ungraded, excused, unpublished and omit_from_final_grade assignments do not
count. In a weighted course each assignment group's percent counts by its weight, rescaled over the groups that have
counted points; otherwise total points earned / total points possible. Group rules drop_lowest / drop_highest /
never_drop are applied (by score ratio). Hypothetical scores are applied on top of the real ones."""
from __future__ import annotations

import math

MAX_GROUPS = 30
MAX_ITEMS = 400
MAX_WEIGHT = 1000.0          # SA-W6-D L4: bounds that keep every sum finite (a hostile 1e308 weight/points made nan/inf)
MAX_POINTS = 1e7


def _f(v: object) -> float | None:
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v):
        return None
    return float(v)


def normalise(groups: list[dict]) -> list[dict]:
    """Canvas assignment_groups (with assignments + submission) -> [{id,name,weight,rules,items:[{id,name,points,score}]}].
    ``score`` None = not graded yet. Items that never count are dropped here."""
    out: list[dict] = []
    for g in groups[:MAX_GROUPS]:
        if not isinstance(g, dict):
            continue
        items = []
        for a in (g.get("assignments") if isinstance(g.get("assignments"), list) else [])[:MAX_ITEMS]:
            if not isinstance(a, dict) or a.get("omit_from_final_grade") or a.get("published") is False:
                continue
            pts = _f(a.get("points_possible"))
            if pts is None or pts <= 0 or pts > MAX_POINTS:
                continue
            sub = a.get("submission") if isinstance(a.get("submission"), dict) else {}
            if sub.get("excused"):
                continue
            score = _f(sub.get("score"))            # Canvas leaves score null until graded
            if score is not None and not 0 <= score <= MAX_POINTS * 10:
                score = None
            items.append({"id": a.get("id"), "name": str(a.get("name") or ""), "points": pts, "score": score})
        rules = g.get("rules") if isinstance(g.get("rules"), dict) else {}
        out.append({"id": g.get("id"), "name": str(g.get("name") or ""), "weight": min(max(_f(g.get("group_weight")) or 0.0, 0.0), MAX_WEIGHT),
                    "rules": {"drop_lowest": max(0, int(_f(rules.get("drop_lowest")) or 0)),
                              "drop_highest": max(0, int(_f(rules.get("drop_highest")) or 0)),
                              "never_drop": [x for x in (rules.get("never_drop") or []) if isinstance(x, int)]},
                    "items": items})
    return out


def _group_totals(g: dict, scores: dict) -> tuple[float, float]:
    """(earned, possible) for one group after drop rules; ``scores`` maps item index -> score (None = not counted)."""
    rows = [(i, it["points"], scores[i]) for i, it in enumerate(g["items"]) if scores.get(i) is not None]
    if not rows:
        return 0.0, 0.0
    r = g["rules"]
    never = set(r["never_drop"])
    droppable = [x for x in rows if g["items"][x[0]]["id"] not in never]
    droppable.sort(key=lambda x: x[2] / x[1])
    dropped: set[int] = set()
    n_low = min(r["drop_lowest"], max(0, len(droppable) - 1))
    for x in droppable[:n_low]:
        dropped.add(x[0])
    rest = [x for x in droppable if x[0] not in dropped]
    for x in rest[::-1][: min(r["drop_highest"], max(0, len(rest) - 1))]:
        dropped.add(x[0])
    kept = [x for x in rows if x[0] not in dropped]
    return sum(x[2] for x in kept), sum(x[1] for x in kept)


def overall(groups: list[dict], weighted: bool, scores: dict) -> tuple[float | None, list[dict]]:
    """(overall percent or None when nothing counts, per-group rows). ``scores``: {(group index, item index): score}."""
    rows, e_tot, p_tot, w_tot, w_sum = [], 0.0, 0.0, 0.0, 0.0
    by_group: dict[int, dict] = {}
    for (g2, i), s in scores.items():
        by_group.setdefault(g2, {})[i] = s
    for gi, g in enumerate(groups):
        per = by_group.get(gi, {})
        e, p = _group_totals(g, per)
        pct = (100.0 * e / p) if p > 0 else None
        rows.append({"group": g["name"][:80], "weight": g["weight"] if weighted else None,
                     "percent": None if pct is None else round(pct, 2), "earned": round(e, 2), "possible": round(p, 2)})
        e_tot += e
        p_tot += p
        if pct is not None:
            w_tot += g["weight"] * pct
            w_sum += g["weight"]
    res = None
    if weighted and w_sum > 0:
        res = w_tot / w_sum
    elif p_tot > 0:
        res = 100.0 * e_tot / p_tot
    return (res if res is not None and math.isfinite(res) else None), rows


def base_scores(groups: list[dict]) -> dict:
    return {(gi, i): it["score"] for gi, g in enumerate(groups) for i, it in enumerate(g["items"]) if it["score"] is not None}


def find_items(groups: list[dict], ref: object) -> list[tuple[int, int]]:
    """Items matching an id or a name fragment (case-insensitive)."""
    hits = []
    for gi, g in enumerate(groups):
        for i, it in enumerate(g["items"]):
            if isinstance(ref, int) and not isinstance(ref, bool):
                ok = it["id"] == ref
            else:
                ok = isinstance(ref, str) and ref.strip().lower() in it["name"].lower() and bool(ref.strip())
            if ok:
                hits.append((gi, i))
    return hits


def solve_needed(groups: list[dict], weighted: bool, scores: dict, target: tuple[int, int], goal: float) -> dict:
    """Score percent needed on ``target`` so the overall reaches ``goal`` (bisection over 0..100; overall is monotone)."""
    def at(pct: float) -> float:
        s = dict(scores)
        s[target] = groups[target[0]]["items"][target[1]]["points"] * pct / 100.0
        return overall(groups, weighted, s)[0] or 0.0
    if at(100.0) + 1e-9 < goal:
        return {"reachable": False, "best_possible_overall": round(at(100.0), 2)}
    if at(0.0) >= goal:
        return {"reachable": True, "needed_percent": 0.0, "note": "already secured even with a zero"}
    lo, hi = 0.0, 100.0
    for _ in range(60):
        mid = (lo + hi) / 2
        lo, hi = (lo, mid) if at(mid) >= goal else (mid, hi)
    pts = groups[target[0]]["items"][target[1]]["points"]
    return {"reachable": True, "needed_percent": round(hi + 0.005, 2), "needed_points": round(pts * hi / 100.0 + 0.005, 2),
            "out_of": pts}
