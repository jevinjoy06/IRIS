"""Signed-firmware manifest verifier (STUB, spec: docs/specs/edge-device.md section 7).

A firmware/package manifest is a canonical JSON document signed with the OWNER's offline Ed25519 key. The device (and the
hub, before it advertises an update) accepts an image only if ALL of these hold:

1. the signature verifies over the exact manifest bytes against a pinned public key (the key ships with the node at
   pairing, never fetched from the network);
2. ``device_class`` matches and ``version`` is strictly newer than the installed one (no downgrade / rollback);
3. the image's SHA-256 and size equal the manifest's;
4. the manifest is not expired (``not_after``), and its ``key_id`` is not in the revoked list.

This module is a verifier only: it never downloads, installs or flashes anything. It is pure (no I/O besides the bytes
handed in) so the same logic can be ported to the node. Fail closed: any malformed input returns a refusal, never raises.
"""
from __future__ import annotations

import base64
import hashlib
import json
import math
import re
from dataclasses import dataclass

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

MAX_MANIFEST_BYTES = 16 * 1024
_VERSION = re.compile(r"(\d{1,4})\.(\d{1,4})\.(\d{1,4})")
_HEX64 = re.compile(r"[0-9a-f]{64}")
_CLASS = re.compile(r"[a-z][a-z0-9-]{0,31}")
REQUIRED = {"device_class", "version", "sha256", "size", "key_id", "not_after"}


@dataclass(frozen=True)
class Verdict:
    ok: bool
    reason: str = ""
    manifest: dict | None = None


def _refuse(reason: str) -> Verdict:
    return Verdict(False, reason)


def _ver(v: object) -> tuple[int, int, int] | None:
    m = _VERSION.fullmatch(v) if isinstance(v, str) else None
    return tuple(int(x) for x in m.groups()) if m else None


def canonical(manifest: dict) -> bytes:
    """The bytes that are signed: sorted keys, no spaces, UTF-8. The signer and the verifier must agree on this."""
    return json.dumps(manifest, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("ascii")


def verify_manifest(manifest_bytes: bytes, signature_b64: str, pinned_keys: dict[str, bytes], *, device_class: str,
                    installed_version: str, now: float, revoked_key_ids: frozenset[str] = frozenset()) -> Verdict:
    """Verify a manifest. ``pinned_keys`` maps key_id -> 32-byte raw Ed25519 public key."""
    try:
        if not isinstance(manifest_bytes, (bytes, bytearray)) or len(manifest_bytes) > MAX_MANIFEST_BYTES:
            return _refuse("manifest_size")
        try:
            manifest = json.loads(bytes(manifest_bytes).decode("utf-8"))
        except (UnicodeDecodeError, ValueError, RecursionError):
            return _refuse("manifest_not_json")
        if not isinstance(manifest, dict) or not REQUIRED <= set(manifest):
            return _refuse("manifest_fields")
        if canonical(manifest) != bytes(manifest_bytes):
            return _refuse("manifest_not_canonical")          # signed bytes must be exactly the canonical form
        key_id = manifest["key_id"]
        if not isinstance(key_id, str) or key_id in revoked_key_ids:
            return _refuse("key_revoked")
        raw = pinned_keys.get(key_id)
        if raw is None or len(raw) != 32:
            return _refuse("unknown_key")
        try:
            sig = base64.b64decode(signature_b64, validate=True)
            Ed25519PublicKey.from_public_bytes(raw).verify(sig, bytes(manifest_bytes))
        except (InvalidSignature, ValueError, TypeError):
            return _refuse("bad_signature")
        if manifest["device_class"] != device_class or not _CLASS.fullmatch(str(manifest["device_class"])):
            return _refuse("wrong_device_class")
        new, old = _ver(manifest["version"]), _ver(installed_version)
        if new is None or old is None:
            return _refuse("bad_version")
        if new <= old:
            return _refuse("downgrade_or_replay")
        na = manifest["not_after"]
        if isinstance(na, bool) or not isinstance(na, (int, float)) or not math.isfinite(na) or now > na:
            return _refuse("expired")
        if not isinstance(manifest["sha256"], str) or not _HEX64.fullmatch(manifest["sha256"]):
            return _refuse("bad_digest")
        sz = manifest["size"]
        if isinstance(sz, bool) or not isinstance(sz, int) or not 0 < sz <= 512 * 1024 * 1024:
            return _refuse("bad_size")
        return Verdict(True, "", manifest)
    except Exception:  # noqa: BLE001 - a verifier must fail closed on anything unexpected
        return _refuse("verifier_error")


def verify_image(manifest: dict, image: bytes) -> Verdict:
    """After ``verify_manifest``: the image bytes must match the signed digest and size exactly."""
    if len(image) != manifest.get("size") or hashlib.sha256(image).hexdigest() != manifest.get("sha256"):
        return _refuse("image_mismatch")
    return Verdict(True, "", manifest)
