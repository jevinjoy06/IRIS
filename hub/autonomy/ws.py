"""WebSocket extension table: ``/ws`` message types owned by autonomy modules.

``server.py`` routes any message whose ``type`` is a key of ``HANDLERS`` to
``await HANDLERS[type](ws, data, agent_state)``. One line per chunk; append only.
"""
from __future__ import annotations

import logging
from typing import Any, Awaitable, Callable

log = logging.getLogger("iris.autonomy.ws")

Handler = Callable[[Any, dict, dict], Awaitable[None]]

HANDLERS: dict[str, Handler] = {}


async def dispatch(ws: Any, data: dict, agent_state: dict) -> bool:
    """Run the handler for ``data['type']``; returns False if none. A failing handler never kills the socket."""
    handler = HANDLERS.get(str(data.get("type")))
    if handler is None:
        return False
    try:
        await handler(ws, data, agent_state)
    except Exception:  # noqa: BLE001 - one bad handler must not drop the client
        log.exception("autonomy ws handler %s failed", data.get("type"))
    return True
