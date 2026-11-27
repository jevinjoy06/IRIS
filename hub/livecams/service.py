"""Shared plumbing for the live-ingest tools, watches and REST API (design sections 3, 4, 7, 9).

* ``resolve(query)``: catalog entry -> ``IngestSpec`` or an exact refusal reason ("YouTube feeds can be shown, not analysed").
* ``grab(spec)``: one policy-approved fetch -> decode -> normalised frame in the RAM ``FrameBuffer``. All network
  goes through ``fetch.fetch_sample`` (the guarded getter); nothing is written to disk.
* ``permissions``: per-feed owner toggles (look / watch), default on, stored as a tiny JSON file (no frames, no text).
* ``activity``: an in-memory record of in-flight operations + the ``live_ingest`` event so the UI chip follows.
* ``audit_op``: one ``stream_events`` metadata row (never an image or model text) per operation.
"""
from __future__ import annotations

import asyncio
import json
import logging
import threading
import time
from typing import Any

from hub import events, livecams
from hub.livecams import decode, fetch, frames, ingest_policy

log = logging.getLogger("iris.livecams.service")

YOUTUBE_MSG = "YouTube feeds can be shown, not analysed. Try NASA TV."
SNAPSHOT_REUSE_S = 10.0
PERMISSION_KEYS = ("look", "watch")

_health: dict[str, fetch.FeedHealth] = {}
_etag: dict[str, tuple[str | None, str | None]] = {}
_grab_locks: dict[str, asyncio.Lock] = {}


# --------------------------------------------------------------------------- permissions
def _perm_path():
    from hub import paths
    return paths.data_dir() / "live_ingest_permissions.json"


_perm_lock = threading.Lock()


def _read_perms() -> dict:
    try:
        data = json.loads(_perm_path().read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as e:
        log.warning("live ingest permissions unreadable, defaulting to allowed-by-policy only: %s", type(e).__name__)
        return {}
    return data if isinstance(data, dict) else {}


def permissions(feed_id: str) -> dict[str, bool]:
    raw = _read_perms().get(feed_id)
    raw = raw if isinstance(raw, dict) else {}
    return {k: (raw[k] if isinstance(raw.get(k), bool) else True) for k in PERMISSION_KEYS}


def set_permissions(feed_id: str, **changes: Any) -> dict[str, bool]:
    """Owner toggles for one feed. Only booleans for look/watch are accepted (ValueError otherwise)."""
    bad = [k for k in changes if k not in PERMISSION_KEYS]
    if bad or not all(isinstance(v, bool) for v in changes.values()):
        raise ValueError("permission keys are look and watch (booleans)")
    with _perm_lock:
        data = _read_perms()
        cur = {**permissions(feed_id), **changes}
        data[feed_id] = cur
        p = _perm_path()
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, sort_keys=True), encoding="utf-8")
        tmp.replace(p)
    return cur


# --------------------------------------------------------------------------- resolution
def reason_not_ingestible(entry: dict) -> str:
    """Exact reason a catalog entry is view-only."""
    kind = entry.get("kind")
    if kind == "youtube-live" or kind == "youtube" or str(kind).startswith("youtube"):
        return YOUTUBE_MSG
    if entry.get("owner") or entry.get("analysis_allowed") is not True:
        return "this feed's terms have not been confirmed for analysis (view only)"
    if ingest_policy.private_reason(entry.get("url")):
        return "this feed is not a public feed IRIS may fetch"
    return "this feed can be shown but not analysed"


def resolve(query: object) -> tuple[ingest_policy.IngestSpec | None, str]:
    """(spec, "") for a query that names an ingestible feed, else (None, exact reason)."""
    if not isinstance(query, str) or not query.strip():
        return None, "say which feed (try list_feeds)"
    q = query.strip()
    ents = livecams.catalog()
    exact = [e for e in ents if e["id"] == q]
    found = exact or livecams.match(q, ents)
    if not found:
        return None, f"no live feed matches {q[:60]!r}; use list_feeds to see what is available"
    for e in found:
        spec = ingest_policy.spec_for(e)
        if spec:
            if spec.method == "hls" and not decode.find_ffmpeg():
                return None, "this feed needs ffmpeg, which is not installed"
            return spec, ""
    return None, reason_not_ingestible(found[0])


