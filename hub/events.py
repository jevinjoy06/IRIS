"""In-process async pub/sub — the hub's event bus.

Everything that happens (agent steps, orb-state changes, device changes,
proactive signals) is published here so any number of consumers — /ws
connections that sent ``subscribe``, the future proactive engine, tests — can
watch without the producer knowing about them.

Payloads are the exact WebSocket message shapes from the protocol contract in
docs/plans/2026-11-17-iris-autonomy-design.md (``{"type": "activity", ...}``,
``{"type": "state", ...}``, ``{"type": "devices", ...}``), so a forwarder can
``send_json`` them verbatim.

``publish`` is synchronous and never blocks: a slow subscriber gets its oldest
queued events dropped rather than stalling the agent loop that produced them.
"""
from __future__ import annotations

import asyncio
import contextlib
import contextvars
import logging
import sqlite3
import uuid

from typing import Any, AsyncIterator, Iterable

from hub import clock

log = logging.getLogger("iris.events")

TOPICS: tuple[str, ...] = ("activity", "signals", "devices", "state", "proactive", "oauth", "autonomy", "goals", "live_ingest")

ACTIVITY_KINDS = frozenset({
    "task_started", "plan", "step_started", "step_result", "thought",
    "task_finished", "task_failed", "proactive", "signal",
    "confirmation_requested", "confirmation_resolved",
    "memory_saved", "memory_quarantined",  # P03b: {fact_id, preview<=80, source, sensitive} / {quarantine_id}, no text
    "rule_hit",  # P08b: an owner guard rule fired {rule_id, verdict}
    "utterance",  # metadata only {channel: voice|text, device, chars}; text via events.on_utterance
})

STATES = frozenset({"idle", "listening", "thinking", "acting", "speaking", "attention"})


class Subscription:
    """A bounded queue of events for a set of topics. Async-iterable."""

    def __init__(self, topics: Iterable[str], maxsize: int = 256) -> None:
        self.topics: frozenset[str] = frozenset(t for t in topics if t in TOPICS)
        self.queue: asyncio.Queue[tuple[str, dict]] = asyncio.Queue(maxsize=maxsize)
        self.closed = False
        self.dropped = 0

    def _offer(self, topic: str, payload: dict) -> None:
        if self.closed or topic not in self.topics:
            return
        if self.queue.full():
            try:
                self.queue.get_nowait()
                self.dropped += 1
            except asyncio.QueueEmpty:
                pass
        self.queue.put_nowait((topic, payload))

    async def get(self) -> tuple[str, dict]:
        return await self.queue.get()

    def __aiter__(self) -> AsyncIterator[dict]:
        return self._iter()

    async def _iter(self) -> AsyncIterator[dict]:
        while not self.closed:
            _topic, payload = await self.queue.get()
            yield payload

    def close(self) -> None:
        unsubscribe(self)


# The chat session whose turn is running. brain.process_turn sets it; every
# activity emitted inside that turn (including from tasks it spawns, which copy
# the context) is stamped with it so the Log view can join activity to turns.
current_session: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "iris_current_session", default=None)

# Trigger->goal->event chain depth (autonomy R08). The goal executor sets it while an unattended episode runs; every
# dict payload published inside that context is stamped ``chain_depth`` so the trigger engine can drop loops at its
# depth limit (otherwise only the daily caps bound a trigger -> goal -> event -> trigger cycle).
chain_depth: contextvars.ContextVar[int | None] = contextvars.ContextVar("iris_chain_depth", default=None)

_subs: set[Subscription] = set()
_state: str = "idle"


def subscribe(topics: Iterable[str], maxsize: int = 256) -> Subscription:
    """Register interest in ``topics`` (unknown topic names are ignored)."""
    sub = Subscription(topics, maxsize=maxsize)
    _subs.add(sub)
    return sub


def unsubscribe(sub: Subscription) -> None:
    sub.closed = True
    _subs.discard(sub)


def subscriber_count() -> int:
    return len(_subs)


def has_subscriber(topic: str) -> bool:
    return any(topic in sub.topics for sub in _subs if not sub.closed)


def publish(topic: str, payload: dict) -> None:
    """Fan ``payload`` out to every subscriber of ``topic``. Never raises."""
    if topic not in TOPICS:
        log.warning("publish to unknown topic %r dropped", topic)
        return
    depth = chain_depth.get()
    if depth is not None and isinstance(payload, dict):
        own = payload.get("chain_depth")
        # never lower a depth the payload already carries; the context can only raise it
        payload = {**payload, "chain_depth": max(int(depth), own if isinstance(own, int) and not isinstance(own, bool) else 0)}
    for sub in list(_subs):
        try:
            sub._offer(topic, payload)
        except Exception:  # a broken subscriber must not break the producer
            log.exception("event delivery to subscriber failed")


