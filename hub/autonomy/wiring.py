"""Autonomy wave-1 wiring (one runtime component): the glue the W1 builders left open.

* ``ws_approvals.register()``: the ``approval_answer`` frame reaches ``autonomy.ws.HANDLERS``.
* one process-wide ``sources.SourceHub``:
    - connector signals (mail.* / calendar.*) from the registry poll loop go through
      ``ingest_connector_event`` (normalised, strict taint) instead of the raw signal;
    - the ``devices`` bus topic feeds ``observe_devices`` (connect / disconnect / context change signals);
    - device-agent ``file_event`` / ``process_event`` frames go to ``on_device_frame`` (called by server.py).
``server.py`` only imports this module and calls ``on_device_frame`` from the ``/ws/agent`` reader.
"""
from __future__ import annotations

import asyncio
import json
import logging
from typing import Any

from hub import events
from hub.autonomy import gate, grants, rules, sources, ws_approvals

log = logging.getLogger("iris.autonomy.wiring")

DEVICE_FRAMES = frozenset({"file_event", "process_event"})
_CONNECTOR_KINDS = ("mail.", "calendar.")

_hub: sources.SourceHub | None = None
_task: asyncio.Task | None = None
_sub: Any = None


def rules_provider() -> tuple[tuple, "rules.RuleContext"]:
    """P08b: the owner's guard rules + the context they are judged in, read on EVERY gate call (I10: edit a rule and the
    next call obeys it). Stored rules are validated on write; a stored list that does not validate gives ONE rule that
    asks about everything, because dropping the owner's rules would loosen the gate (fail closed)."""
    from datetime import datetime
    from hub import settings
    raw = settings.get("guard_rules")
    try:
        parsed = json.loads(raw or "[]")
        rs = tuple(rules.validate_rules(parsed))
    except (ValueError, TypeError):   # json errors and RuleError are ValueErrors
        log.warning("guard_rules is unreadable; asking about every call until it is fixed")
        rs = (rules.Rule("rules-unreadable", {"tool": ["*"]}, "ask", "guard rules could not be read"),)
    return rs, rules.RuleContext(house=_current_house(), now=datetime.now())


def _current_house() -> str:
    """Which house the owner is in, from edge presence (empty = unknown, so rules naming a house fire)."""
    try:
        from hub.edge import registry as edge
        occupied = [h for h, v in edge.which_house().items() if v.get("occupied")]
        return occupied[0] if len(occupied) == 1 else ""
    except Exception:  # noqa: BLE001
        return ""


def source_hub() -> sources.SourceHub:
    global _hub
    if _hub is None:
        _hub = sources.SourceHub()
    return _hub


def on_device_frame(device: str, data: Any) -> bool:
    """A frame from a registered device agent socket. Never raises."""
    try:
        return source_hub().handle_device_message(device, data)
    except Exception:  # noqa: BLE001 - a bad frame must not drop the agent socket
        log.exception("device frame dropped")
        return False


def connector_signal_hook(sig: dict) -> bool:
    """Registry ``signal_hook``: True = consumed (do not also publish the raw signal)."""
    kind = str(sig.get("kind") or "")
    if not kind.startswith(_CONNECTOR_KINDS):
        return False
    data = sig.get("data") if isinstance(sig.get("data"), dict) else {}
    ev = {**data, "type": kind, "id": sig.get("key"), "title": sig.get("title") or data.get("title"),
          "connector": data.get("connector") or sig.get("connector")}
    source_hub().ingest_connector_event(ev)  # False = deduped / rate-limited: still consumed
    return True


async def _devices_loop(sub: events.Subscription) -> None:
    async for payload in sub:
        try:
            source_hub().observe_devices(payload.get("devices") or [])
        except Exception:  # noqa: BLE001
            log.exception("observe_devices failed")


def _start(_rt: Any = None) -> None:
    global _task, _sub
    ws_approvals.register()
    grants.install()  # R03: standing grants as the gate's `grant` provider
    gate.register_provider("rules", rules_provider)  # P08b: owner guard rules (tighten-only)
    from hub.connectors.registry import registry
    registry.signal_hook = connector_signal_hook
    if _task is None or _task.done():
        _sub = events.subscribe(["devices"])
        _task = asyncio.get_running_loop().create_task(_devices_loop(_sub))


async def _stop(_rt: Any = None) -> None:
    global _task, _sub, _hub
    from hub.connectors.registry import registry
    if registry.signal_hook is connector_signal_hook:
        registry.signal_hook = None
    gate.register_provider("rules", None)
    if _sub is not None:
        events.unsubscribe(_sub)
        _sub = None
    t, _task = _task, None
    if t is not None:
        t.cancel()
        await asyncio.gather(t, return_exceptions=True)
    _hub = None


COMPONENT = {"name": "wiring", "start": _start, "stop": _stop}