def feed_rows(filter_text: str = "") -> list[dict]:
    """Catalog rows with ingest status + reason (no URLs)."""
    rows = []
    ffmpeg = bool(decode.find_ffmpeg())
    for e in livecams.list_entries(filter_text)[:50]:
        spec = ingest_policy.spec_for(e)
        row = {"id": e["id"], "name": e["name"], "place": e["place"], "provider": e["provider"],
               "ingest": "frames" if spec else "view_only"}
        if not spec:
            row["reason"] = reason_not_ingestible(e)
        elif spec.method == "hls" and not ffmpeg:
            row["ingest"], row["reason"] = "view_only", "needs ffmpeg"
        else:
            row["permission"] = permissions(e["id"])
        rows.append(row)
    return rows


# --------------------------------------------------------------------------- activity (indicator chip)
_active: dict[int, dict] = {}
_active_seq = 0
_last: dict | None = None
_act_lock = threading.Lock()


def _publish_state() -> None:
    with _act_lock:
        payload = {"looking": bool(_active), "feeds": sorted({a["feed_id"] for a in _active.values()}),
                   "watches": _watch_count(), "last": _last}
    try:
        events.publish("live_ingest", payload)
    except Exception as e:  # noqa: BLE001 - the indicator must never break the operation
        log.warning("live_ingest event publish failed: %s", type(e).__name__)


def _watch_count() -> int:
    try:
        from hub.livecams import watch
        return watch.MANAGER.active_count()
    except Exception:  # noqa: BLE001
        return 0


class activity:
    """Context manager marking one in-flight operation (op: snapshot|describe|watch_check)."""

    def __init__(self, feed_id: str, op: str):
        self.feed_id, self.op = feed_id, op

    def __enter__(self):
        global _active_seq
        with _act_lock:
            _active_seq += 1
            self.key = _active_seq
            _active[self.key] = {"feed_id": self.feed_id, "op": self.op, "since": time.time()}
        _publish_state()
        return self

    def __exit__(self, *exc):
        global _last
        with _act_lock:
            _active.pop(self.key, None)
            _last = {"feed_id": self.feed_id, "op": self.op, "ts": time.time()}
        _publish_state()
        return False


def active_ops() -> list[dict]:
    with _act_lock:
        return [dict(a) for a in _active.values()]


def notify_changed() -> None:
    _publish_state()


# --------------------------------------------------------------------------- audit
def audit_op(feed_id: str, op: str, *, frames_n: int = 0, model: str = "", outcome: str = "ok", gpu_s: float = 0.0,
             scrubbed: int = 0, note: str = "") -> None:
    try:
        from hub.privacy import inventory
        inventory.record_stream_event(feed_id, op, frames_n, model, outcome, gpu_s, scrubbed, note)
    except Exception as e:  # noqa: BLE001
        log.warning("stream audit failed: %s", type(e).__name__)


# --------------------------------------------------------------------------- grabbing
def health_for(feed_id: str) -> fetch.FeedHealth:
    return _health.setdefault(feed_id, fetch.FeedHealth())


async def grab(spec: ingest_policy.IngestSpec, *, side: int = decode.MAX_SIDE, reuse_s: float | None = None
               ) -> tuple[frames.Frame, bool]:
    """(frame, fresh). Raises ``fetch.FetchError`` or ``decode.DecodeError``; both messages are already clean."""
    if reuse_s:
        fr = frames.BUFFER.latest(spec.entry_id, reuse_s)
        if fr is not None:
            return fr, False
    lock = _grab_locks.setdefault(spec.entry_id, asyncio.Lock())
    async with lock:
        etag, lm = _etag.get(spec.entry_id, (None, None))
        sample = await fetch.fetch_sample(spec, etag=etag, last_modified=lm, health=health_for(spec.entry_id))
        if sample.not_modified:
            fr = frames.BUFFER.latest(spec.entry_id)
            if fr is not None:
                return fr, False
            _etag.pop(spec.entry_id, None)
            sample = await fetch.fetch_sample(spec, health=health_for(spec.entry_id))
        if sample.kind == "jpeg":
            data, w, h = await asyncio.to_thread(decode.normalize_jpeg, sample.data, side)
            _etag[spec.entry_id] = (sample.etag, sample.last_modified)
        else:
            data, w, h = await decode.decode_segment(sample.data, sample.container or "mpegts", sample.init, side)
        return frames.BUFFER.add(spec.entry_id, data, w, h), True


def clear_state() -> None:
    """Kill switch / disable: drop every frame and conditional-GET memory."""
    frames.clear_all()
    _etag.clear()
