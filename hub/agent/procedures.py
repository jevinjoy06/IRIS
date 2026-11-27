"""Procedural memory: "goal → steps that worked", learned from successful tasks.

This is how IRIS gets better at things nobody hard-coded: after a multi-step
task succeeds, the fast model distills the working steps into a reusable
procedure; later tasks with a similar goal get the top matches injected into
the agent prompt as hints (not scripts — the agent still observes and adapts).

Retrieval is keyword overlap on a normalized token set: deterministic, zero
dependencies. When the optional ME-01 semantic layer is on and an embedder is
loaded (``hub/semantic``), paraphrase matches are fused in by reciprocal rank;
otherwise this is the whole story.
"""
from __future__ import annotations

import json
import logging
import re
import sqlite3
from datetime import datetime, timezone
from typing import Any

from hub import memory, models

log = logging.getLogger("iris.procedures")

MIN_SCORE = 0.34      # below this a match is noise
MERGE_SCORE = 0.7     # above this a new procedure updates the existing one

_STOP = frozenset("""
a an the and or but if then to of in on at for from by with into onto my me i you your it
its is are was be been this that these those can could would should please just do does
did make get let tell what whats how much many some any all there here up out so also
called named file folder thing stuff one ok okay hey iris boss now new
""".split())


_ABS_PATH = re.compile(r"(?:[a-zA-Z]:)?(?:[\\/][^\\/\s'\"]+)+[\\/]([^\\/\s'\"]+)")


def _stem(w: str) -> str:
    """Crude suffix folding so "creating/created/creates/files" match "create/file"."""
    for suf in ("ing", "ed", "es", "s"):
        if len(w) > len(suf) + 3 and w.endswith(suf):
            w = w[: -len(suf)]
            break
    return w[:-1] if len(w) > 4 and w.endswith("e") else w


def _tokens(text: str) -> set[str]:
    # An absolute path is mostly noise (C:\Users\me\AppData\Local\Temp\x): keep only its
    # last component so it can't dilute the overlap score for an otherwise identical goal.
    text = _ABS_PATH.sub(r" \1 ", text or "")
    words = re.findall(r"[a-z0-9_]+", text.lower())
    out = set()
    for w in words:
        if w in _STOP or len(w) < 2:
            continue
        out.add(_stem(w))
    return out


def _score(query: set[str], keys: set[str]) -> float:
    if not query or not keys:
        return 0.0
    inter = len(query & keys)
    return inter / min(len(query), len(keys)) * (inter / max(len(query), len(keys))) ** 0.5


def _row(r: sqlite3.Row) -> dict:
    d = dict(r)
    for k in ("steps", "tools"):
        try:
            d[k] = json.loads(d.get(k) or "[]")
        except json.JSONDecodeError:
            d[k] = []
    d.pop("keywords", None)
    return d


def list_procedures(limit: int = 200) -> list[dict]:
    with memory._connect() as conn:
        rows = conn.execute(
            "SELECT * FROM procedures ORDER BY success_count DESC, last_used DESC LIMIT ?",
            (max(1, min(int(limit), 1000)),),
        ).fetchall()
    return [_row(r) for r in rows]


def delete(procedure_id: int) -> bool:
    with memory._connect() as conn:
        cur = conn.execute("DELETE FROM procedures WHERE id = ?", (procedure_id,))
        return cur.rowcount > 0


def find(goal: str, k: int = 3) -> list[dict]:
    """Top-k procedures relevant to ``goal`` (each with a ``score``)."""
    q = _tokens(goal)
    if not q:
        return []
    try:
        with memory._connect() as conn:
            rows = conn.execute("SELECT * FROM procedures").fetchall()
    except sqlite3.Error as e:
        log.warning("procedure lookup failed: %s", e)
        return []
    scored = []
    for r in rows:
        # Re-derive from the stored goal too, so rows indexed by an older tokenizer still match.
        keys = set((r["keywords"] or "").split()) | _tokens(r["goal"])
        s = _score(q, keys)
        if s >= MIN_SCORE:
            scored.append((s, r))
    scored.sort(key=lambda x: (x[0], x[1]["success_count"]), reverse=True)
    fused = _hybrid_find(goal, rows, scored, k)
    if fused is not None:
        return fused
    out = []
    for s, r in scored[:k]:
        d = _row(r)
        d["score"] = round(s, 3)
        out.append(d)
    return out


