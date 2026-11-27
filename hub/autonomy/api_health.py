"""Autonomy Health REST (C26, design 8.4); mounted by ``hub/autonomy/api.py``.

    GET  /api/health/autonomy                    7-day summary (normal API auth, read-only, no conversation text)
    GET  /api/health/autonomy/flagged            recent flagged turns: ids, detectors, no text (normal API auth)
    POST /api/health/autonomy/corpus/preview     {session_id, turn}        admin writer; the REDACTED item + sha
    POST /api/health/autonomy/corpus             {session_id, turn, sha}   admin writer; writes only if consented and sha matches

Every section is built independently: one unreadable source gives ``null`` and an entry in ``unavailable`` instead of
failing the page. Nothing here calls a model.
"""
from __future__ import annotations

import json
import logging
import sqlite3
import time
from datetime import timedelta
from typing import Any, Callable

import re

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from hub import clock as hub_clock
from hub import memory
from hub.api_auth import can_write_autonomy, require_admin_auth, require_autonomy_writer
from hub.autonomy import selfcheck, selfeval

log = logging.getLogger("iris.autonomy.api_health")

# SA-AUT3 F8/F10: every route here needs the admin scope (owner / admin client), reads included; the write routes
# additionally need a writer credential kind. Non-owner, voice, edge and agent credentials get 403.
router = APIRouter(prefix="/api/health/autonomy", dependencies=[Depends(require_admin_auth)])
_WRITER = [Depends(require_autonomy_writer)]
AUDIT_CACHE_S = 60.0
_audit_cache: tuple[float, dict] | None = None


def _since(days: int) -> str:
    return (hub_clock.get().now() - timedelta(days=days)).isoformat()


def _pct(vals: list[float], q: float) -> float | None:
    if not vals:
        return None
    v = sorted(vals)
    return round(v[min(len(v) - 1, int(q * len(v)))], 2)


def outcomes(days: int) -> dict:
    mix: dict[str, int] = {}
    durs: list[float] = []
    conn = memory._connect()
    try:
        for r in conn.execute("SELECT data FROM activity WHERE kind IN ('task_finished','task_failed') AND ts >= ?",
                              (_since(days),)):
            try:
                d = json.loads(r["data"] or "{}")
            except ValueError:
                continue
            mix[d.get("outcome", "unknown")] = mix.get(d.get("outcome", "unknown"), 0) + 1
            if isinstance(d.get("duration_s"), (int, float)):
                durs.append(float(d["duration_s"]))
    finally:
        conn.close()
    return {"mix": mix, "latency_s": {"p50": _pct(durs, 0.5), "p95": _pct(durs, 0.95), "n": len(durs)}}


def interruptions(days: int) -> dict:
    from hub.proactive import feedback  # noqa: F401  (creates the table lazily)
    conn = memory._connect()
    try:
        try:
            rows = conn.execute("SELECT verdict, COUNT(*) n FROM nudge_feedback WHERE ts >= ? GROUP BY verdict",
                                (time.time() - days * 86400,)).fetchall()
        except sqlite3.OperationalError:
            rows = []          # the table appears with the first nudge: no table means no feedback yet
    finally:
        conn.close()
    by = {r["verdict"]: int(r["n"]) for r in rows}
    total = sum(by.values())
    return {"feedback": by, "acceptance_rate": round(by.get("accept", 0) / total, 2) if total else None}


def approvals_per_day(days: int) -> float:
    conn = memory._connect()
    try:
        try:
            n = conn.execute("SELECT COUNT(*) FROM approvals WHERE requested_at >= ?", (_since(days),)).fetchone()[0]
        except sqlite3.OperationalError:
            n = 0              # no approvals table yet: none were ever asked
    finally:
        conn.close()
    return round(n / days, 2)


def goal_statuses() -> dict:
    from hub.autonomy import goals
    out: dict[str, int] = {}
    for g in goals.list_goals(limit=500):
        out[g["status"]] = out.get(g["status"], 0) + 1
    return out


