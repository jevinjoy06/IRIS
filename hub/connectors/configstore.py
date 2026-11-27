"""Generic connector settings: values for ``Manifest.config_schema`` fields.

Non-secret values live in the hub DB table ``connector_config`` (JSON per key). ``secret`` fields live in the
SecretStore and are never returned: callers see only ``{"configured": bool}``. Validation is by field type with
hard size caps; unknown field names are rejected.
"""
from __future__ import annotations

import json
import logging
from typing import Any

from hub import memory
from hub.connectors import secrets
from hub.connectors.manifest import ConfigField, Manifest

log = logging.getLogger("iris.connectors.config")

MAX_LIST = 100
MAX_JSON_CHARS = 20_000
_ready: set[str] = set()


class ConfigError(ValueError):
    """A submitted value is invalid (the message never contains a secret)."""


def _conn():
    conn = memory._connect()
    key = str(memory._db_path())
    if key not in _ready:
        conn.execute("CREATE TABLE IF NOT EXISTS connector_config (connector TEXT NOT NULL, key TEXT NOT NULL, "
                     "value TEXT NOT NULL, PRIMARY KEY (connector, key))")
        conn.commit()
        _ready.add(key)
    return conn


def _secret_key(name: str) -> str:
    return "cfg_" + name


def _check(f: ConfigField, v: Any) -> Any:
    cap = f.max_len
    if f.type in ("string", "path", "secret"):
        if not isinstance(v, str) or len(v) > cap or "\x00" in v:
            raise ConfigError(f"{f.name} must be text up to {cap} characters")
        return v.strip()
    if f.type == "bool":
        if not isinstance(v, bool):
            raise ConfigError(f"{f.name} must be true or false")
        return v
    if f.type == "int":
        if isinstance(v, bool) or not isinstance(v, int) or not -(2 ** 31) <= v <= 2 ** 31:
            raise ConfigError(f"{f.name} must be a whole number")
        return v
    if f.type == "list":
        if not isinstance(v, list) or len(v) > MAX_LIST or not all(isinstance(x, str) and len(x) <= cap and "\x00" not in x
                                                                   for x in v):
            raise ConfigError(f"{f.name} must be a list of up to {MAX_LIST} text items")
        return [x.strip() for x in v if x.strip()]
    if f.type == "json":
        if not isinstance(v, (dict, list)) or len(json.dumps(v)) > MAX_JSON_CHARS:
            raise ConfigError(f"{f.name} must be a JSON object or list under {MAX_JSON_CHARS} characters")
        return v
    raise ConfigError(f"{f.name}: unsupported type")


def get_values(m: Manifest) -> dict:
    """Current values: non-secret fields (or their default), secret fields as {'configured': bool}."""
    out: dict[str, Any] = {}
    stored: dict[str, Any] = {}
    try:
        with _conn() as conn:
            for r in conn.execute("SELECT key, value FROM connector_config WHERE connector=?", (m.id,)):
                try:
                    stored[r["key"]] = json.loads(r["value"])
                except ValueError:
                    pass
    except Exception as e:  # noqa: BLE001
        log.warning("connector config read failed: %s", type(e).__name__)
    for f in m.config_schema:
        if f.type == "secret":
            try:
                out[f.name] = {"configured": secrets.has(m.id, _secret_key(f.name))}
            except secrets.SecretError:
                out[f.name] = {"configured": False}
        else:
            out[f.name] = stored.get(f.name, f.default)
    return out


def get_value(m: Manifest, name: str, default: Any = None) -> Any:
    """For connector code: one non-secret value."""
    v = get_values(m).get(name, default)
    return default if v is None else v


def get_secret(m: Manifest, name: str) -> str | None:
    """For connector code: one secret field's value."""
    return secrets.get(m.id, _secret_key(name))


