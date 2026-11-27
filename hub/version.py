"""Hub version + client/hub compatibility rules (shared by /status and the client)."""
from __future__ import annotations

import re
from pathlib import Path

HUB_VERSION = "1.0.0"
# Bump when the client<->hub wire protocol changes incompatibly.
PROTOCOL = 1
MIN_CLIENT_VERSION = "1.0.0"


def get_version() -> str:
    """Packaged builds stamp hub/VERSION (see scripts/package_hub.py); dev uses HUB_VERSION."""
    stamp = Path(__file__).resolve().parent / "VERSION"
    try:
        v = stamp.read_text(encoding="utf-8").strip()
        if v:
            return v
    except OSError:
        pass
    return HUB_VERSION


def parse(v: str) -> tuple[int, int, int]:
    m = re.match(r"^\s*v?(\d+)(?:\.(\d+))?(?:\.(\d+))?", v or "")
    if not m:
        return (0, 0, 0)
    a, b, c = (int(x or 0) for x in m.groups())
    return (a, b, c)


def check_compat(client_version: str, hub_version: str | None = None,
                 client_protocol: int | None = None) -> dict:
    """Return {"ok": bool, "level": "ok|warn|error", "message": str}."""
    hub_version = hub_version or get_version()
    if client_protocol is not None and client_protocol != PROTOCOL:
        return {"ok": False, "level": "error",
                "message": f"Protocol mismatch (client {client_protocol}, hub {PROTOCOL}): update the older side."}
    if parse(client_version) < parse(MIN_CLIENT_VERSION):
        return {"ok": False, "level": "error",
                "message": f"Client {client_version} is older than the hub's minimum {MIN_CLIENT_VERSION}."}
    c, h = parse(client_version), parse(hub_version)
    if c[0] != h[0]:
        return {"ok": False, "level": "error",
                "message": f"Major version differs (client {client_version}, hub {hub_version})."}
    if c[1] != h[1]:
        return {"ok": True, "level": "warn",
                "message": f"Client {client_version} and hub {hub_version} differ; update to match."}
    return {"ok": True, "level": "ok", "message": "Versions compatible."}


def status_fields() -> dict:
    from hub import paths

    return {"version": get_version(), "protocol": PROTOCOL,
            "min_client_version": MIN_CLIENT_VERSION, "production": paths.is_production(),
            "env": paths.env_name()}
