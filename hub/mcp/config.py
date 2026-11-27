"""hub/mcp.json: which MCP servers IRIS connects to.

Shape::

    {"servers": {"<name>": {
        "command": "npx", "args": [...], "env": {"K": "${ENV_VAR}"},      # stdio, or
        "url": "https://host/mcp", "headers": {"Authorization": "Bearer ${TOKEN}"},  # HTTP
        "transport": "http" | "sse",          # url servers only (default http)
        "enabled": true,
        "trust": "untrusted" | "trusted-readonly",
        "tools": {"allow": [...], "deny": [...], "readonly": [...]},
        "connect_timeout": 30, "call_timeout": 30, "max_result_chars": 6000}}}

``${VAR}`` references in env/headers/args are resolved from the process
environment at connect time; secrets never live in the file.
"""
from __future__ import annotations

import json
import logging
import os
import re
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

log = logging.getLogger("iris.mcp")

TRUST_UNTRUSTED = "untrusted"
TRUST_READONLY = "trusted-readonly"
TRUST_LEVELS = (TRUST_UNTRUSTED, TRUST_READONLY)

DEFAULT_CONNECT_TIMEOUT = 30.0
DEFAULT_CALL_TIMEOUT = 30.0
DEFAULT_MAX_RESULT_CHARS = 6000

_ENV_REF = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")
_SERVER_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,31}$")


class ConfigError(ValueError):
    """The config file or one server entry is unusable."""


def config_path() -> Path:
    override = os.environ.get("IRIS_MCP_CONFIG")
    if override:
        return Path(override)
    return Path(__file__).resolve().parent.parent / "mcp.json"


@dataclass
class ServerConfig:
    name: str
    command: str = ""
    args: list[str] = field(default_factory=list)
    env: dict[str, str] = field(default_factory=dict)
    cwd: str | None = None
    url: str = ""
    headers: dict[str, str] = field(default_factory=dict)
    transport: str = "stdio"          # stdio | http | sse
    enabled: bool = True
    trust: str = TRUST_UNTRUSTED
    egress: str = "cloud"             # "local" = a stdio server you declare never reaches the network (allowed in local-only mode)
    allow: list[str] = field(default_factory=list)
    deny: list[str] = field(default_factory=list)
    readonly: list[str] = field(default_factory=list)
    connect_timeout: float = DEFAULT_CONNECT_TIMEOUT
    call_timeout: float = DEFAULT_CALL_TIMEOUT
    max_result_chars: int = DEFAULT_MAX_RESULT_CHARS
    error: str = ""                   # set when the entry itself is invalid

    def signature(self) -> str:
        """Identity of everything that needs a reconnect when it changes."""
        d = {k: v for k, v in self.__dict__.items() if k != "enabled"}
        return json.dumps(d, sort_keys=True, default=str)

    def tool_listed(self, names: list[str], tool: str) -> bool:
        return tool in names


class MissingEnv(ConfigError):
    pass


def expand(value: str, environ: dict[str, str] | None = None) -> str:
    """Replace ${VAR} from the environment; an unset variable is an error
    (never silently an empty secret)."""
    environ = os.environ if environ is None else environ

    def sub(m: re.Match) -> str:
        v = environ.get(m.group(1))
        if v is None or v == "":
            raise MissingEnv(f"environment variable {m.group(1)} is not set")
        return v
    return _ENV_REF.sub(sub, value)


def expand_map(values: dict[str, str], environ: dict[str, str] | None = None) -> dict[str, str]:
    return {k: expand(v, environ) for k, v in values.items()}


def _str_list(v: Any, what: str) -> list[str]:
    if v is None:
        return []
    if not isinstance(v, list) or not all(isinstance(x, str) for x in v):
        raise ConfigError(f"{what} must be a list of strings")
    return list(v)


def _str_map(v: Any, what: str) -> dict[str, str]:
    if v is None:
        return {}
    if not isinstance(v, dict) or not all(isinstance(k, str) and isinstance(x, (str, int, float)) for k, x in v.items()):
        raise ConfigError(f"{what} must be an object of strings")
    return {k: str(x) for k, x in v.items()}


def _num(v: Any, default: float, what: str, lo: float, hi: float) -> float:
    if v is None:
        return default
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not lo <= v <= hi:
        raise ConfigError(f"{what} must be a number between {lo} and {hi}")
    return float(v)


