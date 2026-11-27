"""Trace: everything observable that happened in a simulated run, stamped with simulated time.

Kinds: ``utterance`` (text, channel, device), ``card`` (the proactive card), ``signal``, ``activity``,
``tool_call`` (step_started), ``tool_result``, ``confirmation``, ``state``, ``device``, ``decision`` (policy
decision log) and ``oauth``. The harness feeds it from the event bus and the in-process utterance listener.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Callable, Iterable

from hub import events


@dataclass
class TraceEvent:
    t: datetime
    kind: str
    data: dict = field(default_factory=dict)

    def get(self, key: str, default: Any = None) -> Any:
        return self.data.get(key, default)


class Trace:
    def __init__(self, now_fn: Callable[[], datetime]) -> None:
        self._now = now_fn
        self.events: list[TraceEvent] = []
        self._sub: events.Subscription | None = None
        self._task: asyncio.Task | None = None

    # -- recording --------------------------------------------------------------------------------------
    def record(self, kind: str, /, **data: Any) -> TraceEvent:
        ev = TraceEvent(self._now(), kind, data)
        self.events.append(ev)
        return ev

    def _on_bus(self, topic: str, payload: dict) -> None:
        if topic == "activity":
            ev = payload.get("event") or {}
            kind = ev.get("kind")
            if kind == "utterance":
                return  # full text arrives through the in-process listener
            mapped = {"step_started": "tool_call", "step_result": "tool_result",
                      "confirmation_requested": "confirmation", "confirmation_resolved": "confirmation"}.get(kind)
            self.record(mapped or "activity", activity=kind, title=ev.get("title"), tool=ev.get("tool"),
                        ok=ev.get("ok"), device=ev.get("device"), data=ev.get("data") or {})
        elif topic == "proactive":
            card = payload.get("card")
            if card:
                self.record("card", **card)
        elif topic == "signals":
            if isinstance(payload, dict) and "kind" in payload and "type" not in payload:
                self.record("signal", **payload)
        elif topic == "autonomy" and isinstance(payload, dict) and "presence" in payload:
            self.record("presence", **payload["presence"])
        elif topic == "goals" and isinstance(payload, dict):
            self.record("goal", **(payload.get("goal") or {}))
        else:
            self.record(topic, **(payload if isinstance(payload, dict) else {"payload": payload}))

    def _on_audit(self, seq: int, row: dict) -> None:
        self.record("audit", seq=seq, action=row.get("action"), decision=row.get("decision"), actor=row.get("actor"),
                    object_type=row.get("object_type"), object_id=row.get("object_id"), detail=row.get("detail_json"))

    def _on_utterance(self, text: str, channel: str, device: str | None) -> None:
        self.record("utterance", text=text, channel=channel, device=device)

    async def _pump(self) -> None:
        assert self._sub is not None
        while True:
            topic, payload = await self._sub.get()
            try:
                self._on_bus(topic, payload)
            except Exception as e:  # noqa: BLE001 - a malformed event must not kill the trace
                self.record("trace_error", topic=topic, error=repr(e))

    def start(self) -> None:
        self._sub = events.subscribe(events.TOPICS)
        self._task = asyncio.get_running_loop().create_task(self._pump())
        events.on_utterance(self._on_utterance)
        from hub.autonomy import audit
        audit.add_listener(self._on_audit)

    async def stop(self) -> None:
        events.remove_utterance_listener(self._on_utterance)
        from hub.autonomy import audit
        audit.remove_listener(self._on_audit)
        if self._sub is not None:
            events.unsubscribe(self._sub)
        if self._task is not None:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
        self._sub = self._task = None

    # -- queries ----------------------------------------------------------------------------------------
    def of(self, kind: str, **match: Any) -> list[TraceEvent]:
        return [e for e in self.events if e.kind == kind and all(e.data.get(k) == v for k, v in match.items())]

    def between(self, t0: datetime, t1: datetime, kinds: Iterable[str] | None = None) -> list[TraceEvent]:
        ks = set(kinds) if kinds else None
        return [e for e in self.events if t0 <= e.t < t1 and (ks is None or e.kind in ks)]

    def __len__(self) -> int:
        return len(self.events)
