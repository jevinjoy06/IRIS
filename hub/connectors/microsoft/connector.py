"""The Microsoft 365 connector: auth + Graph client + core ``Connector`` adapter.

Implements hub.connectors.base.Connector (manifest-driven; the registry owns kill switches, local-only mode,
rate limits, audit, result shaping and taint marking). ``get_connector()`` is the one process-wide instance
the tools use; tests swap it with ``set_connector()``.
"""
from __future__ import annotations

import time
from typing import Any

from hub.connectors.base import (
    CallContext, Connector, ConnectorError, ConnectStart, Event, NeedsReconnect, RateLimited, Unavailable)
from hub.connectors.microsoft import config
from hub.connectors.microsoft.auth import DeviceFlow, MicrosoftAuth, MsAuthError
from hub.connectors.microsoft.graph import GraphClient, GraphError

CONNECTOR_ID = "microsoft"
EGRESS_CLASS = "E3"          # reads are E2 (service already holds the data); writes are E3 (approved new content)
DISCLOSURE = ("Sends to: Microsoft (Graph). What: your mail, calendar, tasks and OneDrive requests, and any "
              "content you approve for sending. Never sends: IRIS memory, conversations, or other connectors' "
              "data. The model runs locally.")

CAPABILITY_FOR_SCOPE = {
    "Mail.Read": "mail_read", "Mail.ReadWrite": "mail_write", "Mail.Send": "mail_send",
    "Calendars.Read": "calendar_read", "Calendars.ReadWrite": "calendar_write", "Tasks.Read": "tasks_read",
    "Tasks.ReadWrite": "tasks", "Files.Read": "files_read", "Contacts.Read": "contacts_read", "Files.ReadWrite": "files_write",
}
PHISHING_WARNING = ("Only enter this code on microsoft.com/devicelogin that YOU opened from IRIS. Never enter it "
                    "because someone or something asked you to. IRIS will never ask you to enter a code on a link "
                    "sent by email or chat.")
ALLOWED_VERIFICATION_HOSTS = ("microsoft.com", "www.microsoft.com", "login.microsoft.com",
                              "login.microsoftonline.com", "aka.ms")
MAX_FLOW_SECONDS = 600          # shorter than Microsoft's 15 minutes: a code that lingers is a phishing window


def canonical_verification_uri(uri: str) -> str:
    """The sign-in page to show, or raise: https only and a Microsoft host (never a lookalike or a server-supplied
    arbitrary URL)."""
    from urllib.parse import urlsplit
    u = urlsplit(str(uri or ""))
    if u.scheme != "https" or (u.hostname or "").lower() not in ALLOWED_VERIFICATION_HOSTS or u.username or u.port:
        raise ConnectorError("Microsoft returned an unexpected sign-in address, so IRIS will not show it. "
                             "Nothing was connected.", code="bad_verification_uri")
    return uri
WRITE_CAPABILITIES = ("mail_write", "mail_send", "calendar_write", "tasks", "files_write")


class NotConnected(Exception):
    pass


class MissingScope(Exception):
    def __init__(self, scope: str):
        self.scope = scope
        self.capability = CAPABILITY_FOR_SCOPE.get(scope, scope)
        if scope == "Contacts.Read":
            super().__init__("Microsoft Contacts is not authorised yet. Authorise contacts: reconnect Microsoft with the "
                             "'contacts_read' capability enabled (you will be asked to approve Contacts.Read).")
            return
        super().__init__(
            f"Microsoft is connected, but without the '{scope}' permission this needs. Reconnect Microsoft with "
            f"the '{self.capability}' capability enabled (you will be asked to approve it).")


