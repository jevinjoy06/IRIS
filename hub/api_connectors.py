"""REST routes for connectors. Mounted by server.py behind the API auth dependency.

Reads need normal API auth; every route that changes anything needs the ``admin`` scope. Secrets (pasted API
keys, redirect URLs, device codes) arrive in request bodies and are NEVER echoed back or logged; errors are
redacted.
"""
from __future__ import annotations

import asyncio
import json
import logging
from typing import Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse

from hub import api_auth, logs, settings
from hub.connectors import audit, egress
from hub.connectors.base import ConnectorError
from hub.connectors.registry import registry

log = logging.getLogger("iris.connectors")

router = APIRouter(prefix="/api/connectors")
_ADMIN = [Depends(api_auth.require_admin_auth)]
MAX_PARAM_CHARS = 8000


def _err(msg: str, status: int) -> JSONResponse:
    return JSONResponse({"error": str(logs.redact(msg))[:300]}, status_code=status)


def _params(body: Any) -> dict | None:
    if body is None:
        return {}
    if not isinstance(body, dict):
        return None
    if sum(len(str(v)) for v in body.values()) > MAX_PARAM_CHARS:
        return None
    return body


async def _snapshot() -> dict:
    await asyncio.gather(*(registry.refresh_status(c.manifest.id) for c in registry.all()),
                         return_exceptions=True)
    return registry.describe_all()


@router.get("")
async def list_connectors() -> JSONResponse:
    """Every connector: status, scopes granted, egress disclosure, health, last error, tools with their risk."""
    return JSONResponse(await _snapshot())


@router.patch("", dependencies=_ADMIN)
async def patch_global(body: dict[str, Any]) -> JSONResponse:
    """Global switches: ``{"enabled": bool}`` (kill switch) and/or ``{"local_only": bool}``."""
    allowed = {"enabled": "connectors_enabled", "local_only": "local_only_mode"}
    if not body or set(body) - set(allowed) or not all(isinstance(v, bool) for v in body.values()):
        return _err('body must be {"enabled": bool} and/or {"local_only": bool}', 422)
    settings.update({allowed[k]: v for k, v in body.items()})
    if "local_only" in body:
        try:        # remote MCP servers stop/start with the mode
            from hub.mcp.manager import manager as mcp_manager
            await mcp_manager.reload()
        except Exception as e:  # noqa: BLE001
            log.warning("mcp reload after local-only change failed: %s", type(e).__name__)
    return JSONResponse(await _snapshot())


@router.get("/audit")
async def get_audit(limit: int = 100, connector: str | None = None) -> JSONResponse:
    return JSONResponse({"entries": audit.recent(limit, connector)})


def _connector_or_404(cid: str):
    c = registry.get(cid)
    return c


@router.post("/{cid}/connect/start", dependencies=_ADMIN)
async def connect_start(cid: str, body: dict[str, Any] | None = None) -> JSONResponse:
    c = _connector_or_404(cid)
    if c is None:
        return _err(f"unknown connector {cid}", 404)
    params = _params(body)
    if params is None:
        return _err("request body too large or not an object", 422)
    reason = registry.block_reason(cid)
    if reason:
        return _err(reason, 409)
    if c.manifest.is_cloud and params.get("acknowledged_egress") is not True:
        return JSONResponse({"error": "acknowledge the data-egress disclosure first",
                             "disclosure": egress.disclosure(c.manifest),
                             "needs": "acknowledged_egress"}, status_code=422)
    t = registry.tracker(cid)
    try:
        start = await asyncio.wait_for(c.connect_start(params), 30)
    except ConnectorError as e:
        t.fail(e)
        return _err(e.message, 400)
    except Exception as e:  # noqa: BLE001
        log.warning("connect_start %s failed: %s", cid, type(e).__name__)
        return _err("could not start the connection", 502)
    t.connecting = True
    return JSONResponse({"connector": cid, "disclosure": egress.disclosure(c.manifest), **start.to_public()})


@router.post("/{cid}/connect/finish", dependencies=_ADMIN)
async def connect_finish(cid: str, body: dict[str, Any] | None = None) -> JSONResponse:
    c = _connector_or_404(cid)
    if c is None:
        return _err(f"unknown connector {cid}", 404)
    params = _params(body)
    if params is None:
        return _err("request body too large or not an object", 422)
    reason = registry.block_reason(cid)
    if reason:
        return _err(reason, 409)
    t = registry.tracker(cid)
    try:
        await asyncio.wait_for(c.connect_finish(params), 120)
    except ConnectorError as e:          # includes "authorization pending" style messages from device flows
        t.fail(e)
        return JSONResponse({"connected": False, "pending": e.code == "pending", "error": e.message},
                            status_code=202 if e.code == "pending" else 400)
    except Exception as e:  # noqa: BLE001
        log.warning("connect_finish %s failed: %s", cid, type(e).__name__)
        t.fail(e)
        return _err("could not finish the connection", 502)
    finally:
        # Secrets in ``params`` are dropped here; nothing below touches them.
        params.clear()
    await registry.refresh_status(cid)
    t.connecting = False
    if t.connected:
        t.ok()
    return JSONResponse(registry.describe(cid))


@router.post("/{cid}/disconnect", dependencies=_ADMIN)
async def disconnect(cid: str) -> JSONResponse:
    c = _connector_or_404(cid)
    if c is None:
        return _err(f"unknown connector {cid}", 404)
    try:
        await asyncio.wait_for(c.disconnect(), 30)
    except Exception as e:  # noqa: BLE001
        log.warning("disconnect %s failed: %s", cid, type(e).__name__)
        return _err("disconnect failed; the connection may still be active", 502)
    t = registry.tracker(cid)
    t.connected = t.connecting = t.needs_reconnect = False
    t.status = {}
    await registry.refresh_status(cid)
    return JSONResponse(registry.describe(cid))