def _hybrid_find(goal: str, rows: list, scored: list, k: int) -> list[dict] | None:
    """ME-01: add paraphrase matches (embedding hits) to the keyword matches, fused by reciprocal rank. None = semantic
    search off/unavailable, the keyword result stands. A vector-only hit carries ``score`` = 0.0 (no keyword overlap)."""
    try:
        from hub.semantic import hybrid
        if not hybrid.enabled():
            return None
        now = datetime.now(timezone.utc)
        meta, by_id, kw_score = {}, {}, {}
        for r in rows:
            try:
                age = (now - datetime.fromisoformat(r["last_used"] or r["created_at"])).total_seconds() / 86400.0
            except (TypeError, ValueError):
                age = 365.0
            meta[int(r["id"])] = (min(1.0, 0.5 + 0.1 * int(r["success_count"] or 0)), age)
            by_id[int(r["id"])] = r
        for s, r in scored:
            kw_score[int(r["id"])] = s
        ranked = hybrid.fuse("procedure", goal, [int(r["id"]) for _, r in scored], meta, k)
    except Exception as e:  # noqa: BLE001 - procedure lookup must not fail because of the optional semantic layer
        log.warning("hybrid procedure lookup skipped: %s", type(e).__name__)
        return None
    if ranked is None:
        return None
    out = []
    for pid, _ in ranked:
        d = _row(by_id[pid])
        d["score"] = round(kw_score.get(pid, 0.0), 3)
        out.append(d)
    return out


def mark_used(ids: list[int]) -> None:
    if not ids:
        return
    now = datetime.now(timezone.utc).isoformat()
    placeholders = ",".join("?" * len(ids))
    try:
        with memory._connect() as conn:
            conn.execute(f"UPDATE procedures SET last_used = ? WHERE id IN ({placeholders})",
                         [now, *ids])
    except sqlite3.Error as e:
        log.warning("procedure mark_used failed: %s", e)


def format_for_prompt(procs: list[dict]) -> str:
    if not procs:
        return ""
    lines = ["## Procedures that worked before (adapt them; verify, don't assume)"]
    for p in procs:
        lines.append(f"- Goal: {p['goal']}  (worked {p['success_count']}x)")
        for i, step in enumerate(p.get("steps") or [], 1):
            lines.append(f"    {i}. {step}")
    return "\n".join(lines)


def save(goal: str, steps: list[str], tools: list[str], also_index: str = "") -> int:
    """Insert, or merge into a near-duplicate (bumping success_count).

    ``also_index`` adds extra wording (e.g. the user's original phrasing) to
    the keyword index without changing the displayed goal.
    """
    steps = [str(s).strip()[:300] for s in steps if str(s).strip()][:12]
    tools = sorted({str(t) for t in tools if t})
    keys = _tokens(goal) | _tokens(also_index)
    now = datetime.now(timezone.utc).isoformat()
    with memory._connect() as conn:
        best = None
        for r in conn.execute("SELECT id, keywords FROM procedures").fetchall():
            s = _score(keys, set((r["keywords"] or "").split()))
            if s >= MERGE_SCORE and (best is None or s > best[0]):
                best = (s, r["id"])
        if best is not None:
            conn.execute(
                "UPDATE procedures SET steps = ?, tools = ?, success_count = success_count + 1, "
                "last_used = ? WHERE id = ?",
                (json.dumps(steps), json.dumps(tools), now, best[1]),
            )
            return best[1]
        cur = conn.execute(
            "INSERT INTO procedures (goal, steps, tools, keywords, success_count, last_used, "
            "created_at) VALUES (?, ?, ?, ?, 1, ?, ?)",
            (goal.strip()[:500], json.dumps(steps), json.dumps(tools), " ".join(sorted(keys)),
             now, now),
        )
        return cur.lastrowid


_DISTILL_SYSTEM = (
    "You turn a completed assistant task into a short reusable procedure. "
    "Generalize specifics that would change next time (exact file names, numbers) into "
    "placeholders like <name>, but keep the concrete commands/tools that worked. "
    "Skip steps that failed. Reply with JSON only: "
    '{"goal": "<general goal, one line>", "steps": ["<step>", ...]}'
)


async def distill_and_save(goal: str, steps: list[dict[str, Any]]) -> int | None:
    """Ask the fast role to distill a successful run; persist it. Never raises."""
    worked = [s for s in steps if s.get("ok")]
    if len(worked) < 2:
        return None
    trace = "\n".join(
        f"- {s['tool']}({json.dumps(s.get('args', {}), ensure_ascii=False)[:300]}) -> "
        f"{'ok' if s.get('ok') else 'FAILED'}"
        for s in steps
    )
    prompt = f"Task the user asked for: {goal}\n\nSteps taken, in order:\n{trace}"
    try:
        data = await models.chat_json("fast", prompt, system=_DISTILL_SYSTEM, timeout=60, background=True)
    except (RuntimeError, ValueError) as e:
        log.warning("procedure distill failed: %s", e)
        data = None
    if isinstance(data, dict) and isinstance(data.get("steps"), list) and data["steps"]:
        general_goal = str(data.get("goal") or goal)
        step_text = [str(s) for s in data["steps"]]
    else:
        general_goal = goal
        step_text = [f"{s['tool']} {json.dumps(s.get('args', {}), ensure_ascii=False)[:200]}"
                     for s in worked]
    # Index on both the user's wording and the generalized goal so either
    # phrasing finds it next time.
    try:
        return save(general_goal, step_text, [s["tool"] for s in worked], also_index=goal)
    except sqlite3.Error as e:
        log.warning("procedure save failed: %s", e)
        return None
