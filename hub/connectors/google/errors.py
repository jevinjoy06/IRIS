"""Typed errors. Every message is user-presentable (no tokens, no raw response bodies)."""
from __future__ import annotations


class GoogleConnectorError(Exception):
    """Base class. ``str(e)`` is always a clear, non-empty, secret-free message."""

    def __init__(self, message: str = ""):
        super().__init__(message or self.__class__.__name__)


class NotConnected(GoogleConnectorError):
    """No client_secret.json or no stored token."""


class NeedsReconnect(GoogleConnectorError):
    """Refresh token rejected (invalid_grant: expired testing-mode token, revoked, password reset)."""


class ScopeMissing(GoogleConnectorError):
    """The connected account has not granted the scope this tool needs."""

    HINTS = {"contacts_read": "Google Contacts is not authorised yet. Authorise contacts: turn on 'contacts_read' "
                              "under Connections, then Google."}

    def __init__(self, capability: str, message: str = ""):
        self.capability = capability
        super().__init__(message or self.HINTS.get(capability) or f"Google capability '{capability}' is not enabled. "
                                    "Turn it on under Connections, then Google.")


class OAuthError(GoogleConnectorError):
    """The consent flow failed (denied, bad state, bad code)."""


class ApiFailure(GoogleConnectorError):
    """Google answered with an error or could not be reached."""

    def __init__(self, message: str, status: int | None = None, retriable: bool = False):
        self.status = status
        self.retriable = retriable
        super().__init__(message)


class ToolInputError(GoogleConnectorError):
    """The model/user supplied bad arguments."""