_BUS_TYPE_KEYS = (("goal", "goal"), ("side_effect", "side_effect"), ("approval", "approval"), ("presence", "autonomy"),
                  ("paused", "autonomy"), ("breaker", "autonomy"), ("grant_id", "autonomy"))


def typed(payload: dict) -> dict:
    """The payload with an explicit ``type`` for clients (autonomy/goal bus payloads are published without one and the
    laptop client used to infer it from the shape). Additive: a payload that already has a ``type`` is returned as is."""
    if not isinstance(payload, dict) or isinstance(payload.get("type"), str):
        return payload
    for key, kind in _BUS_TYPE_KEYS:
        if key in payload:
            return {**payload, "type": kind}
    return payload


@contextlib.contextmanager
def chain_scope(depth: int):
    """Stamp every event published inside (and in tasks started inside) with at least ``depth`` as ``chain_depth``. The ONE
    way every unattended runner call path (executor, trigger episode, scheduler, proactive act) marks its events, so a rule
    that re-matches its own episode's output hits the trigger depth limit. Never lowers an enclosing depth."""
    cur = chain_depth.get()
    tok = chain_depth.set(max(int(depth), cur or 0))
    try:
        yield
    finally:
        chain_depth.reset(tok)


def _now() -> str:
    return clock.get().now().isoformat()


def emit_activity(
    kind: str,
    title: str,
    *,
    task_id: str | None = None,
    detail: str | None = None,
    device: str | None = None,
    tool: str | None = None,
    ok: bool | None = None,
    outcome: str | None = None,
    data: dict[str, Any] | None = None,
    persist: bool = True,
    publish_event: bool = True,
) -> dict:
    """Build a contract-shaped activity event, persist it, and publish it.

    Persistence failures are logged, never raised: the timeline is
    observability, and losing one row must not fail the task it describes.
    Returns the event dict (the ``event`` field of the WS message).
    """
    if kind not in ACTIVITY_KINDS:
        raise ValueError(f"unknown activity kind {kind!r}")
    event = {
        "id": uuid.uuid4().hex,
        "task_id": task_id,
        "ts": _now(),
        "kind": kind,
        "title": str(title)[:300],
        "detail": None if detail is None else str(detail)[:4000],
        "device": device,
        "tool": tool,
        "ok": ok,
        "data": data or {},
    }
    if outcome is not None:
        # task_finished/task_failed: done|partial|declined|failed|cancelled|timed_out.
        # Mirrored into ``data`` so it is persisted with the activity row.
        event["outcome"] = outcome
        event["data"] = {**event["data"], "outcome": outcome}
    session_id = current_session.get()  # stored with the row, not part of the published contract
    if persist:
        try:
            from hub import memory
            memory.insert_activity({**event, "session_id": session_id})
        except (sqlite3.Error, OSError, TypeError, ValueError) as e:
            log.warning("activity persist failed: %s", e)
    if publish_event:
        publish("activity", {"type": "activity", "event": event})
        from hub import logs
        logs.log_activity({**event, "session_id": session_id})
    return event


_utterance_listeners: list = []


def on_utterance(fn) -> None:
    """Register an IN-PROCESS listener ``fn(text, channel, device)`` for final answers. The text never goes
    on the event bus (which fans out to every WebSocket subscriber)."""
    if fn not in _utterance_listeners:
        _utterance_listeners.append(fn)


def remove_utterance_listener(fn) -> None:
    if fn in _utterance_listeners:
        _utterance_listeners.remove(fn)


def emit_utterance(text: str, channel: str, device: str | None) -> None:
    """Record that IRIS spoke/streamed a final answer. The bus event carries metadata only
    (channel, device, length); the full text goes to in-process listeners alone."""
    emit_activity("utterance", "Answered", persist=False, device=device,
                  data={"channel": channel, "device": device, "chars": len(text)})
    for fn in list(_utterance_listeners):
        try:
            fn(text, channel, device)
        except Exception:  # noqa: BLE001 - a listener must not break the answer path
            log.exception("utterance listener failed")


def set_state(state: str) -> None:
    """Publish an orb-state change (deduplicated)."""
    global _state
    if state not in STATES:
        raise ValueError(f"unknown state {state!r}")
    if state == _state:
        return
    _state = state
    publish("state", {"type": "state", "state": state})


def current_state() -> str:
    return _state


def publish_devices(device_list: list[dict]) -> None:
    """Publish the contract's ``devices`` message for the given registry snapshot."""
    publish("devices", {"type": "devices", "devices": [
        {
            "device_id": d.get("device_id"),
            "device_name": d.get("device_name"),
            "can_execute": bool(d.get("can_execute")),
            "context": d.get("context"),
        }
        for d in device_list
    ]})


def reset_for_tests() -> None:
    global _state
    for sub in list(_subs):
        unsubscribe(sub)
    _state = "idle"
