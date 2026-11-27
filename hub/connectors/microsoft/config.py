"""Microsoft 365 connector configuration: client id, authority, endpoints, scope model.

Public client (no secret). Everything is overridable through env so tests and the smoke
script can point at a local fake Entra/Graph server (IRIS_MS_LOGIN_BASE / IRIS_MS_GRAPH_BASE).
"""
from __future__ import annotations

import os
import re

DEFAULT_LOGIN_BASE = "https://login.microsoftonline.com"
DEFAULT_GRAPH_BASE = "https://graph.microsoft.com/v1.0"

ENV_CLIENT_ID = "IRIS_MS_CLIENT_ID"
ENV_AUTHORITY = "IRIS_MS_AUTHORITY"
ENV_LOGIN_BASE = "IRIS_MS_LOGIN_BASE"
ENV_GRAPH_BASE = "IRIS_MS_GRAPH_BASE"

NAMED_AUTHORITIES = ("common", "organizations", "consumers")
_GUID = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
_DOMAIN = re.compile(r"^(?=.{4,253}$)([A-Za-z0-9-]{1,63}\.)+[A-Za-z]{2,63}$")

# Capability -> minimum delegated scopes. Incremental consent: ask only for what is enabled.
CAPABILITY_SCOPES: dict[str, tuple[str, ...]] = {
    "mail_read": ("Mail.Read",),
    "mail_write": ("Mail.ReadWrite",),      # drafts, move, flag, mark read, delete
    "mail_send": ("Mail.Send",),
    "calendar_read": ("Calendars.Read",),
    "calendar_write": ("Calendars.ReadWrite",),
    "tasks_read": ("Tasks.Read",),
    "tasks": ("Tasks.ReadWrite",),
    "contacts_read": ("Contacts.Read",),    # lookup only, never Contacts.ReadWrite
    "files_read": ("Files.Read",),
    "files_write": ("Files.ReadWrite",),
}
BASE_SCOPES = ("User.Read", "offline_access")
# A granted scope that also satisfies the weaker one.
IMPLIES: dict[str, tuple[str, ...]] = {
    "Mail.Read": ("Mail.ReadWrite",),
    "Calendars.Read": ("Calendars.ReadWrite",),
    "Contacts.Read": ("Contacts.ReadWrite",),
    "Files.Read": ("Files.ReadWrite", "Files.Read.All", "Files.ReadWrite.All"),
    "Tasks.Read": ("Tasks.ReadWrite", "Tasks.Read.All", "Tasks.ReadWrite.All"),
    "Tasks.ReadWrite": ("Tasks.ReadWrite.All",),
}
DEFAULT_READ_CAPABILITIES = ("mail_read", "calendar_read", "tasks_read", "files_read")


class ConfigError(Exception):
    """Misconfiguration with a message that tells the user what to do."""


def client_id() -> str:
    cid = (os.environ.get(ENV_CLIENT_ID) or "").strip()
    if not cid:
        raise ConfigError(
            f"Microsoft is not set up: no {ENV_CLIENT_ID}. Register an Entra app and run "
            f"`python scripts/set_env.py {ENV_CLIENT_ID}` (see docs/connectors/microsoft.md).")
    if not _GUID.match(cid):
        raise ConfigError(f"{ENV_CLIENT_ID} should be the Application (client) ID, a GUID like "
                          "00000000-0000-0000-0000-000000000000.")
    return cid


def authority() -> str:
    """common | organizations | consumers | a tenant GUID | a tenant domain (e.g. uni.edu)."""
    a = (os.environ.get(ENV_AUTHORITY) or "common").strip().strip("/")
    if a.lower() in NAMED_AUTHORITIES:
        return a.lower()
    if _GUID.match(a) or _DOMAIN.match(a):
        return a
    raise ConfigError(f"{ENV_AUTHORITY} must be common, organizations, consumers, a tenant ID (GUID) "
                      f"or a tenant domain; got {a[:40]!r}.")


def login_base() -> str:
    return (os.environ.get(ENV_LOGIN_BASE) or DEFAULT_LOGIN_BASE).rstrip("/")


def graph_base() -> str:
    return (os.environ.get(ENV_GRAPH_BASE) or DEFAULT_GRAPH_BASE).rstrip("/")


def token_url(auth: str | None = None) -> str:
    return f"{login_base()}/{auth or authority()}/oauth2/v2.0/token"


def devicecode_url(auth: str | None = None) -> str:
    return f"{login_base()}/{auth or authority()}/oauth2/v2.0/devicecode"


def scopes_for(capabilities) -> list[str]:
    """Delegated scopes (with User.Read + offline_access) for a set of capability names."""
    out: list[str] = list(BASE_SCOPES)
    for cap in capabilities:
        if cap not in CAPABILITY_SCOPES:
            raise ConfigError(f"unknown capability {cap!r}; choose from {', '.join(CAPABILITY_SCOPES)}")
        for s in CAPABILITY_SCOPES[cap]:
            if s not in out:
                out.append(s)
    return out


def scope_satisfied(needed: str, granted: set[str]) -> bool:
    low = {g.lower() for g in granted}
    return needed.lower() in low or any(i.lower() in low for i in IMPLIES.get(needed, ()))