def set_values(m: Manifest, values: dict, clear: list[str] | None = None) -> dict:
    """Validate and save. Secret fields: a non-empty string replaces the stored secret, an absent/empty one leaves it
    unchanged, names in ``clear`` delete it. Raises ConfigError; all-or-nothing for validation."""
    fields = {f.name: f for f in m.config_schema}
    if not isinstance(values, dict):
        raise ConfigError("values must be an object")
    unknown = sorted(set(values) - set(fields))
    if unknown:
        raise ConfigError("unknown setting: " + ", ".join(unknown)[:80])
    clean: dict[str, Any] = {}
    for name, v in values.items():
        f = fields[name]
        if f.type == "secret" and (v is None or v == ""):
            continue
        if v is None:
            if f.required:
                raise ConfigError(f"{name} is required")
            clean[name] = None
            continue
        clean[name] = _check(f, v)
    for name in clear or []:
        if name not in fields:
            raise ConfigError("unknown setting: " + str(name)[:40])
    for f in m.config_schema:
        if f.required and f.type != "secret" and f.name in values and clean.get(f.name) in (None, "", []):
            raise ConfigError(f"{f.name} is required")
    with _conn() as conn:
        for name, v in clean.items():
            f = fields[name]
            if f.type == "secret":
                secrets.set(m.id, _secret_key(name), v)
            elif v is None:
                conn.execute("DELETE FROM connector_config WHERE connector=? AND key=?", (m.id, name))
            else:
                conn.execute("INSERT INTO connector_config (connector, key, value) VALUES (?,?,?) "
                             "ON CONFLICT(connector, key) DO UPDATE SET value=excluded.value",
                             (m.id, name, json.dumps(v)))
    for name in clear or []:
        if fields[name].type == "secret":
            secrets.delete(m.id, _secret_key(name))
        else:
            with _conn() as conn:
                conn.execute("DELETE FROM connector_config WHERE connector=? AND key=?", (m.id, name))
    return get_values(m)


# ---------------------------------------------------------------- user policy (tighten-only)
RANK = {"auto": 0, "ask": 1, "never": 2}
_policy_cache: dict[tuple[str, str], dict] = {}


def _db_key() -> str:
    return str(memory._db_path())


def get_policy(connector_id: str) -> dict:
    """{'tools': {tool: 'auto'|'ask'|'never'}, 'caps_off': {'read': [names], 'write': [names]}} (user tightenings)."""
    ck = (_db_key(), connector_id)
    hit = _policy_cache.get(ck)
    if hit is not None:
        return hit
    out: dict = {"tools": {}, "caps_off": {"read": [], "write": []}}
    try:
        with _conn() as conn:
            for r in conn.execute("SELECT key, value FROM connector_config WHERE connector=? AND key IN "
                                  "('_tools', '_caps_off')", (connector_id,)):
                try:
                    v = json.loads(r["value"])
                except ValueError:
                    continue
                if r["key"] == "_tools" and isinstance(v, dict):
                    out["tools"] = {k: x for k, x in v.items() if x in RANK}
                elif r["key"] == "_caps_off" and isinstance(v, dict):
                    out["caps_off"] = {"read": list(v.get("read", [])), "write": list(v.get("write", []))}
    except Exception as e:  # noqa: BLE001 - unreadable policy: keep defaults (manifest policy still applies)
        log.warning("connector policy read failed: %s", type(e).__name__)
    _policy_cache[ck] = out
    return out


def set_policy(m: Manifest, *, tools: dict | None = None, capabilities: dict | None = None) -> dict:
    """Apply user tightenings. ``tools``: {name: 'auto'|'ask'|'never'}, never looser than the manifest default
    (a value equal to the default clears the override). ``capabilities``: {cap: {'read': bool, 'write': bool}}.
    Raises ConfigError."""
    cur = get_policy(m.id)
    new_tools = dict(cur["tools"])
    caps_off = {"read": set(cur["caps_off"]["read"]), "write": set(cur["caps_off"]["write"])}
    specs = {t.name: t for t in m.tools}
    for name, risk in (tools or {}).items():
        if name not in specs:
            raise ConfigError("unknown tool: " + str(name)[:40])
        if risk not in RANK:
            raise ConfigError("tool policy must be auto, ask or never")
        if RANK[risk] < RANK[specs[name].risk]:
            raise ConfigError(f"{name} cannot be loosened above its built-in policy ({specs[name].risk})")
        if risk == specs[name].risk:
            new_tools.pop(name, None)
        else:
            new_tools[name] = risk
    known = {c.name for c in m.capabilities}
    for cap, flags in (capabilities or {}).items():
        if cap not in known:
            raise ConfigError("unknown capability: " + str(cap)[:40])
        if not isinstance(flags, dict) or set(flags) - {"read", "write"} or not all(isinstance(v, bool) for v in flags.values()):
            raise ConfigError("capability flags must be {read: bool, write: bool}")
        for side, on in flags.items():
            (caps_off[side].discard if on else caps_off[side].add)(cap)
    with _conn() as conn:
        for key, val in (("_tools", new_tools), ("_caps_off", {k: sorted(v) for k, v in caps_off.items()})):
            conn.execute("INSERT INTO connector_config (connector, key, value) VALUES (?,?,?) "
                         "ON CONFLICT(connector, key) DO UPDATE SET value=excluded.value",
                         (m.id, key, json.dumps(val)))
    _policy_cache.pop((_db_key(), m.id), None)
    return get_policy(m.id)


def reset_cache() -> None:
    _policy_cache.clear()
