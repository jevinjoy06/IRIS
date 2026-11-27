"""R2-01 cross-device handoff: the offer record (H1).

An offer says "continue this on your other device": a short list of artifacts (a URL, a file under an
allowlisted root up to 25 MB with its SHA-256, or an app name) addressed from one of the owner's devices to
another. It lives 10 minutes and has exactly one outcome (accepted / declined / expired). Nothing moves until the
target device accepts (the WebSocket protocol is H2); this module only validates and records. Owner-only, local.
"""
from __future__ import annotations

import hashlib
import json
import re
import secrets
import time
from pathlib import Path
from urllib.parse import urlsplit

from hub import memory

EXPIRY_SECONDS = 600
MAX_FILE_BYTES = 25 * 1024 * 1024
MAX_ARTIFACTS = 8
MAX_URL = 2048
ROOTS: list[Path] | None = None        # tests override; None = Documents/Downloads/Desktop under the file sandbox
_APP = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 ._+-]{0,39}$")
_SCHEMA = """CREATE TABLE IF NOT EXISTS handoff_offers (
    id TEXT PRIMARY KEY, source TEXT NOT NULL, target TEXT NOT NULL, created REAL NOT NULL, expires REAL NOT NULL,
    status TEXT NOT NULL, artifacts TEXT NOT NULL)"""
_COLS = "id, source, target, created, expires, status, artifacts"


class HandoffError(ValueError):
    """A refusal the owner or the model can read: bad artifact, wrong device, expired offer."""


def _conn():
    c = memory._connect()
    c.execute(_SCHEMA)
    return c


def roots() -> list[Path]:
    if ROOTS is not None:
        return [Path(r).resolve() for r in ROOTS]
    from hub.tools import file_system
    base = file_system._ALLOWED_ROOT
    return [(base / n).resolve() for n in ("Documents", "Downloads", "Desktop")]


def _inside(p: Path, root: Path) -> bool:
    try:
        p.relative_to(root)
        return True
    except ValueError:
        return False


def check_url(value: object) -> dict:
    v = str(value or "").strip()
    if not v or len(v) > MAX_URL or any(ord(ch) < 32 for ch in v):
        raise HandoffError("not a usable URL")
    parts = urlsplit(v)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise HandoffError("only http(s) links can be handed off")
    if parts.username or parts.password:
        raise HandoffError("links with embedded credentials are not handed off")
    return {"kind": "url", "value": v}


def check_app(value: object) -> dict:
    v = str(value or "").strip()
    if not _APP.match(v) or ".." in v:
        raise HandoffError("app name must be a plain name like 'Notepad'")
    return {"kind": "app", "value": v}


def check_file(value: object) -> dict:
    from hub.tools import file_system
    raw = str(value or "").strip()
    if not raw:
        raise HandoffError("no file given")
    try:
        p = Path(raw).resolve()
    except (OSError, ValueError) as e:
        raise HandoffError(f"bad file path: {type(e).__name__}") from e
    if not any(_inside(p, r) for r in roots()):
        raise HandoffError("that file is outside the folders IRIS may hand off (Documents, Downloads, Desktop)")
    if file_system.is_protected(p):
        raise HandoffError("that is a protected location; IRIS does not hand it off")
    if not p.is_file():
        raise HandoffError("file not found")
    size = p.stat().st_size
    if size > MAX_FILE_BYTES:
        raise HandoffError(f"file is {size // (1024 * 1024)} MB; the handoff limit is 25 MB")
    h = hashlib.sha256()
    with p.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return {"kind": "file", "value": str(p), "name": p.name, "size": size, "sha256": h.hexdigest()}


_CHECKS = {"url": check_url, "file": check_file, "app": check_app}


def check_artifact(spec: object) -> dict:
    """Normalise one artifact: a string (http(s) link, ``app:Name`` or a file path) or ``{kind|url|file|app: ...}``."""
    if isinstance(spec, str):
        s = spec.strip()
        if re.match(r"^https?:", s, re.I):
            return check_url(s)
        if s.lower().startswith("app:"):
            return check_app(s[4:])
        if re.match(r"^[A-Za-z][A-Za-z0-9+.-]+:(?![\\/])", s):      # some other scheme (javascript:, file:, ftp:)
            raise HandoffError("unsupported kind of link")
        return check_file(s)
    if isinstance(spec, dict):
        if spec.get("kind") in _CHECKS:
            return _CHECKS[spec["kind"]](spec.get("value"))
        for k in _CHECKS:
            if k in spec:
                return _CHECKS[k](spec[k])
    raise HandoffError("each item must be a link, a file path, or an app name")


def _row(r, now: float) -> dict:
    status = "expired" if r[5] == "pending" and now >= r[4] else r[5]
    return {"id": r[0], "source": r[1], "target": r[2], "created": r[3], "expires": r[4], "status": status,
            "artifacts": json.loads(r[6])}


def create_offer(source: str, target: str, artifacts: list, *, now: float | None = None) -> dict:
    now = time.time() if now is None else now
    if not source or not target or source == target:
        raise HandoffError("a handoff needs two different devices")
    if not isinstance(artifacts, list) or not artifacts:
        raise HandoffError("nothing to hand off")
    if len(artifacts) > MAX_ARTIFACTS:
        raise HandoffError(f"at most {MAX_ARTIFACTS} items per handoff")
    items = [check_artifact(a) for a in artifacts]
    oid = secrets.token_hex(8)
    with _conn() as c:
        c.execute(f"INSERT INTO handoff_offers ({_COLS}) VALUES (?,?,?,?,?,?,?)",
                  (oid, source, target, now, now + EXPIRY_SECONDS, "pending", json.dumps(items)))
    return get(oid, now=now)  # type: ignore[return-value]


def get(offer_id: str, *, now: float | None = None) -> dict | None:
    now = time.time() if now is None else now
    with _conn() as c:
        r = c.execute(f"SELECT {_COLS} FROM handoff_offers WHERE id = ?", (str(offer_id),)).fetchone()
    return _row(r, now) if r else None


def recent(limit: int = 10, *, now: float | None = None) -> list[dict]:
    now = time.time() if now is None else now
    with _conn() as c:
        rows = c.execute(f"SELECT {_COLS} FROM handoff_offers ORDER BY created DESC LIMIT ?",
                         (max(1, min(int(limit), 50)),)).fetchall()
    return [_row(r, now) for r in rows]


def _decide(offer_id: str, device: str, status: str, now: float | None) -> dict:
    now = time.time() if now is None else now
    o = get(offer_id, now=now)
    if o is None:
        raise HandoffError("no such handoff")
    if device != o["target"]:
        raise HandoffError("only the receiving device can answer this handoff")
    if o["status"] != "pending":
        raise HandoffError(f"this handoff is already {o['status']}")
    with _conn() as c:
        c.execute("UPDATE handoff_offers SET status = ? WHERE id = ? AND status = 'pending'", (status, o["id"]))
    return get(offer_id, now=now)  # type: ignore[return-value]


def accept(offer_id: str, device: str, *, now: float | None = None) -> dict:
    return _decide(offer_id, device, "accepted", now)


def decline(offer_id: str, device: str, *, now: float | None = None) -> dict:
    return _decide(offer_id, device, "declined", now)
