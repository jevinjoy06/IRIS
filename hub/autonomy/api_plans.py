"""REST for plan-then-approve (``/api/plans``); mounted by ``hub/autonomy/api.py`` (include-level ``require_api_auth``).

    GET  /api/plans?status=active|recent     list                                   admin scope
    GET  /api/plans/{id}                     plan + calls (coverage, status, one-line summary; NO args)   admin scope
    POST /api/plans/{id}/cancel              stop the plan now                      writer (``require_autonomy_writer``)
    POST /api/plans/{id}/decide              {approve, rows?, ttl_min?} answers the waiting plan card   writer

Every mutation needs a writer credential (admin scope AND owner / local_owner / admin_client kind): a phone / web /
shortcut / agent credential can look but never approve or cancel. ``decide`` only resolves the SAME pending card the
task is waiting on (it cannot approve a plan that is not waiting, and it can only narrow: unknown / unticked rows add
nothing). Unknown id 404; not waiting 409; bad input 422. The plan's goal and call summaries are model text: clients
render them fenced; they are length-capped here.
"""
from __future__ import annotations

import inspect

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, StrictBool

from hub import pending_confirmations
from hub.api_auth import require_admin_auth, require_autonomy_writer
from hub.autonomy import plans

router = APIRouter(prefix="/api/plans")
_WRITER = [Depends(require_autonomy_writer)]
_ADMIN = [Depends(require_admin_auth)]       # reads too: goals, paths and call summaries are not for client-scope tokens
_ID = r"^p_[0-9a-f]{12}$"
_PUBLIC_PLAN = ("id", "task_id", "status", "taint_at_propose", "taint_at_approval", "created_at", "decided_at",
                "decided_by", "ttl_s", "expires_at", "deviations")


class DecideIn(BaseModel):
    approve: StrictBool
    rows: list[str] | None = Field(default=None, max_length=100)
    ttl_min: int | None = None


def _public(p: dict, calls: bool = False) -> dict:
    out = {k: p.get(k) for k in _PUBLIC_PLAN}
    out["goal"] = str(p.get("goal") or "")[:plans.MAX_GOAL]
    if calls:
        from hub.tools import registry
        rows = []
        for c in p.get("calls", []):
            try:
                text = registry._card_text(c["tool"], c["args"], "")
            except Exception:  # noqa: BLE001
                text = c["tool"]
            rows.append({"id": c["call_id"], "step": c["step"], "tool": c["tool"], "coverage": c["coverage"],
                         "status": c["status"], "pin": c["pin"], "note": (c.get("note") or "")[:plans.MAX_NOTE],
                         "summary": (text.splitlines() or [c["tool"]])[0][:200]})
        out["calls"] = rows
    return out


def _load(plan_id: str) -> dict:
    import re
    if not re.fullmatch(_ID, plan_id or ""):
        raise HTTPException(404, "plan not found")
    p = plans.get(plan_id)
    if p is None:
        raise HTTPException(404, "plan not found")
    return p


@router.get("", dependencies=_ADMIN)
async def list_plans(status: str = "recent") -> JSONResponse:
    if status not in ("active", "recent"):
        raise HTTPException(422, "status must be active or recent")
    return JSONResponse({"plans": [_public(p) for p in plans.list_plans(status)]})


@router.get("/{plan_id}", dependencies=_ADMIN)
async def get_plan(plan_id: str) -> JSONResponse:
    return JSONResponse({"plan": _public(_load(plan_id), calls=True)})


@router.post("/{plan_id}/cancel", dependencies=_WRITER)
async def cancel_plan(plan_id: str) -> JSONResponse:
    p = _load(plan_id)
    if not plans.cancel(p["id"], "owner"):
        raise HTTPException(409, f"plan is {p['status']}; nothing to cancel")
    return JSONResponse({"ok": True, "status": "cancelled"})


@router.post("/{plan_id}/decide", dependencies=_WRITER)
async def decide_plan(plan_id: str, body: DecideIn) -> JSONResponse:
    p = _load(plan_id)
    if p["status"] != "proposed" or not p.get("request_id"):
        raise HTTPException(409, f"plan is {p['status']}, not waiting for an answer")
    kwargs: dict = {"writer": True}
    if p.get("origin_device"):
        kwargs["source"] = p["origin_device"]      # a routed card is answered as the device it was shown on
    if "ttl_min" in inspect.signature(pending_confirmations.resolve).parameters:
        kwargs["ttl_min"] = body.ttl_min           # added with the P3 pending_confirmations patch
    scope = None if body.approve else "stepwise" if body.rows == ["stepwise"] else None
    if not pending_confirmations.resolve(p["request_id"], body.approve, scope, body.rows if body.approve else None,
                                         **kwargs):
        raise HTTPException(409, "the plan card is no longer waiting for an answer")
    return JSONResponse({"ok": True, "approved": body.approve})
