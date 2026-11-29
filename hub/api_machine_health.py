"""R2-09 D2: REST routes for the Health view. Owner only (``admin`` scope), read-only.

``GET /api/health/machines`` lists the connected devices with their stored disk trend (cheap: no probe).
``POST /api/health/check`` runs the same read-only probe as the ``machine_health`` tool for one device.
"""
from __future__ import annotations

from fastapi import APIRouter, Depends
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from hub import api_auth, devices
from hub.tools import machine_health

router = APIRouter(prefix="/api/health", dependencies=[Depends(api_auth.require_admin_auth)])


class CheckBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    device: str = Field(..., min_length=1, max_length=80)


@router.get("/machines")
def machines() -> JSONResponse:
    out = []
    now = machine_health.NOW()  # same clock the tool records with
    for d in devices.list_connected():
        out.append({"device_id": d["device_id"], "name": d["device_name"] or d["device_id"],
                    "is_hub": bool(d["is_hub"]), "can_check": bool(d["can_execute"]),
                    "disk_trend": machine_health.forecast(machine_health.points(d["device_id"], now))})
    return JSONResponse({"devices": out})


@router.post("/check")
async def check(body: CheckBody) -> JSONResponse:
    return JSONResponse(await machine_health.machine_health(body.device, None))
