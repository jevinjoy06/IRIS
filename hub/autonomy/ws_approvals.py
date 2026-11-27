"""WebSocket side of approvals: the ``approval_answer`` message (autonomy v2, R04).

    client -> hub   {"type": "approval_answer", "id": "<approval id>", "approved": true|false}
    hub -> client   {"type": "approval_result", "id": ..., "ok": bool, "status": ..., "error": ...}

Only a socket whose principal holds the ``admin`` scope may answer (same check ``server.py`` uses for its other
admin frames); only a literal JSON ``true`` approves. ``server.py`` already routes any type in
``autonomy.ws.HANDLERS`` here, so wiring is ``ws_approvals.register()`` once (runtime start or the ws.py hand-off).
The session-binding of live confirmations is the separate ``confirm_response`` path owned by server.py.
"""
from __future__ import annotations

import logging
from typing import Any

from hub import api_auth
from hub.autonomy import approvals
from hub.autonomy import ws as autonomy_ws
from hub.autonomy.api_approvals import decider_id

log = logging.getLogger("iris.autonomy.ws_approvals")

TYPE = "approval_answer"


async def handle_approval_answer(ws: Any, data: dict, agent_state: dict) -> None:
    approval_id = data.get("id")

    async def reply(**kw: Any) -> None:
        await ws.send_json({"type": "approval_result", "id": approval_id if isinstance(approval_id, str) else None, **kw})

    principal = getattr(getattr(ws, "state", None), "principal", None)
    if not api_auth.can_write_autonomy(principal):
        await reply(ok=False, status=None, error="approving needs the admin scope and an owner or admin-client credential")
        return
    if not isinstance(approval_id, str) or not approval_id:
        await reply(ok=False, status=None, error="id is required")
        return
    try:
        row = approvals.decide(approval_id, data.get("approved") is True, decider_id(principal))
    except approvals.NotFound:
        await reply(ok=False, status=None, error="no such approval")
    except approvals.IllegalState as e:
        await reply(ok=False, status=None, error=str(e))
    except approvals.Refused as e:
        await reply(ok=False, status="expired", error=str(e))
    else:
        await reply(ok=True, status=row["status"], error=None)


def register() -> None:
    """Idempotent: install the handler in ``hub.autonomy.ws.HANDLERS``."""
    autonomy_ws.HANDLERS[TYPE] = handle_approval_answer
