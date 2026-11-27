"""Capabilities, scopes and endpoints. One table drives consent, tool availability and docs.

Scopes are requested per capability (incremental consent): a user who only wants calendar
reading is never asked for mail. Tools declare the capability they need; a tool is offered
to the model only when the stored grant covers it.
"""
from __future__ import annotations

import os
from dataclasses import dataclass

_A = "https://www.googleapis.com/auth/"


@dataclass(frozen=True)
class Capability:
    id: str
    scopes: tuple[str, ...]
    label: str          # plain words for the consent screen / Settings
    write: bool = False
    note: str = ""      # honest caveat shown next to the toggle


CAPABILITIES: dict[str, Capability] = {c.id: c for c in (
    Capability("calendar_read", (_A + "calendar.readonly",), "Read your calendar"),
    Capability("calendar_write", (_A + "calendar.events",), "Create, change and delete calendar events", True,
               "Events with guests send invitations, so those always ask first."),
    Capability("tasks_read", (_A + "tasks.readonly",), "Read your Google Tasks"),
    Capability("tasks_write", (_A + "tasks",), "Add, change, complete and delete tasks", True),
    Capability("gmail_read", (_A + "gmail.readonly",), "Read your mail"),
    Capability("gmail_draft", (_A + "gmail.compose",), "Create email drafts", True,
               "Google has no draft-only scope: gmail.compose can also send. IRIS has no send code "
               "behind this capability, but the token itself could."),
    Capability("gmail_send", (_A + "gmail.send",), "Send email (every send asks first)", True,
               "gmail.send can only send. It cannot read or change mail."),
    Capability("gmail_modify", (_A + "gmail.modify",), "Label, archive, mark read and trash mail", True,
               "Broad scope: Google also lets it compose and send. IRIS only uses it to label/archive/trash."),
    Capability("contacts_read", (_A + "contacts.readonly",), "Search your Google Contacts (name, email, phone, organization)", False,
               "Read-only; search only, never a full export. Needs the People API enabled in your Google project."),
    Capability("drive_read", (_A + "drive.readonly",), "Search and read your Drive files"),
    Capability("drive_write", (_A + "drive.file",), "Create files IRIS makes in Drive, and share them", True,
               "drive.file only reaches files IRIS created or you opened with it."),
    Capability("docs_write", (_A + "documents", _A + "drive.file"), "Create Google Docs and append to them", True,
               "The documents scope reaches every Doc in your account."),
)}

# scope -> scopes it also covers (so one grant can satisfy a narrower need)
IMPLIES: dict[str, frozenset[str]] = {
    _A + "calendar.events": frozenset({_A + "calendar.readonly"}),
    _A + "tasks": frozenset({_A + "tasks.readonly"}),
    _A + "gmail.modify": frozenset({_A + "gmail.readonly"}),
    _A + "drive": frozenset({_A + "drive.readonly", _A + "drive.file"}),
    _A + "contacts": frozenset({_A + "contacts.readonly"}),
    _A + "documents": frozenset({_A + "documents.readonly"}),
}
OPENID_SCOPES = ("openid", "email")   # lets us show which account is connected; no data scope


def scopes_for(capabilities: list[str] | tuple[str, ...]) -> list[str]:
    out: list[str] = []
    for cid in capabilities:
        cap = CAPABILITIES.get(cid)
        if cap is None:
            raise KeyError(f"unknown Google capability '{cid}' (known: {', '.join(sorted(CAPABILITIES))})")
        for s in cap.scopes:
            if s not in out:
                out.append(s)
    return out


def covered(granted: set[str] | frozenset[str], needed: str) -> bool:
    if needed in granted:
        return True
    return any(needed in IMPLIES.get(g, ()) for g in granted)


def capability_granted(granted: set[str] | frozenset[str], capability: str) -> bool:
    cap = CAPABILITIES[capability]
    return all(covered(granted, s) for s in cap.scopes)


def granted_capabilities(granted: set[str] | frozenset[str]) -> list[str]:
    return [cid for cid in CAPABILITIES if capability_granted(granted, cid)]


@dataclass(frozen=True)
class Endpoints:
    auth: str = "https://accounts.google.com/o/oauth2/v2/auth"
    token: str = "https://oauth2.googleapis.com/token"
    revoke: str = "https://oauth2.googleapis.com/revoke"
    calendar: str = "https://www.googleapis.com/calendar/v3"
    tasks: str = "https://tasks.googleapis.com/tasks/v1"
    gmail: str = "https://gmail.googleapis.com/gmail/v1"
    drive: str = "https://www.googleapis.com/drive/v3"
    drive_upload: str = "https://www.googleapis.com/upload/drive/v3"
    docs: str = "https://docs.googleapis.com/v1"
    people: str = "https://people.googleapis.com/v1"

    @classmethod
    def for_base(cls, base: str) -> "Endpoints":
        """Everything under one host (a local fake server)."""
        b = base.rstrip("/")
        return cls(auth=f"{b}/o/oauth2/v2/auth", token=f"{b}/token", revoke=f"{b}/revoke",
                   calendar=f"{b}/calendar/v3", tasks=f"{b}/tasks/v1", gmail=f"{b}/gmail/v1",
                   drive=f"{b}/drive/v3", drive_upload=f"{b}/upload/drive/v3", docs=f"{b}/docs/v1", people=f"{b}/people/v1")

    @classmethod
    def from_env(cls) -> "Endpoints":
        base = os.environ.get("IRIS_GOOGLE_API_BASE", "").strip()
        return cls.for_base(base) if base else cls()


# Testing-mode refresh tokens die after 7 days; warn from day 6.
TESTING_TOKEN_DAYS = 7
EXPIRING_SOON_DAYS = 6

MAX_RESPONSE_BYTES = 5 * 1024 * 1024
MAX_BODY_BYTES = 64 * 1024          # outbound mail body
MAX_UPLOAD_BYTES = 256 * 1024       # drive_upload
MAX_PAGES = 5                       # pagination cap
MAX_TEXT_CHARS = 20_000             # text returned to the model from one read
MAX_SEND_RECIPIENTS = 3
MAX_SENDS_PER_DAY = 5
