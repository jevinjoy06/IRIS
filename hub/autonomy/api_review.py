"""REST for the Autonomy UI's digest / explain / undo (mounted by ``hub/autonomy/api.py``).

    GET  /api/digest/latest              the newest composed digest (or {"digest": null}); admin scope
    GET  /api/explain?action_id=<ref>    why IRIS did something ("last", a journal id, "journal:<n>", "audit:<n>",
                                         a nudge id); admin scope. ``ref`` is accepted as an alias.
    POST /api/undo {"journal_id": n}     undo one journal row; autonomy WRITER credential only (403 otherwise)

Every text field comes from the digest/explain/undo modules, which only emit fenced (``«...»``) or allow-pattern
text, so tainted source content never reaches the page as free text. Never raises past the HTTP layer.
"""
from __future__ import annotations

import json
import re
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from hub.api_auth import require_admin_auth, require_autonomy_writer
from hub.autonomy import digest, explain, undo

router = APIRouter()

_REF = re.compile(r"[A-Za-z0-9_:\-]{1,60}")


def _latest_digest() -> dict | None:
    conn = digest._conn()
    try:
        if not digest._table(conn, "digests"):
            return None
        row = conn.execute("SELECT * FROM digests ORDER BY composed_at DESC, id DESC LIMIT 1").fetchone()
    finally:
        conn.close()
    if row is None:
        return None
    try:
        sections = json.loads(row["sections_json"] or "{}")
    except (json.JSONDecodeError, TypeError):
        sections = {}
    if not isinstance(sections, dict):
        sections = {}
    return {"id": row["id"], "kind": row["kind"], "window_start": row["window_start"], "window_end": row["window_end"],
            "composed_at": row["composed_at"], "delivered_at": row["delivered_at"], "text": row["text"],
            "polished": bool(row["polished"]), "sections": sections,
            "counts": {k: len(v) for k, v in sections.items() if isinstance(v, list)}}


@router.get("/api/digest/latest", dependencies=[Depends(require_admin_auth)])
async def digest_latest() -> JSONResponse:
    return JSONResponse({"digest": _latest_digest()})


@router.get("/api/explain", dependencies=[Depends(require_admin_auth)])
async def explain_action(action_id: str | None = Query(default=None, max_length=60),
                         ref: str | None = Query(default=None, max_length=60)) -> JSONResponse:
    which = (action_id or ref or "last").strip()
    if not _REF.fullmatch(which):
        raise HTTPException(422, "action_id must be 'last', a journal id, or an id like journal:12 / audit:7")
    return JSONResponse(explain.explain(which))


class UndoIn(BaseModel):
    journal_id: int = Field(ge=1, le=2**53)


@router.post("/api/undo", dependencies=[Depends(require_autonomy_writer)])
async def undo_action(body: UndoIn) -> JSONResponse:
    # No socket here, so an inverse that must ask the user is declined (fail closed) rather than auto-approved.
    out: dict[str, Any] = await undo.run(body.journal_id, ws=None, voice=False)
    return JSONResponse(out)