def parse_server(name: str, raw: Any) -> ServerConfig:
    """Parse one entry. Never raises: a bad entry yields a config with ``error`` set
    so one broken server cannot hide the others."""
    cfg = ServerConfig(name=str(name))
    try:
        if not _SERVER_NAME.match(cfg.name):
            raise ConfigError("server name must be 1-32 chars of letters, digits, '_' or '-'")
        if not isinstance(raw, dict):
            raise ConfigError("server entry must be an object")
        cfg.enabled = raw.get("enabled", True) is not False
        trust = raw.get("trust", TRUST_UNTRUSTED)
        # Anything unrecognised is the strict level: unknown values never loosen.
        cfg.trust = trust if trust in TRUST_LEVELS else TRUST_UNTRUSTED
        cfg.egress = "local" if raw.get("egress") == "local" else "cloud"   # anything else = cloud (blocked in local-only mode)
        tools = raw.get("tools") or {}
        if not isinstance(tools, dict):
            raise ConfigError("tools must be an object")
        cfg.allow = _str_list(tools.get("allow"), "tools.allow")
        cfg.deny = _str_list(tools.get("deny"), "tools.deny")
        cfg.readonly = _str_list(tools.get("readonly"), "tools.readonly")
        cfg.connect_timeout = _num(raw.get("connect_timeout"), DEFAULT_CONNECT_TIMEOUT, "connect_timeout", 1, 600)
        cfg.call_timeout = _num(raw.get("call_timeout"), DEFAULT_CALL_TIMEOUT, "call_timeout", 1, 600)
        cfg.max_result_chars = int(_num(raw.get("max_result_chars"), DEFAULT_MAX_RESULT_CHARS,
                                        "max_result_chars", 200, 200_000))
        if raw.get("url"):
            if not isinstance(raw["url"], str) or not re.match(r"^https?://", raw["url"], re.I):
                raise ConfigError("url must start with http:// or https://")
            cfg.url = raw["url"]
            t = str(raw.get("transport") or "http").lower()
            if t not in ("http", "sse", "streamable-http"):
                raise ConfigError("transport must be 'http' or 'sse'")
            cfg.transport = "sse" if t == "sse" else "http"
            cfg.headers = _str_map(raw.get("headers"), "headers")
        elif raw.get("command"):
            if not isinstance(raw["command"], str):
                raise ConfigError("command must be a string")
            cfg.command = raw["command"]
            cfg.args = _str_list(raw.get("args"), "args")
            cfg.env = _str_map(raw.get("env"), "env")
            cwd = raw.get("cwd")
            cfg.cwd = cwd if isinstance(cwd, str) and cwd else None
        else:
            raise ConfigError("needs either 'command' (stdio) or 'url' (HTTP)")
    except ConfigError as e:
        cfg.error = str(e)
    return cfg


def load(path: Path | None = None) -> dict[str, ServerConfig]:
    """All configured servers (name -> config). A missing file is simply no servers;
    an unreadable one is logged and treated the same (never blocks startup)."""
    path = path or config_path()
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    except OSError as e:
        log.warning("cannot read %s: %s", path, e)
        return {}
    try:
        data = json.loads(text)
    except json.JSONDecodeError as e:
        log.warning("%s is not valid JSON: %s", path, e)
        return {}
    servers = data.get("servers") if isinstance(data, dict) else None
    if not isinstance(servers, dict):
        log.warning("%s has no 'servers' object", path)
        return {}
    return {str(n): parse_server(n, raw) for n, raw in servers.items()}


def set_enabled(name: str, enabled: bool, path: Path | None = None) -> None:
    """Persist ``enabled`` for one server, atomically (temp file + replace),
    leaving every other byte of the structure intact."""
    path = path or config_path()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as e:
        raise ConfigError(f"cannot update {path.name}: {e}") from e
    servers = data.get("servers") if isinstance(data, dict) else None
    if not isinstance(servers, dict) or name not in servers or not isinstance(servers[name], dict):
        raise KeyError(name)
    servers[name]["enabled"] = bool(enabled)
    fd, tmp = tempfile.mkstemp(prefix=".mcp-", suffix=".json", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
            f.write("\n")
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
