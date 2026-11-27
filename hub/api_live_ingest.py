"""REST for live ingest (docs/plans/2026-11-20-live-ingest-design.md section 7.2). Owner (``admin`` scope) only.

Every route sits behind ``auth.require_api_auth`` (via the admin dependency) and every mutation additionally needs a
writer credential (``api_auth.require_autonomy_writer``: admin scope AND owner/local_owner/admin_client kind).

* ``GET  /api/live-ingest/status``                 enabled, ffmpeg, in-flight ops, watches, buffer stats, budgets.
* ``GET  /api/live-ingest/feeds``                  ingestible / view-only rows with reasons and per-feed toggles.
* ``GET|PUT /api/live-ingest/feeds/{id}/permission``  ``{look, watch}`` owner toggles.
* ``GET  /api/live-ingest/watches``; ``POST /api/live-ingest/watches`` (create: feed, condition, duration_min, interval_s);
                                                   ``POST .../watches/{id}/pause|resume``; ``DELETE .../watches/{id}``.
* ``POST /api/live-ingest/stop``                   stop every watch and drop every buffered frame (same as the kill switch).
* ``GET  /api/live-ingest/frame/{ref}``            320 px JPEG thumbnail of a still-buffered frame (410 once evicted);
                                                   ``Cache-Control: no-store``.
* ``GET  /api/live-ingest/log``                    ``stream_events`` metadata rows (never an image or model text).

Owner-added feed probe/confirm (design 2.4) is not part of this build: owner entries are never ingestible (decision D3).
"""
from __future__ import annotations

import logging

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel, ConfigDict, Field, StrictBool

from hub import api_auth, auth
from hub.autonomy import audit
from hub.livecams import decode, frames, ingest_policy, service, watch

log = logging.getLogger("iris.api.live_ingest")

router = APIRouter(prefix="/api/live-ingest",
                   dependencies=[Depends(auth.require_api_auth), Depends(api_auth.require_admin_auth)])
_WRITER = [Depends(api_auth.require_autonomy_writer)]
THUMB_SIDE = 320
_FEED_ID_MAX = 80


class Permission(BaseModel):
    model_config = ConfigDict(extra="forbid")
    look: StrictBool | None = None
    watch: StrictBool | None = None


class NewWatch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    feed: str = Field(min_length=1, max_length=_FEED_ID_MAX)
    condition: str = Field(min_length=1, max_length=300)
    duration_min: int | None = Field(default=None, ge=1, le=240)
    interval_s: int | None = Field(default=None, ge=10, le=3600)


def _audit(action: str, obj: str, detail: dict | None = None) -> None:
    try:
        audit.record("user", action, "live_ingest", obj, initiator="user", source="api", detail=detail or {})
    except Exception as e:  # noqa: BLE001 - never block an owner stop on audit trouble
        log.warning("live ingest audit failed: %s", type(e).__name__)


def _known_feed(feed_id: str) -> None:
    from hub import livecams
    if len(feed_id) > _FEED_ID_MAX or not any(e["id"] == feed_id for e in livecams.catalog()):
        raise HTTPException(status_code=404, detail="unknown feed")


@router.get("/status")
def status() -> dict:
    budgets = None
    try:
        from hub.autonomy import budgets as b
        budgets = b.check_global()
    except Exception as e:  # noqa: BLE001
        log.warning("budget status unavailable: %s", type(e).__name__)
    return {"enabled": ingest_policy.enabled(), "reason": ingest_policy.disabled_reason(),
            "ffmpeg": bool(decode.find_ffmpeg()), "active": service.active_ops(), "watches": watch.MANAGER.list(),
            "buffer": frames.BUFFER.stats(), "budgets": budgets}


@router.get("/feeds")
def feeds() -> dict:
    return {"feeds": service.feed_rows()}


@router.get("/watches")
def watches() -> dict:
    return {"watches": watch.MANAGER.list()}


@router.post("/watches", dependencies=_WRITER)
async def create_watch(body: NewWatch) -> dict:
    """Owner-created watch ("tell me when ..."): the same L8 engine and every gate as the ``watch_feed`` tool."""
    spec, _why = service.resolve(body.feed) if ingest_policy.enabled() else (None, "")
    if spec is not None and spec.entry_id != body.feed:
        # exact catalog id only (the agent tool may fuzzy-match a name; the owner UI always sends ids)
        raise HTTPException(status_code=409, detail="unknown feed id")
    try:
        w = await watch.MANAGER.start(body.feed, body.condition, duration_min=body.duration_min,
                                      interval_s=body.interval_s, device="owner-ui")
    except watch.WatchError as e:
        raise HTTPException(status_code=409, detail=str(e)) from e
    _audit("live_ingest_watch_create", w["id"], {"feed": w["feed_id"]})
    return {"ok": True, "watch": w}


@router.post("/stop", dependencies=_WRITER)
def stop_all() -> dict:
    n = watch.MANAGER.stop_all("stopped by you")
    _audit("live_ingest_stop_all", "all", {"stopped": n})
    return {"ok": True, "stopped": n}


@router.post("/watches/{watch_id}/pause", dependencies=_WRITER)
def pause(watch_id: str) -> dict:
    if not watch.MANAGER.pause(watch_id):
        raise HTTPException(status_code=404, detail="no active watch with that id")
    return {"ok": True}


@router.post("/watches/{watch_id}/resume", dependencies=_WRITER)
def resume(watch_id: str) -> dict:
    if not watch.MANAGER.resume(watch_id):
        raise HTTPException(status_code=409, detail="that watch is not paused (or live ingest is off)")
    return {"ok": True}


@router.delete("/watches/{watch_id}", dependencies=_WRITER)
def delete(watch_id: str) -> dict:
    if not watch.MANAGER.delete(watch_id):
        raise HTTPException(status_code=404, detail="no watch with that id")
    _audit("live_ingest_watch_delete", watch_id)
    return {"ok": True}


@router.get("/feeds/{feed_id}/permission")
def get_permission(feed_id: str) -> dict:
    _known_feed(feed_id)
    return service.permissions(feed_id)


@router.put("/feeds/{feed_id}/permission", dependencies=_WRITER)
def put_permission(feed_id: str, body: Permission) -> dict:
    _known_feed(feed_id)
    changes = {k: v for k, v in body.model_dump().items() if v is not None}
    try:
        cur = service.set_permissions(feed_id, **changes)
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e)) from e
    if changes.get("watch") is False:      # revoking watch ends this feed's running watches
        for w in watch.MANAGER.list():
            if w["feed_id"] == feed_id:
                watch.MANAGER.stop(w["id"], "watching this feed was switched off")
    _audit("live_ingest_permission", feed_id, changes)
    return cur


@router.get("/frame/{ref}")
def frame(ref: str) -> Response:
    fr = frames.BUFFER.get_ref(ref) if len(ref) <= 160 else None
    if fr is None:
        raise HTTPException(status_code=410, detail="that frame is no longer buffered",
                            headers={"Cache-Control": "no-store"})
    try:
        data, _w, _h = decode.normalize_jpeg(fr.jpeg, THUMB_SIDE)
    except decode.DecodeError as e:
        raise HTTPException(status_code=422, detail="frame could not be rendered") from e
    return Response(content=data, media_type="image/jpeg",
                    headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"})


@router.get("/log")
def stream_log(limit: int = 100) -> dict:
    from hub.privacy import inventory
    return {"events": inventory.stream_log(limit)}
