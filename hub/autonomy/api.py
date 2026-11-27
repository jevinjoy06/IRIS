"""REST router for autonomy (mounted once by ``server.py`` with the API auth dependency).

Chunks add routers with one ``router.include_router(...)`` line each (append only).
Routes: ``GET /api/autonomy/status`` -> registered components.
"""
from __future__ import annotations

from fastapi import APIRouter
from fastapi.responses import JSONResponse

from hub.autonomy import api_approvals, api_health, api_automations, api_autonomy, api_goals, api_grants, api_plans, api_quarantine, api_review, proposals, runtime
from hub.watch import api as api_watch
from hub.checkpoints import api as api_checkpoints

router = APIRouter()  # child routers carry their own /api/... prefixes


@router.get("/api/autonomy/status")
async def status() -> JSONResponse:
    return JSONResponse({"components": [c["name"] for c in runtime.COMPONENTS]})

router.include_router(api_goals.router)  # C16
router.include_router(api_quarantine.router)  # R15
router.include_router(api_approvals.router)  # R04
router.include_router(api_grants.router)  # R03
router.include_router(api_automations.router)  # R11
router.include_router(api_autonomy.router)  # R17
router.include_router(api_review.router)  # digest/explain/undo for the UI
router.include_router(proposals.router)  # R19
router.include_router(api_watch.router)  # W4 watches
router.include_router(api_plans.router)  # lane P (plan-then-approve)
router.include_router(api_checkpoints.router)  # C5 file snapshots
router.include_router(api_health.router)  # C26 autonomy health + eval corpus
