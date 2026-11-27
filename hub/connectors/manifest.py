"""Connector manifest: the declarative description of one connector.

A manifest is plain data, validated when built. It says who the connector talks to (provider, egress), how it
authenticates, which capabilities and scopes it needs (read/write split), and, per tool, the risk class the
hub enforces: ``auto`` (runs freely), ``ask`` (needs the user's approval, the default for anything that
writes or that nobody classified) or ``never`` (blocked, never offered or run).
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Callable

AUTH_KINDS = ("oauth_device", "oauth_loopback", "api_key", "none")
RISKS = ("auto", "ask", "never")
CAPS = ("read", "write")
EGRESS_CLASSES = ("local", "cloud")
TAINT_SOURCES = (None, "private", "web", "file")   # None = results are not third-party text

_ID = re.compile(r"^[a-z][a-z0-9]{0,23}$")
# provider prefixes of the shipped connectors: another connector's tool names must not be minted through ``extra_prefixes``
# (``canvas`` is allowed only on the grades manifest, which is the documented exception).
_KNOWN_PROVIDERS = frozenset({"gmail", "gcal", "google", "microsoft", "github", "weather", "city", "notes", "feed", "feeds", "ms", "grades"})
_TOOL = re.compile(r"^[a-z][a-z0-9]{0,23}_[a-z][a-z0-9_]{0,38}$")


class ManifestError(ValueError):
    """The manifest is malformed (raised at construction so a bad connector never loads)."""


@dataclass(frozen=True)
class Capability:
    """One user-facing ability ("calendar", "mail"): the minimum scopes for its read and write halves."""
    name: str
    label: str = ""
    scopes_read: tuple[str, ...] = ()
    scopes_write: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not _ID.match(self.name):
            raise ManifestError(f"bad capability name {self.name!r}")
        object.__setattr__(self, "scopes_read", tuple(self.scopes_read))
        object.__setattr__(self, "scopes_write", tuple(self.scopes_write))


@dataclass(frozen=True)
class ToolSpec:
    """One model-visible tool. ``name`` must be ``<provider>_<verb>`` (e.g. gcal_create_event).

    ``cap`` is read or write; ``risk`` defaults to ``auto`` for reads and ``ask`` for writes. Writes may never
    be ``auto`` (loosening happens only through autonomy grants, not manifests). ``assess`` optionally derives
    a higher risk from the arguments: ``(args) -> (risk, reason) | None`` with risk in outbound/destructive/spend.
    """
    name: str
    description: str
    parameters: dict = field(default_factory=lambda: {"type": "object", "properties": {}, "required": []})
    cap: str = "read"
    capability: str = ""
    risk: str | None = None
    assess: Callable[[dict], tuple[str, str] | None] | None = None

    def __post_init__(self) -> None:
        if not _TOOL.match(self.name):
            raise ManifestError(f"bad tool name {self.name!r}: use <provider>_<verb>, lowercase")
        if self.cap not in CAPS:
            raise ManifestError(f"tool {self.name}: cap must be read or write")
        risk = self.risk or ("auto" if self.cap == "read" else "ask")
        if risk not in RISKS:
            raise ManifestError(f"tool {self.name}: risk must be one of {RISKS}")
        if self.cap == "write" and risk == "auto":
            raise ManifestError(f"tool {self.name}: a write tool cannot be auto (writes ask or are never)")
        object.__setattr__(self, "risk", risk)


CONFIG_TYPES = ("string", "bool", "int", "path", "list", "secret", "json")


@dataclass(frozen=True)
class ConfigField:
    """One user-editable setting of a connector (rendered as a form by the Connections UI).

    ``secret`` fields (type ``secret``) go to the SecretStore and are NEVER returned by the API (only
    ``configured: true|false``). ``list`` is a list of strings; ``json`` an object/list (e.g. a list of accounts
    whose secret parts are separate ``secret`` fields)."""
    name: str
    label: str = ""
    type: str = "string"
    required: bool = False
    help: str = ""
    default: object = None
    max_len: int = 2000

    def __post_init__(self) -> None:
        if not self.name[:1].isalpha() or not _ID.match(self.name.replace("_", "a")):
            raise ManifestError(f"bad config field name {self.name!r}")
        if self.type not in CONFIG_TYPES:
            raise ManifestError(f"config field {self.name}: type must be one of {CONFIG_TYPES}")

    def to_public(self) -> dict:
        return {"name": self.name, "label": self.label or self.name, "type": self.type, "required": self.required,
                "help": self.help, "default": None if self.type == "secret" else self.default}


@dataclass(frozen=True)
class Egress:
    """Where the data goes. ``cloud`` connectors are disabled by local-only mode."""
    cls: str = "cloud"
    disclosure: str = ""   # human-readable: who receives what

    def __post_init__(self) -> None:
        if self.cls not in EGRESS_CLASSES:
            raise ManifestError(f"egress class must be one of {EGRESS_CLASSES}")
        if self.cls == "cloud" and not self.disclosure.strip():
            raise ManifestError("a cloud connector must carry a human-readable data-egress disclosure")


@dataclass(frozen=True)
class Limits:
    """Client-side limits. 0 = unlimited."""
    calls_per_minute: int = 60
    burst: int = 10
    daily_calls: int = 0
    daily_writes: int = 0
    task_writes: int = 10          # writes one task/session may perform (blast radius); 0 = unlimited


@dataclass(frozen=True)
class Manifest:
    id: str
    name: str
    provider: str
    auth: str = "none"
    capabilities: tuple[Capability, ...] = ()
    tools: tuple[ToolSpec, ...] = ()
    egress: Egress = field(default_factory=lambda: Egress("local"))
    taint: str | None = "private"          # taint source of inbound text (None = not third-party text)
    limits: Limits = field(default_factory=Limits)
    poll_interval_s: int = 0               # 0 = no polling
    secret_keys: tuple[str, ...] = ()      # names the connector stores in the SecretStore
    config_schema: tuple[ConfigField, ...] = ()   # user-editable settings (GET/PUT /api/connectors/{id}/config)
    extra_prefixes: tuple[str, ...] = ()   # additional tool-name prefixes (W6-15: canvas_grade_whatif lives on `grades`)

    def __post_init__(self) -> None:
        if not _ID.match(self.id):
            raise ManifestError(f"bad connector id {self.id!r}")
        if not _ID.match(self.provider):
            raise ManifestError(f"bad provider {self.provider!r}")
        if not self.name.strip():
            raise ManifestError("connector needs a name")
        if self.auth not in AUTH_KINDS:
            raise ManifestError(f"auth must be one of {AUTH_KINDS}")
        if self.taint not in TAINT_SOURCES:
            raise ManifestError(f"taint must be one of {TAINT_SOURCES}")
        object.__setattr__(self, "extra_prefixes", tuple(self.extra_prefixes))
        for pre in self.extra_prefixes:           # SA-W6-D L5: same grammar as a provider id, and never another provider's name
            if not isinstance(pre, str) or not _ID.match(pre):
                raise ManifestError(f"bad extra prefix {pre!r}")
            if pre == self.provider or pre in _KNOWN_PROVIDERS:
                raise ManifestError(f"extra prefix {pre!r} belongs to a connector provider and cannot be claimed")
        object.__setattr__(self, "capabilities", tuple(self.capabilities))
        object.__setattr__(self, "tools", tuple(self.tools))
        object.__setattr__(self, "secret_keys", tuple(self.secret_keys))
        object.__setattr__(self, "config_schema", tuple(self.config_schema))
        fnames = [f.name for f in self.config_schema]
        if len(set(fnames)) != len(fnames):
            raise ManifestError("duplicate config field names")
        names = [t.name for t in self.tools]
        if len(set(names)) != len(names):
            raise ManifestError("duplicate tool names")
        caps = {c.name for c in self.capabilities}
        for t in self.tools:
            if not t.name.startswith(tuple(p + "_" for p in (self.provider, *self.extra_prefixes))):
                raise ManifestError(f"tool {t.name} must start with provider prefix {self.provider}_")
            if t.capability and t.capability not in caps:
                raise ManifestError(f"tool {t.name}: unknown capability {t.capability!r}")

    # -- derived ---------------------------------------------------------------
    def scopes(self, *, write: bool = False) -> list[str]:
        """The exact scopes to request: read scopes always, write scopes only when ``write``."""
        out: list[str] = []
        for c in self.capabilities:
            for s in c.scopes_read + (c.scopes_write if write else ()):
                if s not in out:
                    out.append(s)
        return out

    def tool(self, name: str) -> ToolSpec | None:
        return next((t for t in self.tools if t.name == name), None)

    @property
    def is_cloud(self) -> bool:
        return self.egress.cls == "cloud"

    def to_public(self) -> dict[str, Any]:
        return {
            "id": self.id, "name": self.name, "provider": self.provider, "auth": self.auth,
            "egress": {"class": self.egress.cls, "disclosure": self.egress.disclosure},
            "taint": self.taint, "poll_interval_s": self.poll_interval_s,
            "config_schema": [f.to_public() for f in self.config_schema],
            "capabilities": [{"name": c.name, "label": c.label or c.name, "read_scopes": list(c.scopes_read),
                              "write_scopes": list(c.scopes_write)} for c in self.capabilities],
            "limits": {"calls_per_minute": self.limits.calls_per_minute, "burst": self.limits.burst,
                       "daily_calls": self.limits.daily_calls, "daily_writes": self.limits.daily_writes,
                       "task_writes": self.limits.task_writes},
        }


def load_manifest(data: dict) -> Manifest:
    """Build a Manifest from a plain dict (e.g. JSON). Raises ManifestError on any problem."""
    if not isinstance(data, dict):
        raise ManifestError("manifest must be an object")
    try:
        caps = tuple(Capability(**c) for c in data.get("capabilities", ()))
        cfg = tuple(ConfigField(**c) for c in data.get("config_schema", ()))
        tools = tuple(ToolSpec(**t) for t in data.get("tools", ()))
        egress = Egress(**data["egress"]) if "egress" in data else Egress("local")
        limits = Limits(**data["limits"]) if "limits" in data else Limits()
        rest = {k: v for k, v in data.items() if k not in ("capabilities", "tools", "egress", "limits", "config_schema")}
        return Manifest(capabilities=caps, tools=tools, egress=egress, limits=limits, config_schema=cfg, **rest)
    except TypeError as e:
        raise ManifestError(str(e)) from e
