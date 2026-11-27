"""CONNECTOR-CORE manifests for the Google tools (one per product, shared account), generated from the
single tool table so scopes and risk can never drift from what the code does.

Risk is fail-closed: ``auto`` only for tools explicitly in ``policy.READ_ONLY``; everything else is ``ask``
with the policy's ``assess`` hook.
"""
from __future__ import annotations

from hub.connectors.google import config as cfg
from hub.connectors.google import policy, tools
from hub.connectors.manifest import Capability, Egress, Limits, Manifest, ToolSpec

_DISCLOSURE = ("Sends to Google LLC (googleapis.com): ids, search queries and time ranges; on a write, only the "
               "fields you approved. Never sends: memory, conversations, other connectors' data. The model runs locally.")
# product prefix -> (manifest id, name, (capability, internal capability ids that belong to it))
_PRODUCTS = {
    "gcal": ("gcal", "Google Calendar", "calendar", ("calendar_read", "calendar_write")),
    "gtasks": ("gtasks", "Google Tasks", "tasks", ("tasks_read", "tasks_write")),
    "gmail": ("gmail", "Gmail", "mail", ("gmail_read", "gmail_draft", "gmail_send", "gmail_modify")),
    "gcontacts": ("gcontacts", "Google Contacts", "contacts", ("contacts_read",)),
    "gdrive": ("gdrive", "Google Drive and Docs", "drive", ("drive_read", "drive_write", "docs_write")),
}


def _scopes(ids, write: bool) -> tuple[str, ...]:
    out: list[str] = []
    for i in ids:
        if cfg.CAPABILITIES[i].write == write:
            out += [s for s in cfg.CAPABILITIES[i].scopes if s not in out]
    return tuple(out)


def build() -> dict[str, Manifest]:
    manifests: dict[str, Manifest] = {}
    defs = {d["function"]["name"]: d["function"] for d in tools.TOOL_DEFINITIONS}
    for prefix, (mid, name, capname, ids) in _PRODUCTS.items():
        specs = []
        for tname, fn in defs.items():
            if not tname.startswith(prefix + "_"):
                continue
            is_read = policy.risk_for(tname) == "auto"
            assess = policy.STATIC_ASSESS.get(tname)
            specs.append(ToolSpec(name=tname, description=fn["description"], parameters=fn["parameters"],
                                  cap="read" if is_read else "write", capability=capname,
                                  risk=policy.risk_for(tname), assess=assess))
        manifests[mid] = Manifest(
            id=mid, name=name, provider=prefix, auth="oauth_loopback",
            capabilities=(Capability(capname, name, _scopes(ids, False), _scopes(ids, True)),),
            tools=tuple(specs), egress=Egress("cloud", _DISCLOSURE), taint="private",
            limits=Limits(calls_per_minute=300, burst=10, daily_writes=100), poll_interval_s=180,
            secret_keys=("token",))
    return manifests


MANIFESTS = build()
