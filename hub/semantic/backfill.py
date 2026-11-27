"""Backfill job for ME-01: embeds facts and procedures that have no vector yet.

Batched (``BATCH`` rows per transaction), resumable (progress is the ``sem_vectors`` table itself: a killed run simply
leaves the unfinished rows pending), throttled (``THROTTLE_S`` pause between batches), idle-only (no agent call in flight)
and cancellable (``stop`` Event, checked between batches and rows). It runs in one daemon thread, never on the event loop or
inside a turn. Credential-shaped or quality-rejected facts are never embedded.
"""
from __future__ import annotations

import logging
import threading
import time
from typing import Callable

from hub.semantic import embed, store

log = logging.getLogger("iris.semantic")

BATCH = 16
THROTTLE_S = 0.25
IDLE_POLL_S = 30.0
BUSY_POLL_S = 5.0
EMBED_CHUNK = 4            # rows embedded per model call: the shared model is held for one small chunk, never a whole batch
BACKOFF_MAX_S = 300.0


def default_idle() -> bool:
    """True when no agent model call is in flight (models._agent_inflight == 0). Unknown means busy."""
    try:
        from hub import models
        return int(getattr(models, "_agent_inflight", 0)) == 0
    except Exception:  # noqa: BLE001
        return False


def _embeddable(kind: str, text: str) -> bool:
    if kind != "fact":
        return bool(text.strip())
    from hub import memory_quality as mq
    return bool(text.strip()) and mq.suspect_reason(text) is None and "credential" not in mq.sensitive_categories(text)


def run_batch(emb: embed.Embedder | None = None, *, batch: int = BATCH, stop: threading.Event | None = None,
              idle: Callable[[], bool] | None = None) -> int:
    """Embed up to ``batch`` pending rows (facts first, then procedures). Returns rows stored; 0 = nothing left.
    Rows that fail the quality filter get no vector and are skipped (they stay out of the pending count via a skip set
    per call, and are simply retried by the next call; the filter is cheap)."""
    from hub import memory
    emb = emb or embed.get_embedder(load=False)
    if emb is None:
        return 0
    done = 0
    with memory._connect() as conn:
        store.ensure_schema(conn)
        if store.purge_other_models(conn, emb.model_id, emb.dim):
            log.info("semantic: vectors from another model/dimension dropped; rebuilding")
        store.purge_orphans(conn)
        conn.commit()
        for kind in store.KINDS:
            if kind == "procedure" and not store._has(conn, "table", "procedures"):
                continue
            # over-fetch so rows that are not embeddable do not starve the batch
            rows = [(i, t) for i, t in store.pending(conn, kind, emb.model_id, batch * 4) if _embeddable(kind, t)]
            rows = rows[:max(0, batch - done)]
            if not rows or (stop is not None and stop.is_set()):
                continue
            for c in range(0, len(rows), EMBED_CHUNK):
                if (stop is not None and stop.is_set()) or (idle is not None and not idle()):
                    break                                   # yield the model back to turns between small chunks
                chunk = rows[c:c + EMBED_CHUNK]
                vecs = emb.embed([t for _, t in chunk])
                for (rid, text), vec in zip(chunk, vecs):
                    if len(vec) != emb.dim:
                        raise ValueError("embedder returned a vector of the wrong dimension")
                    if store.put(conn, kind, rid, emb.model_id, vec, text):   # False: edited meanwhile / non-finite
                        done += 1
                conn.commit()
            if done >= batch:
                break
    return done


def remaining() -> int:
    from hub import memory
    emb = embed.get_embedder(load=False)
    if emb is None:
        return -1
    try:
        with memory._connect() as conn:
            store.ensure_schema(conn)
            return store.pending_count(conn, emb.model_id)
    except Exception:  # noqa: BLE001
        return -1


class Backfiller:
    def __init__(self, idle_fn: Callable[[], bool] = default_idle, enabled_fn: Callable[[], bool] | None = None) -> None:
        from hub.semantic import hybrid
        self._idle = idle_fn
        self._enabled = enabled_fn or hybrid.enabled
        self.stop = threading.Event()
        self.wake = threading.Event()
        self.thread: threading.Thread | None = None
        self.processed = 0
        self.last_error = ""
        self.failures = 0                      # consecutive failed ticks (drives the restart backoff)

    def step(self) -> float:
        """One scheduler tick; returns seconds to wait before the next one."""
        if not self._enabled():
            return IDLE_POLL_S
        emb = embed.ensure_loaded()            # may take seconds: this is the background thread
        if emb is None:
            return IDLE_POLL_S * 4
        if not self._idle():
            return BUSY_POLL_S
        try:
            n = run_batch(emb, stop=self.stop, idle=self._idle)
        except Exception as e:  # noqa: BLE001 - keep the thread alive; keyword search still works
            self.last_error = type(e).__name__
            log.warning("semantic backfill batch failed (%s)", self.last_error)
            return IDLE_POLL_S
        self.processed += n
        return THROTTLE_S if n else IDLE_POLL_S

    def _safe_step(self) -> float:
        """``step`` with the whole body guarded: any unexpected error is logged (type only) and the loop restarts after an
        exponential backoff (5 s doubling to ``BACKOFF_MAX_S``) instead of silently ending the thread."""
        try:
            wait = self.step()
            self.failures = 0
            return wait
        except Exception as e:  # noqa: BLE001
            self.failures += 1
            self.last_error = type(e).__name__
            wait = min(BACKOFF_MAX_S, 5.0 * 2 ** min(self.failures - 1, 10))
            log.warning("semantic backfill tick failed (%s); retrying in %.0fs", self.last_error, wait)
            return wait

    def _loop(self) -> None:
        while not self.stop.is_set():
            wait = self._safe_step()
            self.wake.wait(timeout=wait)
            self.wake.clear()

    def start(self) -> None:
        if self.thread and self.thread.is_alive():
            return
        self.stop.clear()
        self.thread = threading.Thread(target=self._loop, name="iris-semantic-backfill", daemon=True)
        self.thread.start()

    def cancel(self, join_s: float = 2.0) -> None:
        self.stop.set()
        self.wake.set()
        if self.thread:
            self.thread.join(join_s)


_lock = threading.Lock()
_backfiller: Backfiller | None = None


def ensure_started() -> bool:
    """Start the background backfiller once (idempotent). False when the feature is off."""
    global _backfiller
    from hub.semantic import hybrid
    if not hybrid.enabled():
        return False
    with _lock:
        if _backfiller is None:
            _backfiller = Backfiller()
        _backfiller.start()
    return True


def notify_dirty() -> None:
    """A fact/procedure was written: wake the backfiller if it is running. Costs nothing when the feature is off."""
    b = _backfiller
    if b is not None:
        b.wake.set()


def stop_background() -> None:
    global _backfiller
    with _lock:
        b, _backfiller = _backfiller, None
    if b is not None:
        b.cancel()
