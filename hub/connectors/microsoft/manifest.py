"""Manifest for the Microsoft 365 connector (hub.connectors.manifest). Built from the tool schemas so the
two cannot drift: reads are ``auto`` (results still taint the session), every write is ``ask`` and its
``assess`` returns outbound/destructive per call (see policy.assess)."""
from __future__ import annotations

from hub.connectors.manifest import Capability, Egress, Limits, Manifest, ToolSpec
from hub.connectors.microsoft import policy, tools
from hub.connectors.microsoft.connector import DISCLOSURE

_AREA = {"ms_mail": "mail", "ms_cal": "calendar", "ms_todo": "tasks", "ms_drive": "files", "ms_contacts": "contacts"}


def _capability_of(tool: str) -> str:
    return next(v for k, v in _AREA.items() if tool.startswith(k + "_"))


def _check_partition() -> None:
    """Every tool must be in exactly one of READ_TOOLS / WRITE_TOOLS, or the module refuses to import."""
    names = [d["function"]["name"] for d in tools.TOOL_DEFINITIONS]
    both = policy.READ_TOOLS & policy.WRITE_TOOLS
    stray = [n for n in names if n not in policy.READ_TOOLS and n not in policy.WRITE_TOOLS]
    ghost = (policy.READ_TOOLS | policy.WRITE_TOOLS) - set(names)
    if both or stray or ghost:
        raise RuntimeError(f"Microsoft tool classification out of sync: both={sorted(both)} "
                           f"unclassified={stray} unknown={sorted(ghost)}")


_check_partition()


def _spec(defn: dict) -> ToolSpec:
    """Fail closed: ONLY a tool listed in READ_TOOLS is auto; everything else asks and is assessed per call."""
    f = defn["function"]
    name = f["name"]
    if name in policy.READ_TOOLS:
        return ToolSpec(name=name, description=f["description"], parameters=f["parameters"], cap="read",
                        capability=_capability_of(name), risk="auto")
    return ToolSpec(name=name, description=f["description"], parameters=f["parameters"], cap="write",
                    capability=_capability_of(name), risk="ask", assess=lambda a, n=name: policy.assess(n, a))


MANIFEST = Manifest(
    id="microsoft", name="Microsoft 365", provider="ms", auth="oauth_device",
    capabilities=(
        Capability("mail", "Outlook mail", ("Mail.Read",), ("Mail.ReadWrite", "Mail.Send")),
        Capability("calendar", "Calendar", ("Calendars.Read",), ("Calendars.ReadWrite",)),
        Capability("tasks", "To Do", ("Tasks.Read",), ("Tasks.ReadWrite",)),
        Capability("files", "OneDrive", ("Files.Read",), ("Files.ReadWrite",)),
        Capability("contacts", "Contacts lookup", ("Contacts.Read",), ()),
    ),
    tools=tuple(_spec(d) for d in tools.TOOL_DEFINITIONS),
    egress=Egress("cloud", DISCLOSURE),
    taint="private",
    limits=Limits(calls_per_minute=60, burst=10, daily_calls=0, daily_writes=100),
    poll_interval_s=180,
    secret_keys=("refresh", "meta"),
)
