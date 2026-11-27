"""REST for edge devices (docs/specs/edge-device.md).

Two routers:

* ``owner_router`` (``/api/edge/*``): included with the normal ``auth.require_api_auth``. Reads need ``client``; every
  mutation also needs a WRITER credential (admin scope + owner / local / admin_client kind), so a phone web grant, an
  agent grant, or an edge grant can never open consent windows, bind a home, or quarantine a device.
* ``device_router`` (``/edge/v1/*``): the device's own calls. The credential is the per-device OAuth grant with the
  stand-alone ``edge`` scope (an edge token is refused on every other route, and no other token works here, not even the
  shared owner token: the owner is not a device). Identity comes from the token only; bodies are strict, capped
  (``MAX_BODY_BYTES``) and rate limited. The device always dials OUT: it exposes no inbound port, so there is no
  hub->device call here; the hub answers inside the response (consent state, time).
"""
from __future__ import annotations

import json
import logging
import time

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse

from hub import api_auth, auth
from hub.edge import readers as _readers  # noqa: F401  (registers the fenced tool adapter, hub.sensor_feed)
from hub.edge import registry
from hub.edge.registry import EdgeError

log = logging.getLogger("iris.edge")

owner_router = APIRouter(prefix="/api/edge")
device_router = APIRouter(prefix="/edge/v1")


async def require_edge_writer(request: Request) -> None:
    """Admin scope AND a writer credential kind (owner / local owner / admin client). The same allow-list as autonomy."""
    await api_auth.require_admin_auth(request)
    if not api_auth.can_write_autonomy(getattr(request.state, "principal", None)):
        raise HTTPException(status_code=403, detail="This credential cannot change edge devices")


_WRITER = [Depends(require_edge_writer)]


async def require_edge_device(request: Request) -> None:
    """Dependency for ``/edge/v1/*``: a verified OAuth grant that holds ONLY the ``edge`` scope. Stores the principal."""
    peer = auth._peer(request)
    expected = auth.get_token()
    if not auth.origin_allowed(request.headers.get("origin"), token_required=bool(expected)) or request.headers.get("origin"):
        auth._log_auth_failure("edge-origin", peer, 403)       # a device is not a browser: any Origin header is refused
        raise HTTPException(status_code=403, detail="Origin not allowed")
    header = request.headers.get("authorization", "")
    supplied = header[7:].strip() if header[:7].lower() == "bearer " else None
    principal, why = api_auth.resolve_bearer(supplied, request, "edge")
    if principal is not None and principal.via == "oauth" and principal.grant_id and principal.scopes == frozenset({"edge"}):
        request.state.principal = principal
        return
    if principal is not None or why == "scope":
        auth._log_auth_failure("edge-scope", peer, 403)
        raise HTTPException(status_code=403, detail="Not an edge device credential")
    if not await auth._tarpit(peer, auth._lenient(request)):
        auth._log_auth_failure("edge", peer, 429)
        raise HTTPException(status_code=429, detail="Too many failed attempts")
    auth._log_auth_failure("edge", peer, 401)
    raise HTTPException(status_code=401, detail="Unauthorized", headers={"WWW-Authenticate": "Bearer"})


_DEVICE = [Depends(require_edge_device)]


def _err(e: EdgeError) -> JSONResponse:
    return JSONResponse({"error": e.code, "detail": str(e)}, status_code=e.status)


async def _body(request: Request, allowed: set[str]) -> dict:
    """The JSON object body, capped BEFORE parsing; unknown top-level fields (e.g. a spoofed device_id) are refused."""
    declared = request.headers.get("content-length")
    if declared is not None and (not declared.isdigit() or int(declared) > registry.MAX_BODY_BYTES):
        raise EdgeError("too_large", f"body over {registry.MAX_BODY_BYTES} bytes", 413)
    chunks, size = [], 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > registry.MAX_BODY_BYTES:
            raise EdgeError("too_large", f"body over {registry.MAX_BODY_BYTES} bytes", 413)
        chunks.append(chunk)
    raw = b"".join(chunks)
    try:
        data = json.loads(raw.decode("utf-8")) if raw else {}
    except (UnicodeDecodeError, ValueError, RecursionError):
        raise EdgeError("invalid_json", "body is not valid JSON", 400)
    if not isinstance(data, dict):
        raise EdgeError("invalid_json", "body must be a JSON object", 400)
    extra = set(data) - allowed
    if extra:
        raise EdgeError("unexpected_field", f"unexpected field(s): {sorted(map(str, extra))[:3]}", 422)
    return data


def _gid(request: Request) -> str:
    return request.state.principal.grant_id


# --- device side -------------------------------------------------------------------------------

@device_router.post("/register", dependencies=_DEVICE)
async def register(request: Request) -> JSONResponse:
    try:
        b = await _body(request, {"name", "fw_version", "caps"})
        p = request.state.principal
        return JSONResponse(registry.register(p.grant_id, p.grant_name or "", b.get("name"), b.get("fw_version"), b.get("caps")))
    except EdgeError as e:
        return _err(e)


@device_router.post("/heartbeat", dependencies=_DEVICE)
async def heartbeat(request: Request) -> JSONResponse:
    try:
        b = await _body(request, {"state"})
        out = registry.heartbeat(_gid(request), b.get("state"))
        out["server_time"] = time.time()
        return JSONResponse(out)
    except EdgeError as e:
        return _err(e)


@device_router.post("/events", dependencies=_DEVICE)
async def events(request: Request) -> JSONResponse:
    try:
        b = await _body(request, {"events"})
        return JSONResponse(registry.ingest(_gid(request), b.get("events")))
    except EdgeError as e:
        return _err(e)


# --- owner side --------------------------------------------------------------------------------

@owner_router.get("/devices")
def list_devices() -> JSONResponse:
    return JSONResponse({"devices": registry.list_devices()})


@owner_router.get("/presence")
def presence() -> JSONResponse:
    """Which house is occupied (untrusted device data; ``untrusted_source`` = private on every value)."""
    return JSONResponse({"houses": registry.which_house()})


@owner_router.get("/devices/{device_id}")
def get_device(device_id: str) -> JSONResponse:
    d = registry.get_device(device_id)
    if d is None:
        return JSONResponse({"error": "not_found"}, status_code=404)
    return JSONResponse({**d, "events": registry.recent_events(device_id)})


@owner_router.patch("/devices/{device_id}", dependencies=_WRITER)
async def patch_device(device_id: str, request: Request) -> JSONResponse:
    try:
        b = await _body(request, {"name", "home_id"})
        return JSONResponse(registry.update_device(device_id, b.get("name"), b.get("home_id"), "home_id" in b))
    except EdgeError as e:
        return _err(e)


@owner_router.post("/devices/{device_id}/consent", dependencies=_WRITER)
async def open_consent(device_id: str, request: Request) -> JSONResponse:
    try:
        b = await _body(request, {"kinds", "minutes"})
        by = getattr(request.state.principal, "grant_name", None) or request.state.principal.via
        return JSONResponse(registry.open_consent(device_id, b.get("kinds"), b.get("minutes"), by))
    except EdgeError as e:
        return _err(e)


@owner_router.delete("/devices/{device_id}/consent", dependencies=_WRITER)
def close_consent(device_id: str) -> JSONResponse:
    try:
        return JSONResponse(registry.close_consent(device_id))
    except EdgeError as e:
        return _err(e)


@owner_router.post("/devices/{device_id}/quarantine", dependencies=_WRITER)
def quarantine(device_id: str) -> JSONResponse:
    try:
        return JSONResponse(registry.quarantine(device_id))
    except EdgeError as e:
        return _err(e)
