"""R2-13 version + rollback API (U1). Owner (admin scope) only.

* ``GET  /api/version``           hub version, protocol, minimum client version, the last-known-good (LKG) snapshots and the
  state of any rollback request.
* ``POST /api/version/rollback``  body ``{"confirm": true}``. It never restores anything itself (the hub cannot replace
  its own running files): it writes ``runtime/rollback.request.json`` and ``iris-hub watch`` (packaging/hubctl.py)
  stops the hub, restores the snapshot (config only: models.json, mcp.json, non-secret settings), restarts and records
  ``runtime/rollback.result.json``. Without the supervisor the request is refused with the manual command instead.

Standard library plus FastAPI; reads files under the hub data dir only.
"""
from __future__ import annotations

import json
import logging
import time
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from hub import api_auth, paths, version

log = logging.getLogger("iris.version")

router = APIRouter(prefix="/api/version", dependencies=[Depends(api_auth.require_admin_auth)])

REQUEST_FILE = "rollback.request.json"      # keep in step with packaging/hubctl.py
RESULT_FILE = "rollback.result.json"
REQUEST_STALE_S = 600.0                     # a request nobody acted on for 10 minutes is ignored and replaced


def data_dir() -> Path:        # tests swap this
    return paths.data_dir()


def _read_json(p: Path) -> dict | None:
    try:
        d = json.loads(p.read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else None
    except (OSError, ValueError):
        return None


def snapshots(data: Path) -> list[dict]:
    out = []
    meta = _read_json(data / "backups" / "lkg" / "lkg.json")
    if meta:
        out.append({"id": "lkg", "created": meta.get("created"), "files": meta.get("files", []), "current": True})
    try:
        keep = sorted(p for p in (data / "backups").iterdir() if p.is_dir() and p.name.startswith("lkg-pre-restore-"))
    except OSError:
        keep = []
    for p in keep[-5:]:
        ts = p.name.rsplit("-", 1)[-1]
        out.append({"id": p.name, "created": float(ts) if ts.isdigit() else None, "files": [], "current": False})
    return out


def supervised(data: Path) -> bool:
    rec = _read_json(data / "hub.pid")
    return bool(rec and rec.get("watched"))


def pending(data: Path, now: float | None = None) -> bool:
    req = _read_json(data / "runtime" / REQUEST_FILE)
    return bool(req) and (time.time() if now is None else now) - float(req.get("requested", 0)) < REQUEST_STALE_S


@router.get("")
async def get_version() -> JSONResponse:
    data = data_dir()
    return JSONResponse({
        "version": version.get_version(), "protocol": version.PROTOCOL,
        "min_client_version": version.MIN_CLIENT_VERSION,
        "lkg": snapshots(data), "supervised": supervised(data),
        "rollback": {"pending": pending(data), "last_result": _read_json(data / "runtime" / RESULT_FILE)},
    })


class RollbackBody(BaseModel):
    confirm: bool = False


@router.post("/rollback", status_code=202)
async def post_rollback(body: RollbackBody) -> JSONResponse:
    if body.confirm is not True:
        raise HTTPException(422, "rollback needs confirm: true (the app asks the owner first)")
    data = data_dir()
    if not any(s["id"] == "lkg" for s in snapshots(data)):
        raise HTTPException(409, "there is no last-known-good snapshot yet (one is taken after a day without a crash)")
    if not supervised(data):
        raise HTTPException(409, "the hub is not running under the supervisor; stop it and run: iris-hub rollback")
    if pending(data):
        raise HTTPException(409, "a rollback is already waiting for the supervisor")
    req = data / "runtime" / REQUEST_FILE
    try:
        req.parent.mkdir(parents=True, exist_ok=True)
        req.write_text(json.dumps({"requested": time.time(), "target": "lkg"}), encoding="utf-8")
    except OSError as e:
        log.warning("could not write the rollback request: %s", type(e).__name__)
        raise HTTPException(500, "could not write the rollback request") from e
    return JSONResponse({"ok": True, "message": "rollback requested; the hub will restart in a few seconds"},
                        status_code=202)
