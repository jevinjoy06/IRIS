"""The hub signing secret and the signed tokens built on it.

Access tokens are ``iat1.<payload>.<hmac>``: a compact JSON payload signed with a per-purpose
key derived (HMAC) from the hub secret. They are verified with ``hmac.compare_digest`` and then
checked against the DB so revoking a grant takes effect on the very next request. The same
mechanism signs the approval-page session cookie and its CSRF token (different purposes, so
one cannot be replayed as another).
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets
import subprocess
from pathlib import Path

from hub import memory
from hub.oauth import store
from hub.tools.safe_env import build_minimal_env

ACCESS_PREFIX = "iat1."
SESSION_PREFIX = "ios1."
MIN_SECRET_BYTES = 32

_cache: dict[str, tuple[tuple, bytes]] = {}   # path -> (stat signature, secret)


class SecretError(RuntimeError):
    pass


def secret_path() -> Path:
    override = os.environ.get("IRIS_OAUTH_SECRET_FILE", "").strip()
    if override:
        return Path(override)
    return Path(str(memory._db_path()) + ".oauth_secret")


def _restrict_permissions(path: Path) -> None:
    """Owner-only. POSIX: 0600 (set at creation). Windows: drop inherited ACLs, grant the user."""
    if os.name != "nt":
        return
    user = os.environ.get("USERNAME")
    if not user:
        return
    try:
        subprocess.run(["icacls", str(path), "/inheritance:r", "/grant:r", f"{user}:F"],
                       capture_output=True, timeout=10, check=False, env=build_minimal_env())  # QW-01
    except (OSError, subprocess.SubprocessError):
        pass  # best effort: the file is still in the hub's own data directory


def _stat_sig(path: Path):
    try:
        st = path.stat()
        return (st.st_mtime_ns, st.st_size)
    except OSError:
        return None


def secret_fingerprint() -> str:
    """Short public identifier of the current secret; a socket/session minted under another one is stale."""
    return hashlib.sha256(b"fp/" + load_secret()).hexdigest()[:16]


def load_secret(create: bool = True) -> bytes:
    path = secret_path()
    key = str(path)
    sig = _stat_sig(path)
    if key in _cache and sig is not None and _cache[key][0] == sig:
        return _cache[key][1]   # a rotation by another process (the CLI) changes the stat signature
    if not path.exists():
        if not create:
            raise SecretError(f"hub secret file {path} does not exist")
        path.parent.mkdir(parents=True, exist_ok=True)
        material = secrets.token_urlsafe(48).encode("ascii")
        try:
            fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            pass  # another worker won the race; read theirs
        else:
            with os.fdopen(fd, "wb") as f:
                f.write(material)
            _restrict_permissions(path)
    data = path.read_bytes().strip()
    if len(data) < MIN_SECRET_BYTES:
        raise SecretError(f"hub secret file {path} is too short ({len(data)} bytes; need >= {MIN_SECRET_BYTES}); "
                          "run: python -m hub auth rotate-secret")
    _cache[key] = (_stat_sig(path), data)
    return data


def rotate_secret() -> Path:
    """Replace the secret. Every outstanding access token and owner session stops verifying."""
    path = secret_path()
    if path.exists():
        path.unlink()
    _cache.pop(str(path), None)
    load_secret(create=True)
    from hub.oauth import live
    live.schedule_close(list(live._sockets))   # sockets minted under the old secret must go
    return path


def reset_cache() -> None:
    _cache.clear()


def _key(purpose: str) -> bytes:
    return hmac.new(load_secret(), b"iris-oauth/" + purpose.encode(), hashlib.sha256).digest()


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def sign(payload: dict, purpose: str, prefix: str) -> str:
    body = _b64(json.dumps(payload, separators=(",", ":"), sort_keys=True).encode())
    sig = _b64(hmac.new(_key(purpose), (prefix + body).encode(), hashlib.sha256).digest())
    return f"{prefix}{body}.{sig}"


def verify(token: object, purpose: str, prefix: str) -> dict | None:
    """Return the payload if the signature is valid and the token unexpired, else None."""
    if not isinstance(token, str) or not token.startswith(prefix) or len(token) > 2048:
        return None
    try:
        body, sig = token[len(prefix):].split(".", 1)
        expected = _b64(hmac.new(_key(purpose), (prefix + body).encode(), hashlib.sha256).digest())
        if not hmac.compare_digest(sig.encode(), expected.encode()):
            return None
        payload = json.loads(_unb64(body))
    except (ValueError, TypeError, SecretError):
        return None
    if not isinstance(payload, dict) or float(payload.get("e", 0)) <= store.now():
        return None
    return payload


# --- access tokens -----------------------------------------------------------

def make_access_token(grant_id: str, user_id: str, scope: str, ttl: int) -> str:
    t = store.now()
    return sign({"g": grant_id, "u": user_id, "s": scope, "i": int(t), "e": int(t) + ttl}, "access", ACCESS_PREFIX)


def verify_access_token(token: object) -> dict | None:
    return verify(token, "access", ACCESS_PREFIX)


# --- owner session cookie + CSRF ----------------------------------------------

SESSION_TTL = 900


def legacy_fingerprint(token: str) -> str:
    return hashlib.sha256(b"legacy/" + token.encode()).hexdigest()[:16]


def make_session(user_id: str, grant_id: str | None = None, legacy_fp: str | None = None) -> str:
    """Owner session cookie, bound to the credential that created it: the OAuth grant (``g``,
    re-checked on every request so revoking the grant ends the session) or the legacy token
    fingerprint (``k``; rotating IRIS_TOKEN ends it). The HMAC key derives from the hub secret,
    so rotating that ends every session too."""
    return sign({"u": user_id, "g": grant_id, "k": legacy_fp, "n": secrets.token_urlsafe(8),
                 "e": int(store.now()) + SESSION_TTL}, "session", SESSION_PREFIX)


def verify_session(token: object) -> dict | None:
    return verify(token, "session", SESSION_PREFIX)


def csrf_for(session_token: str) -> str:
    return _b64(hmac.new(_key("csrf"), session_token.encode(), hashlib.sha256).digest())


def csrf_ok(session_token: str, supplied: object) -> bool:
    return isinstance(supplied, str) and hmac.compare_digest(supplied.encode(), csrf_for(session_token).encode())


def weak_secret_reason() -> str | None:
    """For doctor: None if fine, else why the secret is unusable."""
    path = secret_path()
    if not path.exists():
        return None
    try:
        data = path.read_bytes().strip()
    except OSError as e:
        return f"unreadable: {e}"
    if len(data) < MIN_SECRET_BYTES:
        return f"only {len(data)} bytes"
    return None




def proof_key(grant_id: str) -> str:
    """Per-device key for the hub identity challenge (``GET /api/hub-identity``). Derived from the hub secret
    and the grant id, so it needs no storage, differs per device, and dies with the grant (the endpoint refuses
    revoked grants) or a secret rotation. Issued to the device with its tokens; never the owner token."""
    return hmac.new(_key("identity-proof"), grant_id.encode("utf-8"), hashlib.sha256).hexdigest()


def decoy_proof_key(kid: str) -> str:
    """What the challenge signs with for an unknown or revoked ``kid``: a key no client holds, so the reply has
    the same shape as a real one and reveals nothing about which grants exist."""
    return hmac.new(_key("identity-decoy"), kid.encode("utf-8"), hashlib.sha256).hexdigest()