class MicrosoftConnector(Connector):
    name = "Microsoft 365"
    egress_class = EGRESS_CLASS
    disclosure = DISCLOSURE

    def __init__(self, auth: MicrosoftAuth | None = None, graph: GraphClient | None = None, *,
                 transport: Any = None, sleep: Any = None) -> None:
        from hub.connectors.microsoft.manifest import MANIFEST     # lazy: manifest imports the tools
        super().__init__(MANIFEST)
        self.auth = auth or MicrosoftAuth(transport=transport)
        kw: dict[str, Any] = {"transport": transport}
        if sleep is not None:
            kw["sleep"] = sleep
        self.graph = graph or GraphClient(self.auth, **kw)
        self.enabled = True
        self._writes: list[float] = []
        self._flow: DeviceFlow | None = None
        self._flow_state = ""           # random per attempt
        self._flow_session: str | None = None   # session that started it (attempt binding)
        self._poller: Any = None

    # ------------------------------------------------------------------ connect (core protocol)
    async def begin_connect(self, capabilities=config.DEFAULT_READ_CAPABILITIES) -> DeviceFlow:
        return await self.auth.start_device_flow(capabilities)

    async def finish_connect(self, flow: DeviceFlow, **kw: Any) -> dict:
        info = await self.auth.complete_device_flow(flow, **kw)
        await self._label_account()
        return {**info, "account": self.auth.meta().get("account", "")}

    async def _label_account(self) -> None:
        try:
            me = await self.graph.get("/me", params={"$select": "displayName,userPrincipalName,mail"}) or {}
            self.auth.set_account(str(me.get("userPrincipalName") or me.get("mail") or me.get("displayName") or ""))
        except Exception:  # noqa: BLE001 - the label is cosmetic; the connection itself succeeded
            pass

    @staticmethod
    def _caps_from(params: dict) -> tuple[str, ...]:
        caps = params.get("capabilities")
        if isinstance(caps, str):
            caps = [c for c in caps.replace(",", " ").split() if c]
        caps = list(caps) if isinstance(caps, (list, tuple)) else list(config.DEFAULT_READ_CAPABILITIES)
        if params.get("write"):
            caps += list(WRITE_CAPABILITIES)
        return tuple(dict.fromkeys(caps))

    async def connect_start(self, params: dict) -> ConnectStart:
        try:
            self._flow = await self.begin_connect(self._caps_from(params or {}))
        except MsAuthError as e:
            raise ConnectorError(e.message, code=e.kind) from None
        f = self._flow
        try:
            uri = canonical_verification_uri(f.verification_uri)
        except ConnectorError:
            self._flow = None
            raise
        f.expires_at = min(f.expires_at, time.time() + MAX_FLOW_SECONDS)
        import secrets as _secrets
        self._flow_state = _secrets.token_urlsafe(16)
        self._flow_session = str((params or {}).get("session_id") or "") or None
        return ConnectStart(flow="device", state=self._flow_state, url=uri, user_code=f.user_code,
                            message=f"Open {uri} yourself and enter {f.user_code}. {PHISHING_WARNING}",
                            expires_in=max(1, int(f.expires_at - time.time())), interval=int(f.interval))

    async def connect_finish(self, params: dict) -> dict:
        if self._flow is None:
            raise ConnectorError("start the connection first", code="no_flow")
        params = params or {}
        if params.get("state") and params["state"] != self._flow_state:
            raise ConnectorError("that sign-in belongs to a different attempt; start again", code="bad_state")
        if self._flow_session and str(params.get("session_id") or "") != self._flow_session:
            raise ConnectorError("this sign-in was started from a different session; start it again here",
                                 code="bad_session")
        try:
            done = await self.auth.poll_device_flow(self._flow)
        except MsAuthError as e:
            if e.kind in ("pending", "slow_down"):
                raise ConnectorError("waiting for you to finish signing in", code="pending") from None
            if e.kind in ("expired", "declined"):
                self._flow = None
            raise ConnectorError(e.message, code=e.kind) from None
        if done is None:
            raise ConnectorError("waiting for you to finish signing in", code="pending")
        self._flow = None
        await self._label_account()
        return await self.status()

    async def disconnect(self) -> None:
        await self.auth.disconnect()
        self._poller = None

    # ------------------------------------------------------------------ status
    def info(self) -> dict:
        """Synchronous status (state machine view) for the UI/tests."""
        s = self.auth.status()
        s.update(id=self.id, enabled=self.enabled, egress=self.egress_class, disclosure=self.disclosure,
                 capabilities=self.capabilities())
        if not self.enabled:
            s["state"] = "disabled"
        return s

    def capabilities(self) -> list[str]:
        granted = self.auth.granted_scopes()
        return [cap for scope, cap in CAPABILITY_FOR_SCOPE.items() if config.scope_satisfied(scope, granted)]

    async def status(self) -> dict:
        connected = self.auth.is_connected()
        granted = self.auth.granted_scopes() if connected else set()
        has = lambda *scopes: any(config.scope_satisfied(s, granted) for s in scopes)  # noqa: E731
        read = [n for n, s in (("mail", "Mail.Read"), ("calendar", "Calendars.Read"), ("tasks", "Tasks.Read"),
                               ("files", "Files.Read"), ("contacts", "Contacts.Read")) if has(s)]
        write = [n for n, ss in (("mail", ("Mail.ReadWrite", "Mail.Send")), ("calendar", ("Calendars.ReadWrite",)),
                                 ("tasks", ("Tasks.ReadWrite",)), ("files", ("Files.ReadWrite",)))
                 if any(config.scope_satisfied(s, granted) for s in ss)]
        meta = self.auth.meta() if connected else {}
        return {"connected": connected, "account": meta.get("account") or None, "scopes": sorted(granted),
                "capabilities": read, "write_capabilities": write, "issued_at": meta.get("issued_at"),
                "authority": meta.get("authority")}

    async def health(self) -> dict:
        s = self.auth.status()
        ok = s["state"] in ("healthy", "connecting")
        return {"ok": ok, "detail": "" if ok else (s.get("last_error") or s["state"])}

    def capability_summary(self) -> str:
        """One line for the model's capability list."""
        if not self.auth.is_connected():
            return "Microsoft 365: not connected."
        granted = self.auth.granted_scopes()
        has = lambda s: config.scope_satisfied(s, granted)  # noqa: E731
        parts = []
        if has("Mail.Read"):
            parts.append("Outlook mail (read" + (", draft/organize" if has("Mail.ReadWrite") else "")
                         + (", send with approval" if has("Mail.Send") else "") + ")")
        if has("Calendars.Read"):
            parts.append("calendar (read" + (", create/change with approval" if has("Calendars.ReadWrite") else "") + ")")
        if has("Tasks.Read"):
            parts.append("To Do tasks" + (" (read/write with approval)" if has("Tasks.ReadWrite") else " (read)"))
        if has("Files.Read"):
            parts.append("OneDrive files (read" + (", write/share with approval" if has("Files.ReadWrite") else "") + ")")
        if has("Contacts.Read"):
            parts.append("contacts (look up one person, read-only)")
        return "Microsoft 365: " + (", ".join(parts) or "connected, no capabilities granted") + \
            ". Every write or send asks the user first."

    # ------------------------------------------------------------------ guards used by tools
    def require(self, *scopes: str) -> None:
        if not self.enabled:
            raise NotConnected("Microsoft 365 is switched off in Settings.")
        if not self.auth.is_connected():
            raise NotConnected("Microsoft 365 is not connected. Connect it in Settings > Connections "
                               "(see docs/connectors/microsoft.md).")
        if self.auth.status()["state"] == "needs_reconnect":
            raise NotConnected("Microsoft needs you to sign in again. Reconnect it in Settings > Connections.")
        granted = self.auth.granted_scopes()
        for s in scopes:
            if not config.scope_satisfied(s, granted):
                raise MissingScope(s)

    MAX_WRITES_PER_HOUR = 30

    def note_write(self) -> None:
        """Blast-radius cap for approved writes (a stuck loop that keeps getting approved still stops)."""
        now = time.monotonic()
        self._writes = [t for t in self._writes if now - t < 3600]
        if len(self._writes) >= self.MAX_WRITES_PER_HOUR:
            raise NotConnected(f"Microsoft write limit reached ({self.MAX_WRITES_PER_HOUR} per hour). Try later.")
        self._writes.append(now)

    # ------------------------------------------------------------------ tools (core protocol)
    async def call(self, tool: str, args: dict, ctx: CallContext) -> Any:
        from hub.connectors.microsoft import inputs as inp
        from hub.connectors.microsoft import tools
        try:
            return await tools.execute(tool, args, self)
        except inp.InputError as e:
            return {"ok": False, "error": str(e)}              # the model's mistake, not a connector health problem
        except MissingScope as e:
            return {"ok": False, "error": str(e)}
        except NotConnected as e:
            if "sign in again" in str(e):
                raise NeedsReconnect(str(e)) from None
            raise ConnectorError(str(e), code="not_connected") from None
        except GraphError as e:
            if e.kind == "auth":
                raise NeedsReconnect(e.message) from None
            if e.kind == "rate_limited":
                raise RateLimited(e.message, retry_after=e.retry_after or 30.0) from None
            if e.kind in ("server", "network"):
                raise Unavailable(e.message) from None
            raise ConnectorError(e.message or f"Microsoft Graph error ({e.kind})", code=e.kind) from None

    async def prepare(self, tool: str, args: dict) -> None:
        """Called before the approval card is built (see hub.tools.registry): look up what ids point to."""
        from hub.connectors.microsoft import tools
        await tools.prepare_card(tool, args, self)

    def summarize(self, tool: str, args: dict) -> str:
        from hub.connectors.microsoft import policy
        return policy.summarize(tool, args)

    def preview(self, tool: str, args: dict) -> dict | None:
        """Structured verified block for the approval card: only what IRIS itself checked (action, recipients,
        attendees, audience, sanitized single-line fields), never the model-written body."""
        from hub.connectors.microsoft import policy
        text = policy.summarize(tool, args).partition(policy.UNVERIFIED_MARK)[0].rstrip()
        return {"kind": tool, "verified": True, "text": text}

    def log_summary(self, tool: str, args: dict) -> str:
        from hub.connectors.microsoft import policy
        return policy.log_summary(tool, args)

    def loggable_args(self, tool: str, args: dict) -> dict:
        from hub.connectors.microsoft import policy
        return policy.loggable_args(args)

    # ------------------------------------------------------------------ inbound
    async def poll(self) -> list[Event]:
        from hub.connectors.microsoft.poll import MicrosoftPoller
        if self._poller is None:
            self._poller = MicrosoftPoller(self)
        return [Event(kind=s["kind"], key=s["key"], title=s["title"], detail=s["detail"], severity=s["severity"],
                      data=s["data"], taint=s.get("taint", "private")) for s in await self._poller.poll()]


_CONNECTOR: MicrosoftConnector | None = None


def get_connector() -> MicrosoftConnector:
    global _CONNECTOR
    if _CONNECTOR is None:
        _CONNECTOR = MicrosoftConnector()
    return _CONNECTOR


def set_connector(c: MicrosoftConnector | None) -> None:
    global _CONNECTOR
    _CONNECTOR = c
