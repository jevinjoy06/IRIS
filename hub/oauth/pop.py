"""Device-key proof of possession for the installed web app (AP-02).

The phone holds a non-extractable ECDSA P-256 key; the hub stores only the PUBLIC JWK on the grant. Every refresh
or revoke carries ``X-IRIS-Proof``: a compact JWS (ES256) over ``{htm, htu, hub_id, grant_id, iat, jti}``. A stolen
refresh cookie is useless without a fresh proof, a proof cannot be replayed (jti cache), used later (iat window),
sent to another URL or method (htm/htu), another hub (hub_id) or another grant (grant_id).

Pure and synchronous: no I/O, an injectable clock, one in-memory jti cache. A restart empties it, so the cache
carries a restart epoch (``min_iat``): proofs issued before this process started are refused, and a full cache
refuses new jtis instead of evicting live ones.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time
from collections import OrderedDict

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature

SKEW = 60.0              # |now - iat| must be within this many seconds
JTI_TTL = 300.0          # remember a jti at least this long (> 2 * SKEW)
JTI_MAX = 4096
MAX_PROOF_CHARS = 2048
_BAD_HEADER_KEYS = ("jwk", "jku", "x5c", "x5u", "kid", "crit")


class PopError(Exception):
    """A proof was refused. ``reason`` is for logs and tests only; callers answer a uniform 401."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


def _unb64(text: str) -> bytes:
    if not isinstance(text, str) or not text.isascii():
        raise PopError("malformed")
    try:
        return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))
    except (ValueError, TypeError):
        raise PopError("malformed") from None


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def normalize_jwk(jwk: object) -> dict:
    """Validate a public P-256 JWK and return it reduced to ``{kty, crv, x, y}``. Raises PopError."""
    if not isinstance(jwk, dict) or jwk.get("kty") != "EC" or jwk.get("crv") != "P-256":
        raise PopError("bad_key")
    if "d" in jwk:  # a private key must never be sent to (or stored by) the hub
        raise PopError("private_key")
    x, y = jwk.get("x"), jwk.get("y")
    if not isinstance(x, str) or not isinstance(y, str):
        raise PopError("bad_key")
    xb, yb = _unb64(x), _unb64(y)
    if len(xb) != 32 or len(yb) != 32:
        raise PopError("bad_key")
    try:  # also proves the point is on the curve
        ec.EllipticCurvePublicNumbers(int.from_bytes(xb, "big"), int.from_bytes(yb, "big"),
                                      ec.SECP256R1()).public_key()
    except ValueError:
        raise PopError("bad_key") from None
    return {"kty": "EC", "crv": "P-256", "x": _b64(xb), "y": _b64(yb)}


def thumbprint(jwk: dict) -> str:
    """RFC 7638 SHA-256 thumbprint of a P-256 public JWK."""
    n = normalize_jwk(jwk)
    canon = json.dumps({"crv": n["crv"], "kty": n["kty"], "x": n["x"], "y": n["y"]},
                       separators=(",", ":"), sort_keys=True)
    return _b64(hashlib.sha256(canon.encode("ascii")).digest())


class JtiCache:
    """Bounded, expiring set of seen (grant, jti) pairs."""

    def __init__(self, ttl: float = JTI_TTL, cap: int = JTI_MAX, min_iat: float = 0.0):
        self.ttl, self.cap = ttl, cap
        # Restart epoch: the memory dies with the process, so a proof issued before this cache existed could be a
        # replay of one already used. Refuse any proof whose iat predates it (a fresh one is always possible).
        self.min_iat = min_iat
        self._seen: OrderedDict[tuple[str, str], float] = OrderedDict()

    def replayed(self, grant_id: str, jti: str, now: float) -> bool:
        """True if already seen (or the cache is full: fail closed, never evict a live jti); otherwise records it
        and returns False."""
        while self._seen:
            key, t = next(iter(self._seen.items()))
            if now - t > self.ttl:
                self._seen.popitem(last=False)
            else:
                break
        k = (grant_id, jti)
        if k in self._seen or len(self._seen) >= self.cap:
            return True
        self._seen[k] = now
        return False

    def clear(self) -> None:
        self._seen.clear()
        self.min_iat = 0.0  # only tests/reset_state clear; a real process starts with its epoch below


default_cache = JtiCache(min_iat=time.time())


def verify(token: object, jwk: dict, *, htm: str, htu: str, hub_id: str, grant_id: str, now: float,
           cache: JtiCache | None = None) -> dict:
    """Return the proof payload if ``token`` is a fresh, unreplayed ES256 proof by ``jwk`` bound to this
    request (method, URL, hub, grant). Raises PopError otherwise. The jti is recorded only after the signature
    verifies, so unauthenticated junk cannot fill the cache."""
    if not isinstance(token, str) or not token or len(token) > MAX_PROOF_CHARS:
        raise PopError("missing")
    parts = token.split(".")
    if len(parts) != 3:
        raise PopError("malformed")
    try:
        header = json.loads(_unb64(parts[0]))
        payload = json.loads(_unb64(parts[1]))
    except (ValueError, UnicodeDecodeError):
        raise PopError("malformed") from None
    if not isinstance(header, dict) or not isinstance(payload, dict):
        raise PopError("malformed")
    if header.get("alg") != "ES256" or any(k in header for k in _BAD_HEADER_KEYS):
        raise PopError("bad_alg")
    sig = _unb64(parts[2])
    if len(sig) != 64:
        raise PopError("bad_signature")
    nk = normalize_jwk(jwk)
    key = ec.EllipticCurvePublicNumbers(int.from_bytes(_unb64(nk["x"]), "big"),
                                        int.from_bytes(_unb64(nk["y"]), "big"), ec.SECP256R1()).public_key()
    try:
        key.verify(encode_dss_signature(int.from_bytes(sig[:32], "big"), int.from_bytes(sig[32:], "big")),
                   (parts[0] + "." + parts[1]).encode("ascii"), ec.ECDSA(hashes.SHA256()))
    except InvalidSignature:
        raise PopError("bad_signature") from None
    for name, want in (("htm", htm.upper()), ("htu", htu), ("hub_id", hub_id), ("grant_id", grant_id)):
        got = payload.get(name)
        if name == "htm" and isinstance(got, str):
            got = got.upper()
        if not isinstance(got, str) or not hmac.compare_digest(got.encode(), want.encode()):
            raise PopError("bound_" + name)
    iat = payload.get("iat")
    if isinstance(iat, bool) or not isinstance(iat, (int, float)) or abs(now - float(iat)) > SKEW:
        raise PopError("stale")
    cache = cache if cache is not None else default_cache
    if float(iat) < cache.min_iat:
        raise PopError("stale")
    jti = payload.get("jti")
    if not isinstance(jti, str) or not 8 <= len(jti) <= 128:
        raise PopError("bad_jti")
    if cache.replayed(grant_id, jti, now):
        raise PopError("replay")
    return payload
