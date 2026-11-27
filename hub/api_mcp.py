"""REST routes for the MCP bridge. Included by server.py behind the API auth dependency."""
from __future__ import annotations

import logging
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from hub import api_auth, settings
from hub.mcp import config as mcp_config
from hub.mcp.manager import manager

log = logging.getLogger("iris.mcp")

router = APIRouter(prefix="/api")


@router.get("/mcp")
async def get_mcp() -> JSONResponse:
    """Servers (status, tool count, last error, trust) and each server's tools with their gating."""
    return JSONResponse(manager.status())


@router.patch("/mcp")
async def patch_mcp(body: dict[str, Any], request: Request) -> JSONResponse:
    """Global kill switch: ``{"enabled": bool}`` (the ``mcp_enabled`` setting)."""
    api_auth.require_admin_for(request, {"mcp_enabled"})
    if set(body) != {"enabled"} or not isinstance(body["enabled"], bool):
        return JSONResponse({"error": "body must be {\"enabled\": true|false}"}, status_code=422)
    settings.update({"mcp_enabled": body["enabled"]})
    await manager.reload()
    return JSONResponse(manager.status())


@router.post("/mcp/{name}/reconnect")
async def reconnect(name: str) -> JSONResponse:
    if not await manager.reconnect(name):
        return JSONResponse({"error": f"unknown MCP server {name}"}, status_code=404)
    return JSONResponse(manager.status())


@router.patch("/mcp/{name}")
async def patch_server(name: str, body: dict[str, Any], request: Request) -> JSONResponse:
    """Enable or disable one server: ``{"enabled": bool}``, persisted to mcp.json."""
    api_auth.require_admin_for(request, {"mcp_enabled"})  # enabling a third-party tool server is admin-level
    if set(body) != {"enabled"} or not isinstance(body["enabled"], bool):
        return JSONResponse({"error": "body must be {\"enabled\": true|false}"}, status_code=422)
    try:
        await manager.set_enabled(name, body["enabled"])
    except KeyError:
        return JSONResponse({"error": f"unknown MCP server {name}"}, status_code=404)
    except mcp_config.ConfigError as e:
        return JSONResponse({"error": str(e)}, status_code=500)
    return JSONResponse(manager.status())
