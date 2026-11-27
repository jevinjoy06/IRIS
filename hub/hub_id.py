"""R3-09/R3-01b: a stable, random hub identity.

Generated once, stored in the data dir, and never derived from a secret (no token, key or hostname hash).
Clients pin it at pairing so a different machine at the same LAN IP is refused.
"""
from __future__ import annotations

import hashlib
import hmac
import re
import secrets
from pathlib import Path

from hub import paths

_RE = re.compile(r"^[0-9a-f]{32}$")


def _file() -> Path:
    return paths.data_dir() / "hub_id"


def get_hub_id() -> str:
    """The hub's id; created on first use. Falls back to an in-process id if the data dir is read-only."""
    p = _file()
    try:
        existing = p.read_text(encoding="utf-8").strip()
        if _RE.match(existing):
            return existing
    except OSError:
        pass
    new = secrets.token_hex(16)
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(new + "\n", encoding="utf-8")
        paths.restrict_to_owner(p)
    except OSError as exc:
        print(f"[hub] could not persist hub_id ({exc}); using a process-local id", flush=True)
        _mem.setdefault("id", new)
        return _mem["id"]
    return new


_mem: dict[str, str] = {}


def normalize_host(host: str) -> str:
    """Lower-case Host with a default port (:443 / :80) dropped, so both ends agree on the bound string."""
    h = (host or "").strip().lower()
    for suffix in (":443", ":80"):
        if h.endswith(suffix):
            return h[: -len(suffix)]
    return h


def identity_proof(token: str, nonce: str, hub_id: str, host: str = "", chan: str = "") -> str:
    """Challenge response for ``GET /api/hub-identity``: an HMAC keyed by a one-way derivation of the shared
    token, so a client holding the token can tell this hub from an imposter before it sends the token. The
    token is never revealed. With ``host`` (the Host the hub saw) and ``chan`` (a client-chosen label) the proof is
    bound to them, so a challenge answered for one origin cannot be replayed to a client that dialed another.
    Mirrored in clients/laptop/endpoints.py and src/lib/endpoints.js."""
    key = hmac.new(token.encode("utf-8"), b"iris-hub-identity-v1", hashlib.sha256).digest()
    msg = f"{nonce}|{hub_id}|{normalize_host(host)}|{chan}" if (host or chan) else f"{nonce}|{hub_id}"
    return hmac.new(key, msg.encode("utf-8"), hashlib.sha256).hexdigest()