def audit_state() -> dict:
    global _audit_cache
    now = time.monotonic()
    if _audit_cache and now - _audit_cache[0] < AUDIT_CACHE_S:
        return _audit_cache[1]
    from hub.autonomy import audit
    res = audit.verify().as_dict()
    _audit_cache = (now, res)
    return res


def _gpu_s(days: int) -> float:
    from hub.autonomy import budgets
    from hub import clock
    total = 0.0
    for i in range(days):
        day = (clock.get().local_now() - timedelta(days=i)).date().isoformat()
        total += float(budgets.usage(day=day).get("gpu_s") or 0)
    return round(total, 1)


def build(days: int = 7) -> dict:
    sections: dict[str, Callable[[], Any]] = {
        "outcomes": lambda: outcomes(days),
        "detectors": lambda: selfcheck.counts(days),
        "interruptions": lambda: interruptions(days),
        "approval_prompts_per_day": lambda: approvals_per_day(days),
        "background_gpu_s": lambda: _gpu_s(days),
        "goals": goal_statuses,
        "self_eval": lambda: selfeval.summary(days),
        "audit_chain": audit_state,
        "open_loops": lambda: __import__("hub.persona.loops", fromlist=["stats"]).stats(),
        "model_server_struggling": selfcheck.struggling,
    }
    out: dict[str, Any] = {"days": days, "unavailable": []}
    for name, fn in sections.items():
        try:
            out[name] = fn()
        except (sqlite3.Error, OSError, ValueError, KeyError, ImportError):
            log.exception("health section %s unavailable", name)
            out[name] = None
            out["unavailable"].append(name)
    out["detectors_enabled"] = selfcheck.enabled()
    out["selfeval_enabled"] = selfeval.enabled()
    out["corpus"] = {"consent": selfeval.consent()}
    return out


class TurnIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    session_id: str = Field(min_length=1, max_length=80)
    turn: int = Field(ge=1, le=100000)


class AddIn(TurnIn):
    sha: str = Field(min_length=64, max_length=64)


@router.get("")
async def health(days: int = 7) -> JSONResponse:
    return JSONResponse(build(max(1, min(days, 30))))


# the only detail shapes a response may carry, per detector: codes, ids and counts, never free text
_DETAIL_OK = {
    "capability_refusal": re.compile(r"(?:web|files|calendar|email|clipboard)"),
    "unsupported_specific": re.compile(r"count=\d{1,2}"),
    "tool_error": re.compile(r"[a-z][a-z0-9_]{0,59}"),
    "loop": re.compile(r"[a-z][a-z0-9_]{0,59}"),
    "fallback": re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:/\-]{0,79}"),
}


def _safe_detail(detector: str, detail: object) -> str:
    rx = _DETAIL_OK.get(detector)
    d = str(detail or "")
    return d if rx is not None and rx.fullmatch(d) else ""


@router.get("/flagged")
async def flagged(request: Request, limit: int = 50) -> JSONResponse:
    limit = max(1, min(int(limit), 200))
    owner = can_write_autonomy(getattr(request.state, "principal", None))
    rows = []
    for r in selfcheck.recent(limit):
        if not r.get("turn"):
            continue
        row = {"id": r["id"], "ts": r["ts"], "turn": r["turn"], "detector": r["detector"],
               "detail": _safe_detail(r["detector"], r.get("detail")), "recovered": r["recovered"]}
        if owner:
            row["session_id"] = r["session_id"]
        rows.append(row)
    return JSONResponse({"flagged": rows, "corpus_consent": selfeval.consent()})


@router.post("/corpus/preview", dependencies=_WRITER)
async def corpus_preview(body: TurnIn) -> JSONResponse:
    try:
        return JSONResponse(selfeval.preview(body.session_id, body.turn))
    except selfeval.CorpusError as e:
        raise HTTPException(409, str(e)) from e


@router.post("/corpus", dependencies=_WRITER)
async def corpus_add(body: AddIn) -> JSONResponse:
    try:
        return JSONResponse(selfeval.add(body.session_id, body.turn, body.sha), status_code=201)
    except selfeval.CorpusError as e:
        raise HTTPException(409, str(e)) from e
