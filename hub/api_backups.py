"""V1-15: list backups and restore one. Owner only (``admin`` scope), included with the normal API auth.

* ``GET  /api/backups``          name, kind, date, size, contains_keys (never a path), the retention setting, whether the
  hub runs under its supervisor and the last restore result.
* ``POST /api/backups/restore``  body ``{"name": "iris-20261120-030000.db", "confirm": "restore"}``. Needs the admin scope,
  a credential that may change autonomy state (owner / local owner / admin client: not a web, phone or agent token) and the
  owner TYPING the word ``restore``. It never touches the database itself: it validates the backup (name allow-list,
  integrity, schema, SHA-256) and writes ``runtime/restore.request.json``; ``iris-hub watch`` stops the hub, restores
  through ``hub.restore`` (all-or-nothing, rolled back on failure) and restarts it. Without the supervisor it is refused
  with the manual command.
"""
from __future__ import annotations

import json
import logging
import time
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from hub import api_auth, api_version, paths, restore, settings

log = logging.getLogger("iris.backups")

router = APIRouter(prefix="/api/backups", dependencies=[Depends(api_auth.require_admin_auth)])


def data_dir() -> Path:        # tests swap this
    return paths.data_dir()


def _pending(data: Path) -> bool:
    try:
        req = json.loads((data / "runtime" / restore.REQUEST).read_text(encoding="utf-8"))
        return time.time() - float(req.get("requested", 0)) < restore.REQUEST_MAX_AGE_S
    except (OSError, ValueError, AttributeError, TypeError):
        return False


@router.get("")
async def list_backups() -> JSONResponse:
    data = data_dir()
    last = restore.last_result(data) or None
    if last:
        last = {"ok": bool(last.get("ok")), "at": last.get("at"), "backup": last.get("backup"),
                "error": str(last.get("error", ""))[:200] or None}
    return JSONResponse({
        "backups": restore.list_for_app(data / "backups"),
        "retention": settings.get("retention_backups"),
        "supervised": api_version.supervised(data), "pending": _pending(data), "last_result": last,
    })


class RestoreBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(..., min_length=1, max_length=80)
    confirm: str = Field("", max_length=40)


@router.post("/restore", status_code=202)
async def post_restore(body: RestoreBody, request: Request) -> JSONResponse:
    if not api_auth.can_write_autonomy(getattr(request.state, "principal", None)):
        raise HTTPException(403, "only the owner on a trusted device can restore a backup")
    if body.confirm.strip().lower() != restore.PHRASE:
        raise HTTPException(422, f"type the word {restore.PHRASE} to confirm; the app asks the owner and never fills it in")
    data = data_dir()
    if not api_version.supervised(data):
        raise HTTPException(409, "the hub is not running under its supervisor; stop it and run: "
                                 "python -m hub backup --restore " + body.name)
    if _pending(data):
        raise HTTPException(409, "a restore is already waiting for the supervisor")
    try:
        req = restore.make_request(body.name, data / "backups")
    except restore.RestoreError as e:
        raise HTTPException(422, str(e)) from e
    except OSError as e:
        log.warning("restore request check failed: %s", type(e).__name__)
        raise HTTPException(500, "could not check that backup") from e
    path = data / "runtime" / restore.REQUEST
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(req), encoding="utf-8")
    except OSError as e:
        log.warning("could not write the restore request: %s", type(e).__name__)
        raise HTTPException(500, "could not write the restore request") from e
    log.warning("restore of %s requested (attended); the supervisor will restart the hub", req["backup"])
    return JSONResponse({"ok": True, "message": "restore requested; the hub restarts in a few seconds"}, status_code=202)
