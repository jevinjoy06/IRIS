"""REST for watches (mounted by ``hub/autonomy/api.py`` under the API auth dependency; mutations need the writer).

    GET    /api/watches[?status=]                    list (no page text)
    GET    /api/watches/{id}                         watch + last 20 changes (excerpt/diff flagged untrusted)
    POST   /api/watches                              create (owner/UI path: created_via=ui, taint none)
    PATCH  /api/watches/{id}                         label/interval/notify/auto_summary/expires_at/status
    DELETE /api/watches/{id}                         soft delete
    POST   /api/watches/{id}/check                   check now (1/min per watch, 20/day total)
    POST   /api/watches/{id}/changes/{cid}/summarize on-demand summary (429 at the daily cap)
"""
from __future__ import annotations

import asyncio
import time

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from hub.api_auth import require_autonomy_writer
from hub.watch import checks, runner, store, summarize

router = APIRouter()

CHECK_COOLDOWN_S = 60
CHECK_PER_DAY = 20
_last_check: dict[str, float] = {}
_check_day: dict[str, int] = {}


def reset_for_tests() -> None:
    _last_check.clear()
    _check_day.clear()


def _err(e: Exception) -> HTTPException:
    return HTTPException(404 if isinstance(e, store.NotFound) else 400, str(e))


class WatchIn(BaseModel):
    kind: str = Field(max_length=10)
    target: str = Field(max_length=2000)
    label: str | None = Field(None, max_length=200)
    selector: str | None = Field(None, max_length=200)
    anchor: str | None = Field(None, max_length=200)
    condition: dict | None = None
    every: str | None = Field(None, max_length=20)
    notify: str | None = Field(None, max_length=20)
    days: int | None = None


class WatchPatch(BaseModel):
    label: str | None = Field(None, max_length=200)
    interval: str | None = Field(None, max_length=20)
    notify: str | None = Field(None, max_length=20)
    auto_summary: bool | None = None
    expires_at: str | None = Field(None, max_length=30)
    status: str | None = Field(None, max_length=10)
    confirm_label: str | None = Field(None, max_length=200)


@router.get("/api/watches")
async def list_watches(status: str | None = Query(None, max_length=10)):
    return {"watches": store.list_watches(status)}


@router.get("/api/watches/{wid}")
async def get_watch(wid: str):
    try:
        w = store.get(wid)
    except store.WatchError as e:
        raise _err(e) from None
    return {"watch": w, "changes": store.recent_changes(wid, 20), "untrusted": True}


@router.post("/api/watches", dependencies=[Depends(require_autonomy_writer)])
async def create_watch(body: WatchIn):
    try:
        w = store.add(**body.model_dump(), created_via="ui", taint="none")
    except store.WatchError as e:
        raise _err(e) from None
    return {"watch": w}


@router.patch("/api/watches/{wid}", dependencies=[Depends(require_autonomy_writer)])
async def patch_watch(wid: str, body: WatchPatch):
    try:
        return {"watch": store.update(wid, body.model_dump(exclude_unset=True), via="ui")}
    except store.WatchError as e:
        raise _err(e) from None


@router.delete("/api/watches/{wid}", dependencies=[Depends(require_autonomy_writer)])
async def delete_watch(wid: str):
    try:
        store.set_status(wid, "delete", via="ui")
    except store.WatchError as e:
        raise _err(e) from None
    return {"ok": True}


@router.post("/api/watches/{wid}/check", dependencies=[Depends(require_autonomy_writer)])
async def check_now(wid: str):
    try:
        cur = store.get(wid)
    except store.WatchError as e:
        raise _err(e) from None
    if cur["status"] not in ("active", "error", "paused"):
        raise HTTPException(409, f"a {cur['status']} watch cannot be checked")
    now = time.monotonic()
    day = store.day_key()
    if now - _last_check.get(wid, -1e9) < CHECK_COOLDOWN_S:
        raise HTTPException(429, "checked a moment ago; try again in a minute")
    if _check_day.get(day, 0) >= CHECK_PER_DAY:
        raise HTTPException(429, "daily manual-check limit reached")
    from hub.autonomy import killswitch
    if not runner.enabled() or killswitch.is_paused():
        raise HTTPException(409, "watches are paused (kill switch or watch setting off)")
    if cur["kind"] in ("web", "feed") and runner._web_blocked():
        raise HTTPException(409, "network checks are paused (local-only mode)")
    _last_check[wid] = now
    _check_day[day] = _check_day.get(day, 0) + 1
    with store.connect() as conn:
        r = conn.execute("SELECT * FROM watches WHERE id=?", (wid,)).fetchone()
    w = store._public(r)
    w.update(target=r["target"], etag=None, last_modified=None, fail_count=r["fail_count"],
             condition_state=r["condition_state"])
    try:
        res = await asyncio.wait_for(checks.run_check(w), timeout=25)
    except Exception as e:  # noqa: BLE001
        res = checks.CheckResult(False, error=f"check failed: {type(e).__name__}")
    out = runner.apply_result(w, res, store.now_dt())
    return {"ok": res.ok, "changed": out["changed"], "error": out.get("error")}


@router.post("/api/watches/{wid}/changes/{cid}/summarize", dependencies=[Depends(require_autonomy_writer)])
async def summarize_change(wid: str, cid: int):
    try:
        s = await summarize.summarize_change(wid, cid)
    except summarize.SummaryCapReached as e:
        return JSONResponse({"detail": str(e)}, status_code=429)
    except store.WatchError as e:
        raise _err(e) from None
    return {"summary": s, "untrusted": True, "note": "Summary of page text (may be wrong)"}