@router.patch("/{cid}", dependencies=_ADMIN)
async def patch_connector(cid: str, body: dict[str, Any]) -> JSONResponse:
    """Change one connector: ``{"enabled": bool}``, ``{"capabilities": {cap: {"read": bool, "write": bool}}}`` and/or
    ``{"tools": {tool: "auto"|"ask"|"never"}}``. Tool policies only TIGHTEN (auto->ask->never): loosening above the
    manifest default is refused with 422."""
    from hub.connectors import configstore
    c = registry.get(cid)
    if c is None:
        return _err(f"unknown connector {cid}", 404)
    if not body or set(body) - {"enabled", "capabilities", "tools"}:
        return _err('body may contain "enabled", "capabilities", "tools"', 422)
    if "enabled" in body and not isinstance(body["enabled"], bool):
        return _err('"enabled" must be true or false', 422)
    for k in ("capabilities", "tools"):
        if k in body and not isinstance(body[k], dict):
            return _err(f'"{k}" must be an object', 422)
    try:
        if "capabilities" in body or "tools" in body:
            configstore.set_policy(c.manifest, tools=body.get("tools"), capabilities=body.get("capabilities"))
    except configstore.ConfigError as e:
        return _err(str(e), 422)
    if "enabled" in body:
        registry.set_enabled(cid, body["enabled"])
    return JSONResponse(registry.describe(cid))


@router.post("/{cid}/test", dependencies=_ADMIN)
async def test_connection(cid: str) -> JSONResponse:
    """Cheap read-only connection test (the connector's ``health()``): ``{ok, detail, error, hint}``. No data is written."""
    c = registry.get(cid)
    if c is None:
        return _err(f"unknown connector {cid}", 404)
    reason = registry.block_reason(cid)
    if reason:
        return JSONResponse({"ok": False, "error": reason, "hint": "Switch it back on in Settings > Connectors."})
    t = registry.tracker(cid)
    await registry.refresh_status(cid)
    if not t.connected:
        return JSONResponse({"ok": False, "error": "not connected", "hint": "Use Connect first."})
    if t.needs_reconnect:
        return JSONResponse({"ok": False, "error": "sign-in expired or was revoked", "hint": "Use Reconnect."})
    try:
        res = await asyncio.wait_for(c.health(), 20)
    except asyncio.TimeoutError:
        t.fail("timed out")
        return JSONResponse({"ok": False, "error": "no answer within 20 seconds", "hint": "Check your network and try again."})
    except ConnectorError as e:
        t.fail(e)
        return JSONResponse({"ok": False, "error": e.message,
                             "hint": "Use Reconnect." if e.code == "needs_reconnect" else "Try again in a moment."})
    except Exception as e:  # noqa: BLE001
        t.fail(e)
        log.warning("test %s failed: %s", cid, type(e).__name__)
        return JSONResponse({"ok": False, "error": "the test failed", "hint": "See the connector's last error."})
    ok = bool(isinstance(res, dict) and res.get("ok"))
    detail = str(logs.redact(res.get("detail", "")))[:200] if isinstance(res, dict) else ""
    if ok:
        t.ok()
    else:
        t.fail(detail or "health check failed")
    return JSONResponse({"ok": ok, "detail": detail, **({} if ok else {"error": detail or "health check failed",
                                                                        "hint": "Try Reconnect if this keeps happening."})})


@router.get("/{cid}/config")
async def get_config(cid: str) -> JSONResponse:
    """The connector's settings form: ``schema`` (from its manifest) and current ``values``. Secret fields are
    never returned, only ``{"configured": bool}``."""
    c = registry.get(cid)
    if c is None:
        return _err(f"unknown connector {cid}", 404)
    from hub.connectors import configstore
    m = c.manifest
    return JSONResponse({"connector": cid, "schema": [f.to_public() for f in m.config_schema],
                         "values": configstore.get_values(m)})


@router.put("/{cid}/config", dependencies=_ADMIN)
async def put_config(cid: str, body: dict[str, Any]) -> JSONResponse:
    """Save settings: ``{"values": {...}, "clear": ["secret_field", ...]}``. A secret field that is empty/absent is left
    unchanged; submitted secrets go to the secret store and are never echoed."""
    c = registry.get(cid)
    if c is None:
        return _err(f"unknown connector {cid}", 404)
    from hub.connectors import configstore
    values, clear = body.get("values", {}), body.get("clear") or []
    if set(body) - {"values", "clear"} or not isinstance(clear, list) or not all(isinstance(x, str) for x in clear):
        return _err('body must be {"values": {...}, "clear": [names]}', 422)
    if len(json.dumps(body, default=str)) > 60_000:
        return _err("request too large", 422)
    try:
        current = configstore.set_values(c.manifest, values, clear)
    except configstore.ConfigError as e:
        return _err(str(e), 422)
    except Exception as e:  # noqa: BLE001
        log.warning("config save %s failed: %s", cid, type(e).__name__)
        return _err("could not save the settings", 500)
    finally:
        if isinstance(values, dict):
            values.clear()
    try:
        await asyncio.wait_for(c.on_config_changed(), 20)
    except Exception as e:  # noqa: BLE001
        log.warning("on_config_changed %s failed: %s", cid, type(e).__name__)
    await registry.refresh_status(cid)
    return JSONResponse({"connector": cid, "values": current, "state": registry.state(cid)})
