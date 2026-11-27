"""REST routes for the conversation log (the Command Center's Log view).

Included by server.py with the API auth dependency, like ``api_agent``. Reads
the hub's own SQLite database; every string is redacted by ``hub.logview``.
"""
from __future__ import annotations

import logging
import sqlite3
import time

from fastapi import APIRouter, Depends, Query
from fastapi import Response
from fastapi.responses import JSONResponse, PlainTextResponse

from hub import api_auth, logview, memory

log = logging.getLogger("iris.api_logs")

router = APIRouter(prefix="/api/log")


def _with_conn(fn):
    conn: sqlite3.Connection = memory._connect()
    try:
        return fn(conn)
    finally:
        conn.close()


def _err(status: int, msg: str) -> JSONResponse:
    return JSONResponse({"error": msg}, status_code=status)


def _transcript(session_id: str, full: bool) -> dict | None:
    def run(c):
        sid = logview.resolve_session_id(c, session_id)
        return logview.build_transcript(c, sid, full=full) if sid else None
    return _with_conn(run)


@router.get("/sessions")
def log_sessions(limit: int = Query(30, ge=1, le=200), offset: int = Query(0, ge=0),
                 q: str | None = Query(None, max_length=200)) -> JSONResponse:
    return JSONResponse(_with_conn(
        lambda c: logview.list_sessions(c, limit=limit, offset=offset, q=q)))


@router.get("/sessions/{session_id}")
def log_session(session_id: str, full: bool = False) -> JSONResponse:
    tr = _transcript(session_id, full)
    if tr is None:
        return _err(404, "session not found")
    return JSONResponse(tr)


@router.get("/search")
def log_search(q: str = Query(..., min_length=1, max_length=200),
               limit: int = Query(40, ge=1, le=200)) -> JSONResponse:
    return JSONResponse({"q": q, "hits": _with_conn(lambda c: logview.search(c, q, limit=limit))})


@router.get("/tail")
def log_tail(since_id: str | None = Query(None, max_length=40),
             limit: int = Query(100, ge=1, le=500)) -> JSONResponse:
    return JSONResponse(_with_conn(lambda c: logview.tail(c, since_id, limit=limit)))


@router.get("/turns/{turn_id}")
def log_turn(turn_id: int) -> JSONResponse:
    """The full (untruncated, still redacted) content of one turn, e.g. a tool result."""
    t = _with_conn(lambda c: logview.get_turn(c, turn_id))
    if t is None:
        return _err(404, "turn not found")
    return JSONResponse(t)


@router.get("/export/{session_id}")
def log_export(session_id: str, format: str = Query("md", pattern="^(md|json)$")):
    tr = _transcript(session_id, False)
    if tr is None:
        return _err(404, "session not found")
    name = f"iris-{tr['session_id'][:8]}"
    if format == "json":
        return PlainTextResponse(
            logview.to_json(tr), media_type="application/json",
            headers={"Content-Disposition": f'attachment; filename="{name}.json"'})
    return PlainTextResponse(
        logview.to_markdown(tr), media_type="text/markdown; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{name}.md"'})


MAX_CLIENT_LOG = 512 * 1024


_DIAG_MIN_GAP = 5.0
_diag_last = 0.0


@router.post("/diagnostics", dependencies=[Depends(api_auth.require_admin_auth)])
def diagnostics_file(payload: dict | None = None) -> Response:
    """SP-05: the "Create diagnostics file" button. Returns the redacted zip (also kept under <data>/reports).
    The optional ``client_log`` text is the calling app's own log tail; it is scrubbed here like everything else."""
    global _diag_last
    from hub import report
    now = time.monotonic()
    if now - _diag_last < _DIAG_MIN_GAP:   # each call writes a zip to disk: no hammering
        return _err(429, "wait a few seconds before creating another diagnostics file")
    _diag_last = now
    client_log = (payload or {}).get("client_log")
    if client_log is not None and (not isinstance(client_log, str) or len(client_log) > MAX_CLIENT_LOG):
        return _err(413, "client_log must be a string under 512 KB")
    try:
        path = report.build_report(client_log=client_log)
        report.prune(path.parent)
        data = path.read_bytes()
    except OSError:
        log.exception("diagnostics file failed")
        return _err(500, "could not create the diagnostics file")
    _diag_last = time.monotonic()          # the gap runs from when the zip was finished (the self-check takes seconds)
    return Response(data, media_type="application/zip",
                    headers={"Content-Disposition": f'attachment; filename="{path.name}"'})
