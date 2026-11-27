"""Canvas LMS connector (READ-ONLY): assignments, courses, announcements, and (as the separate ``grades``
connector) current grades. The token and base URL come from the connector settings; the token lives only in the
SecretStore. See docs/connectors/canvas.md. Discovered by hub.connectors.registry via ``CONNECTORS``."""
from __future__ import annotations

import logging

from hub.connectors.base import CallContext, Connector, ConnectorError
from hub.connectors.canvas import client, policy, school, tools
from hub.connectors.canvas.manifest import GRADES_MANIFEST, GRADES_SPEC, MANIFEST, SPECS, WHATIF_SPEC
from hub.connectors.canvas.school import upcoming_for_proactive  # noqa: F401 - for the proactive layer (not wired here)
from hub.connectors.canvas.policy import POLICY  # noqa: F401

TOOL_DEFINITIONS = [{"type": "function", "function": {"name": n, "description": d, "parameters": p}}
                    for n, (d, p) in {**SPECS, "grades_check": GRADES_SPEC, "canvas_grade_whatif": WHATIF_SPEC}.items()]
tools.TOOLS.update(school.TOOLS)
TOOL_NAMES = frozenset(policy.TOOLS)
log = logging.getLogger("iris.connectors.canvas")


async def run(name: str, args: dict, origin_device_id: str | None = None) -> dict:
    """Direct entry (same shape as the other connectors): errors come back as ``{"ok": False, "error": ...}``."""
    fn = tools.TOOLS.get(name)
    if fn is None:
        return {"ok": False, "error": f"unknown canvas tool {name}"}
    try:
        return await fn(args if isinstance(args, dict) else {})
    except ConnectorError as e:
        return {"ok": False, "error": e.message}


def _status() -> dict:
    try:
        client.load_credentials()
    except ConnectorError:
        return {"connected": False, "account": None, "scopes": [], "capabilities": []}
    return {"connected": True, "account": None, "scopes": [], "capabilities": ["courses"]}


class CanvasConnector(Connector):
    manifest = MANIFEST

    async def status(self) -> dict:
        return _status()

    async def disconnect(self) -> None:
        """Wipe the stored token (there is nothing to revoke from here: Canvas tokens are revoked by the owner in
        Canvas, Account > Settings > Approved Integrations). Idempotent; never raises."""
        from hub.connectors import secrets
        try:
            for k in MANIFEST.secret_keys:
                secrets.delete(MANIFEST.id, k)
        except secrets.SecretError as e:
            log.warning("canvas disconnect: could not delete the token (%s)", type(e).__name__)

    async def call(self, tool: str, args: dict, ctx: CallContext) -> dict:
        fn = tools.TOOLS.get(tool)
        if fn is None or tool in policy.SENSITIVE:
            raise ConnectorError(f"{tool} is not a canvas tool", code="not_implemented")
        if tool == "canvas_files":
            return await school.canvas_files(args if isinstance(args, dict) else {}, ctx)
        return await fn(args if isinstance(args, dict) else {})

    def loggable_args(self, tool: str, args: dict) -> dict:
        return {k: v for k, v in args.items() if k in ("scope", "days", "limit", "view", "course", "action", "file_id", "topic_id")
                and isinstance(v, (str, int)) and not isinstance(v, bool)}


class GradesConnector(Connector):
    manifest = GRADES_MANIFEST

    async def status(self) -> dict:
        from hub.connectors.registry import registry
        if "canvas" in registry.disabled_ids():    # no Canvas switch, no grades (and no credential read)
            return {"connected": False, "account": None, "scopes": [], "capabilities": []}
        st = _status()
        return {**st, "capabilities": ["grades"] if st["connected"] else []}

    async def call(self, tool: str, args: dict, ctx: CallContext) -> dict:
        if tool not in ("grades_check", "canvas_grade_whatif"):
            raise ConnectorError(f"{tool} is not a grades tool", code="not_implemented")
        return await tools.TOOLS[tool](args if isinstance(args, dict) else {})

    def loggable_args(self, tool: str, args: dict) -> dict:
        return {k: v for k, v in args.items() if k == "course" and isinstance(v, (str, int)) and not isinstance(v, bool)}


CONNECTORS = [CanvasConnector(), GradesConnector()]          # discovered by hub.connectors.registry
