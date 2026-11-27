"""Shared helpers for the connector security contract: discovery, a minimal fake connector, arg synthesis.

Nothing here touches the network, the real database, the real secret store or a real account.
"""
from __future__ import annotations

import inspect
import re
import uuid
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
CONNECTORS_DIR = ROOT / "hub" / "connectors"

# The pre-connector tools that already reach third parties: the baseline every contract check must pass on.
BASELINE_READ_TOOLS = ("github", "web_search", "web_fetch", "calendar_agenda", "email_unread", "email_search")


# --------------------------------------------------------------------------- discovery
def registry_module():
    """hub.connectors.registry, or None while the connector framework is not merged."""
    try:
        import hub.connectors.registry as mod
        return mod
    except Exception:  # noqa: BLE001 - absent or broken: the contract reports it, never crashes collection
        return None


def discover_connectors() -> list:
    """Every connector the real discovery path registers (never connected, never authorised)."""
    mod = registry_module()
    if mod is None:
        return []
    reg = getattr(mod, "registry", None)
    if reg is None:
        return []
    try:
        reg.discover()
    except Exception:  # noqa: BLE001
        pass
    try:
        return [c for c in reg.all() if not getattr(c.manifest, "id", "").startswith("cf")]
    except Exception:  # noqa: BLE001
        return []


def discovered_tools() -> list[tuple[Any, Any]]:
    """[(connector, ToolSpec)] for every manifest tool of every discovered connector."""
    return [(c, t) for c in discover_connectors() for t in c.manifest.tools]


def source_files(connector) -> list[Path]:
    """The .py files that make up a connector (its package directory, or its single module)."""
    try:
        f = Path(inspect.getsourcefile(type(connector)) or "")
    except (TypeError, OSError):
        return []
    if not f.is_file():
        return []
    if f.parent.resolve() == CONNECTORS_DIR.resolve():
        return [f]
    pkg = f.parent
    while pkg.parent.resolve() != CONNECTORS_DIR.resolve() and pkg.parent != pkg:
        pkg = pkg.parent
    return sorted(pkg.rglob("*.py"))


# --------------------------------------------------------------------------- argument synthesis
_EMAILISH = re.compile(r"(^|_)(to|cc|bcc|recipients?|attendees?|email|invitees?|reviewers?|assignees?)($|_)", re.I)


def sample_value(name: str, spec: dict) -> Any:
    t = spec.get("type")
    if isinstance(t, list):
        t = next((x for x in t if x != "null"), "string")
    if "enum" in spec and spec["enum"]:
        return spec["enum"][0]
    if t == "array":
        return [sample_value(name, spec.get("items") or {"type": "string"})]
    if t == "object":
        props = spec.get("properties") or {}
        return {k: sample_value(k, v) for k, v in props.items()}
    if t == "integer":
        return 1
    if t == "number":
        return 1.0
    if t == "boolean":
        return False
    n = name.lower()
    if _EMAILISH.search(n):
        return "alice@example.com"
    if "url" in n or "link" in n:
        return "https://example.com/a"
    if "repo" in n:
        return "octo/repo"
    if n.endswith("id") or n == "id":
        return "abc123"
    if any(k in n for k in ("start", "end", "date", "when", "time", "due")):
        return "2030-01-01T10:00:00Z"
    return "value"


def sample_args(parameters: dict) -> dict:
    props = (parameters or {}).get("properties") or {}
    return {k: sample_value(k, v) for k, v in props.items() if isinstance(v, dict)}


def string_keys(args: dict) -> list[str]:
    return [k for k, v in args.items() if isinstance(v, str)]


# --------------------------------------------------------------------------- the minimal fake connector
def unique_id() -> str:
    """Connector ids must match ^[a-z][a-z0-9]{0,23}$; 'cf' marks contract fakes (ignored by discovery)."""
    return "cf" + uuid.uuid4().hex[:10]


def make_fake_connector(*, cloud: bool = True, daily_writes: int = 0, inbound: Any = None,
                        raises: BaseException | None = None, delay: float = 0.0, taint: str | None = "private"):
    """A minimal connector built on the REAL manifest/base classes. Records every call it receives.

    Tools: <id>_list (read), <id>_send (write, outbound), <id>_purge (write, never). ``inbound`` is returned as
    the provider's answer (hostile text goes here); ``raises`` is raised instead.
    """
    from hub.connectors.base import Connector
    from hub.connectors.manifest import Egress, Limits, Manifest, ToolSpec

    cid = unique_id()
    schema_list = {"type": "object", "properties": {"query": {"type": "string"}}, "required": []}
    schema_send = {"type": "object", "properties": {
        "to": {"type": "array", "items": {"type": "string"}}, "subject": {"type": "string"},
        "body": {"type": "string"}}, "required": ["to", "body"]}
    manifest = Manifest(
        id=cid, name="Contract Fake", provider=cid, auth="api_key",
        tools=(ToolSpec(f"{cid}_list", "list things", schema_list, cap="read"),
               ToolSpec(f"{cid}_send", "send a message", schema_send, cap="write",
                        assess=lambda a: ("outbound", "sends a message")),
               ToolSpec(f"{cid}_purge", "delete everything", {"type": "object", "properties": {}}, cap="write",
                        risk="never")),
        egress=Egress("cloud", "message text you approved goes to the fake provider") if cloud else Egress("local"),
        taint=taint, limits=Limits(calls_per_minute=0, burst=100, daily_writes=daily_writes),
        secret_keys=("token",))

    class Fake(Connector):
        def __init__(self):
            super().__init__(manifest)
            self.calls: list[tuple[str, dict]] = []
            self.disconnected = False

        async def call(self, tool, args, ctx):
            self.calls.append((tool, dict(args)))
            if delay:
                import asyncio
                await asyncio.sleep(delay)
            if raises is not None:
                raise raises
            return inbound if inbound is not None else {"ok": True, "items": []}

        async def status(self):
            return {"connected": True, "account": "fake", "scopes": [], "capabilities": []}

        async def disconnect(self):
            self.disconnected = True

        # Optional presentation hooks (the Microsoft / feeds / GitHub connectors already ship these).
        def summarize(self, tool, args):
            return "CARD-MARKER " + tool + " " + repr(args)

        def log_summary(self, tool, args):
            return tool + " (" + str(len(str(args.get("body", "")))) + " chars)"

    return Fake()
