"""REST routes for per-turn traces (OP-01). Auth is applied by server.py; output is redacted."""
from __future__ import annotations

import logging

from fastapi import APIRouter, Query
from fastapi.responses import JSONResponse

from hub import memory, trace

log = logging.getLogger("iris.api_traces")
router = APIRouter(prefix="/api/traces")


def _with_conn(fn):
    conn = memory._connect()
    try:
        return fn(conn)
    finally:
        conn.close()


@router.get("")
def list_traces(limit: int = Query(20, ge=1, le=200), slow: bool = False) -> JSONResponse:
    return JSONResponse({"traces": _with_conn(
        lambda c: trace.slowest(c, limit) if slow else trace.recent(c, limit))})


@router.get("/stats")
def trace_stats(since: str | None = Query(None, max_length=8)) -> JSONResponse:
    try:
        delta = trace.parse_since(since)
    except ValueError as e:
        return JSONResponse({"error": str(e)}, status_code=400)
    return JSONResponse(_with_conn(lambda c: trace.stats(c, delta)))
