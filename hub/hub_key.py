"""The hub's identity signing key (Ed25519).

``hub_signing.key`` (owner-only, in the data dir like ``local_owner.key``, never logged, on the protected lists) holds the
private seed; ``hub_signing.pub`` holds the public key (not secret). The hub fingerprint a person compares is the SHA-256
of the PUBLIC key. ``GET /api/hub-identity`` returns the public key and a signature over
``iris-hub-key-v1|nonce|dialed host|channel``, so a client that pinned the key (from the QR, or by confirming the
fingerprint once) can tell this hub from an imposter BEFORE it sends a pairing code, and a signature made for one dialed
host does not verify at a client that dialed another.

A signature cannot stop a relay: an on-path attacker can forward the real hub's answer. On plaintext transports the
transport rule (loopback / Tailscale / *.ts.net only, see clients/laptop/oauth_client.check_hub_url) is what prevents an
on-path relay of the first contact. The shared-token HMAC proof stays for already-paired clients.
"""
from __future__ import annotations

import base64
import hashlib
import logging
import os
import secrets
import stat
from pathlib import Path

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

from hub import hub_id as _hub_id

log = logging.getLogger("iris.hubkey")
PREFIX = b"iris-hub-key-v1"

_state: dict = {}


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def key_file() -> Path:
    from hub import paths
    override = os.environ.get("IRIS_HUB_KEY_FILE", "").strip()
    return Path(override).expanduser() if override else paths.data_dir() / "hub_signing.key"


def _under_pytest() -> bool:
    return "PYTEST_CURRENT_TEST" in os.environ


def _load() -> Ed25519PrivateKey:
    path = key_file()
    cached = _state.get("key")
    if cached is not None and _state.get("path") == str(path):
        return cached
    if _under_pytest() and not os.environ.get("IRIS_HUB_KEY_FILE"):
        key = Ed25519PrivateKey.generate()  # tests never write a key file into the source tree
    else:
        key = _from_file(path)
    _state.update(key=key, path=str(path))
    return key


def _from_file(path: Path) -> Ed25519PrivateKey:
    from hub import bootstrap
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        st = None
    if st is not None:
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode) or not bootstrap._owned_by_me(st):
            raise RuntimeError(f"{path} is not a plain file of yours; refusing to use it as the hub signing key")
        return Ed25519PrivateKey.from_private_bytes(_unb64(path.read_text(encoding="utf-8").strip()))
    path.parent.mkdir(parents=True, exist_ok=True)
    seed = secrets.token_bytes(32)
    fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(_b64(seed) + chr(10))
    bootstrap._restrict(path)
    key = Ed25519PrivateKey.from_private_bytes(seed)
    try:
        path.with_name("hub_signing.pub").write_text(public_b64(key) + chr(10), encoding="utf-8")
    except OSError:
        log.warning("could not write hub_signing.pub")
    log.warning("created the hub signing key at %s", path)
    return key


def public_b64(key: Ed25519PrivateKey | None = None) -> str:
    key = key or _load()
    return _b64(key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw))


def fingerprint(pub_b64: str) -> str:
    """12 hex chars of SHA-256(public key) in groups of four, e.g. ``A1B2-C3D4-E5F6``."""
    h = hashlib.sha256(_unb64(pub_b64)).hexdigest()[:12].upper()
    return f"{h[:4]}-{h[4:8]}-{h[8:]}"


def message(nonce: str, host: str, chan: str) -> bytes:
    return b"|".join([PREFIX, nonce.encode(), _hub_id.normalize_host(host).encode(), (chan or "").encode()])


def sign(nonce: str, host: str, chan: str = "") -> str:
    return _b64(_load().sign(message(nonce, host, chan)))


def verify(pub_b64: str, sig_b64: str, nonce: str, host: str, chan: str = "") -> bool:
    try:
        Ed25519PublicKey.from_public_bytes(_unb64(pub_b64)).verify(_unb64(sig_b64), message(nonce, host, chan))
        return True
    except Exception:  # noqa: BLE001 - any malformed input is simply "not verified"
        return False


PREFIX_V2 = b"iris-hub-key-v2"


def message_v2(nonce: str, host: str, chan: str, sas: bool) -> bytes:
    """Signed identity bytes that INCLUDE the safety-word scheme: ``sas=1`` (six per-pairing words) or ``sas=0``
    (legacy four public words). A different prefix keeps it from ever being valid as a v1 message and vice versa."""
    return b"|".join([PREFIX_V2, nonce.encode(), _hub_id.normalize_host(host).encode(), (chan or "").encode(),
                      b"sas=1" if sas else b"sas=0"])


def sign_v2(nonce: str, host: str, chan: str = "", sas: bool = True) -> str:
    return _b64(_load().sign(message_v2(nonce, host, chan, sas)))


def verify_identity(body: dict, nonce: str, host: str, chan: str = "") -> bool:
    """Strict check of a ``/api/hub-identity`` answer: True ONLY for a valid ``sig2`` over ``sas=1`` (six per-pairing
    words) whose unsigned ``sas`` field agrees (== 1). Everything else is False: a missing, malformed or forged sig2,
    a stripped or flipped ``sas`` flag, and a legacy ``sas=0`` signature (never accepted, fail closed). Callers must
    treat only ``is True`` as success; there is no third state."""
    try:
        pub, sig = body.get("pubkey"), body.get("sig2")
        sas = body.get("sas")
        if not isinstance(pub, str) or not isinstance(sig, str) or sas is not True and sas != 1:
            return False
        Ed25519PublicKey.from_public_bytes(_unb64(pub)).verify(_unb64(sig), message_v2(nonce, host, chan, True))
        return True
    except Exception:  # noqa: BLE001 - malformed or forged input is simply "not verified"
        return False


def reset() -> None:
    _state.clear()


def rotate() -> tuple[str, str]:
    """Replace the signing key. The old key file is kept as ``hub_signing.key.bak-<time>`` (owner-only). Returns
    ``(old fingerprint, new fingerprint)``. A running hub keeps signing with the old key until it is restarted."""
    import time
    path = key_file()
    old_fp = fingerprint(public_b64(_from_file(path))) if path.exists() else "(none)"
    if path.exists():
        backup = path.with_name(f"{path.name}.bak-{time.strftime('%Y%m%d-%H%M%S')}")
        path.replace(backup)
        from hub import bootstrap
        bootstrap._restrict(backup)
    reset()
    new = _from_file(path)
    _state.update(key=new, path=str(path))
    return old_fp, fingerprint(public_b64(new))
