"""REST routes for the proactive layer, devices and Google status.

Included by server.py with the API auth dependency, like ``api_agent``.
"""
from __future__ import annotations

import logging
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from hub import api_auth, devices, settings
from hub import hub_id as _hub_id
from hub.proactive import engine

log = logging.getLogger("iris.api_proactive")

router = APIRouter(prefix="/api")

# The only settings this endpoint may read/write.
PROACTIVE_KEYS = (
    "quiet", "quiet_hours", "proactive_enabled", "system_sensor_enabled",
    "google_enabled", "routines_enabled", "context_enabled",
    "context_clipboard_preview", "allow_autonomous_exec", "screen_titles_in_prompt",
)


@router.get("/proactive/decisions")
async def proactive_decisions() -> JSONResponse:
    """The policy's decision log, newest first (including suppressed decisions)."""
    return JSONResponse(list(reversed(engine.runtime.decisions())))


@router.get("/proactive/settings")
async def get_proactive_settings() -> JSONResponse:
    conf = settings.get_all()
    return JSONResponse({k: conf[k] for k in PROACTIVE_KEYS})


@router.patch("/proactive/settings")
async def patch_proactive_settings(body: dict[str, Any], request: Request) -> JSONResponse:
    bad = [k for k in body if k not in PROACTIVE_KEYS]
    if bad:
        return JSONResponse({"error": f"unknown setting {bad[0]}"}, status_code=422)
    api_auth.require_admin_for(request, settings.admin_keys(body))
    try:
        conf = settings.update(body)
    except (KeyError, ValueError) as e:
        return JSONResponse({"error": str(e)}, status_code=422)
    await engine.runtime.reconcile()
    return JSONResponse({k: conf[k] for k in PROACTIVE_KEYS})


@router.get("/proactive/briefing")
async def proactive_briefing(kind: str = "morning") -> JSONResponse:
    """The current briefing (what is on today, due tasks, unanswered important mail), card- or
    voice-ready (``spoken``). Built from what connectors have reported; empty when none are connected."""
    if kind not in ("morning", "evening"):
        return JSONResponse({"error": "kind must be morning or evening"}, status_code=422)
    cs = engine.runtime.connector_signals
    if cs is None:
        return JSONResponse({"kind": kind, "title": "", "sections": [], "count": 0, "empty": True,
                             "spoken": "Nothing needs you right now.", "why": ""})
    return JSONResponse(cs.build_briefing(kind))


@router.get("/devices")
async def list_devices() -> JSONResponse:
    """Connected devices with their latest screen context (no clipboard fields)."""
    out = []
    for d in devices.list_connected():
        d = dict(d)
        d["context"] = engine.public_context(d["device_id"]) if d.get("context") else None
        out.append(d)
    # The list shape is unchanged (old clients); the hub identity pin rides in a header (R3-09).
    return JSONResponse(out, headers={"X-Iris-Hub-Id": _hub_id.get_hub_id()})


@router.get("/google/status")
async def google_status() -> JSONResponse:
    """Whether Google is set up and in use. Never returns credentials."""
    configured = authorized = False
    try:
        from hub.integrations.google import get_default_client
        client = get_default_client()
        configured = bool(client.is_configured())
        authorized = bool(client.is_authorized()) if configured else False
    except Exception as e:  # noqa: BLE001 - missing Google libs etc.
        log.info("google status unavailable: %s", e)
    return JSONResponse({
        "configured": configured,
        "authorized": authorized,
        "enabled": bool(settings.get("google_enabled")),
    })


@router.get("/doctor")
async def doctor_report() -> JSONResponse:
    """Install diagnosis (same checks as ``python -m hub doctor``). Never includes secrets."""
    import asyncio

    from hub import doctor
    results = await asyncio.to_thread(doctor.run_checks)
    return JSONResponse(doctor.to_json(results))
