"""The Connector contract every provider implements.

A connector owns its own network code. The hub owns everything around it: secrets (SecretStore), enable /
kill-switch / local-only checks, risk policy, rate limits, audit and redaction (hub.connectors.registry).
Connectors never log or return secrets; failures are raised as the typed errors below.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from hub.connectors.manifest import Manifest

# Connection states (health.py owns the transitions).
DISCONNECTED = "disconnected"
CONNECTING = "connecting"
HEALTHY = "healthy"
DEGRADED = "degraded"
NEEDS_RECONNECT = "needs_reconnect"
DISABLED = "disabled"
BLOCKED = "blocked"          # local-only mode or global kill switch


class ConnectorError(Exception):
    """A connector call failed. ``message`` is user-safe (no secrets, no raw upstream bodies)."""
    def __init__(self, message: str, *, code: str = "error"):
        super().__init__(message)
        self.message = message
        self.code = code


class NeedsReconnect(ConnectorError):
    """Token revoked/expired (invalid_grant, 401): the user must sign in again."""
    def __init__(self, message: str = "needs to be reconnected"):
        super().__init__(message, code="needs_reconnect")


class RateLimited(ConnectorError):
    def __init__(self, message: str = "rate limited", retry_after: float = 30.0):
        super().__init__(message, code="rate_limited")
        self.retry_after = retry_after


class Unavailable(ConnectorError):
    """Upstream 5xx / network problem; retry later."""
    def __init__(self, message: str = "service unavailable"):
        super().__init__(message, code="unavailable")


@dataclass
class CallContext:
    """Who is calling. ``actor`` is e.g. 'agent', 'user', 'proactive'; ``session_id`` may be None."""
    actor: str = "agent"
    session_id: str | None = None
    user_id: str = "owner"
    tainted: bool = False
    task_id: str | None = None     # the agent task this call belongs to (per-task write cap)


@dataclass
class Event:
    """One inbound signal for the proactive engine. ``taint`` follows the manifest's source."""
    kind: str
    key: str
    title: str
    detail: str = ""
    severity: str = "info"
    data: dict = field(default_factory=dict)
    taint: str | None = "private"


@dataclass
class ConnectStart:
    """What the UI must show to begin a connection (device code, consent URL, or a paste-back prompt)."""
    flow: str                      # 'device' | 'loopback' | 'paste_url' | 'api_key' | 'none'
    state: str = ""
    url: str = ""
    user_code: str = ""
    message: str = ""
    expires_in: int = 0
    interval: int = 5

    def to_public(self) -> dict[str, Any]:
        return {k: v for k, v in self.__dict__.items() if v not in ("", 0)}


class Connector:
    """Subclass and set ``manifest``. All methods have safe defaults so a stub connector is valid."""

    manifest: Manifest

    def __init__(self, manifest: Manifest | None = None):
        if manifest is not None:
            self.manifest = manifest

    @property
    def id(self) -> str:
        return self.manifest.id

    # -- lifecycle ----------------------------------------------------------------
    async def connect_start(self, params: dict) -> ConnectStart:
        """Begin connecting. Must not store anything yet."""
        return ConnectStart(flow="none")

    async def connect_finish(self, params: dict) -> dict:
        """Complete connecting (device poll, pasted redirect URL, or api key). Return a status dict.
        Secrets go to hub.connectors.secrets, never into the return value."""
        return await self.status()

    async def connect(self, params: dict | None = None) -> dict:      # convenience for no-flow connectors
        await self.connect_start(params or {})
        return await self.connect_finish(params or {})

    async def disconnect(self) -> None:
        """Revoke at the provider if possible and delete local state. Idempotent."""

    async def status(self) -> dict:
        """{'connected': bool, 'account': str|None, 'scopes': [...], 'capabilities': [names granted]}."""
        return {"connected": False, "account": None, "scopes": [], "capabilities": []}

    async def health(self) -> dict:
        """Cheap probe: {'ok': bool, 'detail': str}. Must not raise."""
        st = await self.status()
        return {"ok": bool(st.get("connected")), "detail": "" if st.get("connected") else "not connected"}

    # -- tools --------------------------------------------------------------------
    def tools(self) -> list[dict]:
        """Registry tool defs (OpenAI format) for the manifest's tools. Normally derived; rarely overridden."""
        return [{"type": "function", "function": {"name": t.name, "description": t.description,
                                                  "parameters": t.parameters}}
                for t in self.manifest.tools if t.risk != "never"]

    async def call(self, tool: str, args: dict, ctx: CallContext) -> Any:
        raise ConnectorError(f"{tool} is not implemented", code="not_implemented")

    # -- presentation (override per connector; the defaults are safe) ----------------------
    def summarize(self, tool: str, args: dict) -> str:
        """Text for the LIVE confirmation card: what exactly will happen. Show the whole payload a person must
        review (recipient, title, body preview); never truncate silently. Default: tool + full JSON args."""
        import json
        return f"{tool} {json.dumps(args, default=str, ensure_ascii=True)}"

    def preview(self, tool: str, args: dict) -> dict | None:
        """Structured verified block for the approval card, built from the validated args only:
        ``{"kind": "email"|"event"|..., "recipients": [...], "attendees": [...], "subject"/"title": str,
        "body": str, "start"/"end"/"when": str, "fields": {...}}``. Default: kind + every arg as a field."""
        return {"kind": tool, "fields": {k: v for k, v in (args or {}).items()}}

    def log_summary(self, tool: str, args: dict) -> str:
        """Text for EVERY persisted/logged sink (activity log, confirmation log). No bodies, no PII: default is
        the tool name and the argument NAMES with value sizes."""
        sizes = ", ".join(f"{k}={len(str(v))}ch" for k, v in sorted((args or {}).items()))
        return f"{tool}({sizes})"

    def loggable_args(self, tool: str, args: dict) -> dict:
        """Arguments safe to persist in activity/audit records. Default: keys with sizes, no values."""
        return {k: f"<{len(str(v))} chars>" for k, v in (args or {}).items()}

    # -- configuration (manifest.config_schema) -------------------------------------
    async def on_config_changed(self) -> None:
        """Called after the user saved settings; re-read whatever you cache."""

    # -- inbound ------------------------------------------------------------------
    async def poll(self) -> list[Event]:
        return []
