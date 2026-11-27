"""Forge signed export/import bundle (F3-b, design 6.10; UD-F10, FG-I12).

A bundle moves ONE tool version between the owner's own hubs. It is DATA: the importer never executes, compiles or
imports anything from it (the static checker only parses source text).

Wire format (``iris-forge-bundle-v1``): one canonical JSON object (sorted keys, no whitespace, ASCII, base64url fields
without padding). No zip. Exactly these keys, nothing else: ``format``, ``manifest`` (canonical manifest JSON bytes,
provenance excluded), ``code``, ``tests``, ``hash`` (``manifest.hash_parts``), ``hub_id`` (fingerprint of ``pubkey``),
``pubkey`` (exporter Ed25519 public key), ``exported_at`` (integer epoch seconds), ``sig``. The importer re-serializes
what it parsed and demands byte equality with the input, so ANY single-byte change anywhere is refused (including
changes that would still parse to the same value).

Signature: Ed25519 over ``signing_message(hash, manifest_hash, fingerprint, exported_at)``: five length-prefixed
fields (4-byte big-endian length each) starting with the domain tag ``iris-forge-bundle-v1``. Every other signed
message in the repo (hub_key v1/v2 identity, ``iris-update-v1`` manifests) starts with an ASCII tag and no length
prefix, so none can be a forge-bundle message and a bundle message can never verify as one of theirs.

Trust: ``trusted_keys`` is the owner's PINNED paired-hub keys. An unknown key is refused. A valid signature grants
NOTHING beyond "made on your other hub": the import is re-checked here (hash, strict manifest validation, static
checker) and always lands as a NEW DRAFT version (never above; the normal lifecycle moves it to quarantine and the owner
approves it). Tier, approvals, usage, risk reductions and budgets are never carried; the declared risk stays as the
manifest says (the effective risk is never below it).

Optional password wrapper (``IRISFGE1`` + header + AES-256-GCM, scrypt key, header is the AAD) for untrusted channels.
The signature is checked after decryption.
"""
from __future__ import annotations

import base64
import hashlib
import json
import secrets
import threading
import time
import unicodedata
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Mapping

from cryptography.exceptions import InvalidSignature, InvalidTag
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.scrypt import Scrypt
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

from hub.forge import manifest as mf
from hub.forge import store as fs

FORMAT = "iris-forge-bundle-v1"
DOMAIN = FORMAT.encode()
ENC_MAGIC = b"IRISFGE1"
KEYS = frozenset({"format", "manifest", "code", "tests", "hash", "hub_id", "pubkey", "exported_at", "sig"})
MAX_BUNDLE_BYTES = 160 * 1024            # 4/3 * (8 KB manifest + 16 KB code + 32 KB tests) + framing, with slack
MAX_ENCRYPTED_BYTES = MAX_BUNDLE_BYTES + 1024
MAX_AGE_DAYS = 30
FUTURE_SKEW_S = 300
SCRYPT_N, SCRYPT_R, SCRYPT_P = 2 ** 17, 8, 1
ALLOWED_SCRYPT_N = (2 ** 10, 2 ** 14, 2 ** 15, 2 ** 16, 2 ** 17)
MIN_PASSWORD = 8
MAX_PASSWORD = 256                       # SA-F3 F-12: bounded BEFORE any key derivation
SCRYPT_MAX_R, SCRYPT_MAX_P = SCRYPT_R, SCRYPT_P   # a file can never ask for more than this hub's own cost
_KDF_SLOTS = threading.BoundedSemaphore(2)         # at most two scrypt derivations (128 MiB each) at a time
_HEX = frozenset("0123456789abcdef")


class BundleError(ValueError):
    """Internal refusal carrying a stable machine code; converted to an ``ImportResult`` at the boundary."""

    def __init__(self, code: str, message: str, name: str = "") -> None:
        super().__init__(message)
        self.code = code
        self.name = name


@dataclass(frozen=True)
class ImportResult:
    ok: bool
    status: str                 # "imported" | "already_present" | "refused"
    code: str                   # "ok" | "already_present" | refusal code
    reason: str                 # owner-safe sentence
    name: str = ""
    hash: str = ""
    tier: str = ""              # tier of the stored version ("draft" when imported)
    exporter: str = ""          # fingerprint of the signing hub
    provenance: str = ""        # "imported from <fingerprint> at <time>"
    warnings: tuple[str, ...] = field(default_factory=tuple)


# ------------------------------------------------------------------------------------------------------------ helpers
def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _unb64(text: str) -> bytes:
    if not isinstance(text, str) or not text.isascii() or "=" in text:
        raise BundleError("malformed", "bad base64 field")
    try:
        return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))
    except (ValueError, TypeError) as exc:
        raise BundleError("malformed", "bad base64 field") from exc


def _canon(obj: dict) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("ascii")


def _pairs(pairs: list) -> dict:
    out: dict = {}
    for k, v in pairs:
        if k in out:
            raise BundleError("malformed", "duplicate field")
        out[k] = v
    return out


def _bad_const(_c: str) -> None:
    raise BundleError("malformed", "bad number")


def _loads(raw: bytes) -> Any:
    try:
        return json.loads(raw.decode("utf-8"), object_pairs_hook=_pairs, parse_constant=_bad_const)
    except BundleError:
        raise
    except (ValueError, RecursionError) as exc:
        raise BundleError("malformed", "not a forge bundle") from exc


def fingerprint_of(pub: bytes) -> str:
    h = hashlib.sha256(pub).hexdigest()[:12].upper()
    return f"{h[:4]}-{h[4:8]}-{h[8:]}"


def _pub_raw(key: Ed25519PrivateKey) -> bytes:
    return key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)


def signing_message(hash_: str, manifest_hash: str, fingerprint: str, exported_at: int) -> bytes:
    """Domain-separated, length-prefixed signed bytes (see module docstring)."""
    out = b""
    for part in (DOMAIN, hash_.encode(), manifest_hash.encode(), fingerprint.encode(), str(int(exported_at)).encode()):
        out += len(part).to_bytes(4, "big") + part
    return out


def _iso(ts: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts))


def _key_set(trusted_keys: Mapping[str, str] | Iterable[str] | None) -> set[bytes]:
    vals = trusted_keys.values() if isinstance(trusted_keys, Mapping) else (trusted_keys or ())
    out: set[bytes] = set()
    for v in vals:
        try:
            raw = _unb64(v) if isinstance(v, str) else bytes(v)
        except (BundleError, TypeError, ValueError):
            continue            # an unusable pin never matches anything
        if len(raw) == 32:
            out.add(raw)
    return out


# ------------------------------------------------------------------------------------------------------------ export
def export_bundle(store: fs.Store, name: str, hash: str, *, key: Ed25519PrivateKey, include_drafts: bool = False,
                  now: float | None = None) -> bytes:
    """Serialize one stored version as a signed bundle. Raises ``BundleError`` when it may not be exported.
    Only approved-tier versions (or a formerly approved, now superseded one) unless ``include_drafts``; blocked
    (tampered) versions never. Store-internal fields (tier, usage, events, provenance) are never written."""
    v = store.get_version(hash)
    if v is None or v.name != name:
        raise BundleError("unknown_version", "no such tool version")
    if v.blocked:
        raise BundleError("blocked", "this version failed its integrity check")
    ok = v.tier in fs.APPROVED_TIERS or (v.tier == "superseded" and v.ever_approved)
    if include_drafts and v.tier in ("draft", "quarantined"):
        ok = True
    if not ok:
        raise BundleError("not_approved", "only approved versions can be exported (draft export must be requested)")
    manifest_bytes = v.manifest_json.encode("utf-8")
    if mf.hash_parts(manifest_bytes, v.code, v.tests) != v.hash:
        raise BundleError("blocked", "this version failed its integrity check")
    pub = _pub_raw(key)
    fp = fingerprint_of(pub)
    ts = int(store.now() if now is None else now)
    msg = signing_message(v.hash, hashlib.sha256(manifest_bytes).hexdigest(), fp, ts)
    body = {"format": FORMAT, "manifest": _b64(manifest_bytes), "code": _b64(v.code), "tests": _b64(v.tests),
            "hash": v.hash, "hub_id": fp, "pubkey": _b64(pub), "exported_at": ts, "sig": _b64(key.sign(msg))}
    blob = _canon(body)
    if len(blob) > MAX_BUNDLE_BYTES:
        raise BundleError("too_large", "bundle too large")
    return blob


# ------------------------------------------------------------------------------------------------------------ password wrapper
def _kdf(password: str, salt: bytes, n: int) -> bytes:
    """scrypt with parameters capped at this hub's own (N <= 2**17, r = 8, p = 1) and a global concurrency cap, so a
    hostile file can neither pick its cost nor pile up derivations (F-12). Passwords are NFC-normalised so the same
    password typed on another OS decrypts the same file."""
    if n not in ALLOWED_SCRYPT_N or n > SCRYPT_N or SCRYPT_R > SCRYPT_MAX_R or SCRYPT_P > SCRYPT_MAX_P:
        raise BundleError("bad_kdf", "unsupported scrypt cost")
    if not isinstance(password, str) or len(password) > MAX_PASSWORD:
        raise BundleError("bad_password", "wrong password or damaged file")
    if not _KDF_SLOTS.acquire(blocking=False):
        raise BundleError("busy", "too many password checks at once; try again in a moment")
    try:
        return Scrypt(salt=salt, length=32, n=n, r=SCRYPT_R, p=SCRYPT_P).derive(
            unicodedata.normalize("NFC", password).encode("utf-8"))
    finally:
        _KDF_SLOTS.release()


def encrypt_bundle(blob: bytes, password: str, *, scrypt_n: int = SCRYPT_N) -> bytes:
    if not isinstance(password, str) or len(password) < MIN_PASSWORD or len(password) > MAX_PASSWORD:
        raise BundleError("weak_password", f"password must be {MIN_PASSWORD} to {MAX_PASSWORD} characters")
    if scrypt_n not in ALLOWED_SCRYPT_N:
        raise BundleError("bad_kdf", "unsupported scrypt cost")
    salt, nonce = secrets.token_bytes(16), secrets.token_bytes(12)
    header = _canon({"kdf": "scrypt", "n": scrypt_n, "nonce": _b64(nonce), "salt": _b64(salt), "v": 1})
    ct = AESGCM(_kdf(password, salt, scrypt_n)).encrypt(nonce, blob, ENC_MAGIC + header)
    return ENC_MAGIC + len(header).to_bytes(2, "big") + header + ct


def is_encrypted(blob: object) -> bool:
    return isinstance(blob, (bytes, bytearray)) and bytes(blob[:len(ENC_MAGIC)]) == ENC_MAGIC


def decrypt_bundle(data: bytes, password: str) -> bytes:
    if len(data) > MAX_ENCRYPTED_BYTES:
        raise BundleError("too_large", "bundle too large")
    try:
        hl = int.from_bytes(data[len(ENC_MAGIC):len(ENC_MAGIC) + 2], "big")
        raw = data[len(ENC_MAGIC) + 2:len(ENC_MAGIC) + 2 + hl]
        h = _loads(raw)
        if (not isinstance(h, dict) or set(h) != {"kdf", "n", "nonce", "salt", "v"} or h["v"] != 1
                or h["kdf"] != "scrypt" or isinstance(h["n"], bool) or not isinstance(h["n"], int)
                or h["n"] not in ALLOWED_SCRYPT_N or h["n"] > SCRYPT_N or _canon(h) != raw):
            raise BundleError("malformed", "bad encrypted header")
        salt, nonce = _unb64(h["salt"]), _unb64(h["nonce"])
        if len(salt) != 16 or len(nonce) != 12:
            raise BundleError("malformed", "bad encrypted header")
        if not isinstance(password, str) or not password or len(password) > MAX_PASSWORD:
            raise BundleError("bad_password", "wrong password or damaged file")
        return AESGCM(_kdf(password, salt, h["n"])).decrypt(nonce, data[len(ENC_MAGIC) + 2 + hl:],
                                                           ENC_MAGIC + raw)
    except InvalidTag as exc:
        raise BundleError("bad_password", "wrong password or damaged file") from exc


# ------------------------------------------------------------------------------------------------------------ import
def _parse(blob: bytes) -> dict:
    if not isinstance(blob, (bytes, bytearray)):
        raise BundleError("malformed", "a bundle is bytes")
    blob = bytes(blob)
    if len(blob) > MAX_BUNDLE_BYTES:
        raise BundleError("too_large", "bundle too large")
    d = _loads(blob)
    if not isinstance(d, dict):
        raise BundleError("malformed", "not a forge bundle")
    if set(d) != KEYS:
        raise BundleError("malformed", "unknown or missing fields")
    if d["format"] != FORMAT:
        raise BundleError("malformed", "unsupported bundle format")
    for k in ("manifest", "code", "tests", "hash", "hub_id", "pubkey", "sig"):
        if not isinstance(d[k], str):
            raise BundleError("malformed", f"bad {k}")
    if type(d["exported_at"]) is not int or d["exported_at"] < 0:
        raise BundleError("malformed", "bad export time")
    if len(d["hash"]) != 64 or not set(d["hash"]) <= _HEX:
        raise BundleError("malformed", "bad hash")
    dec = {k: _unb64(d[k]) for k in ("manifest", "code", "tests", "pubkey", "sig")}
    if len(dec["pubkey"]) != 32 or len(dec["sig"]) != 64:
        raise BundleError("malformed", "bad key or signature size")
    if len(dec["manifest"]) > mf.MAX_MANIFEST_BYTES:
        raise BundleError("too_large", "manifest too large")
    if len(dec["code"]) > mf.MAX_CODE_BYTES:
        raise BundleError("too_large", "code too large")
    if len(dec["tests"]) > mf.MAX_TEST_BYTES:
        raise BundleError("too_large", "tests too large")
    rebuilt = dict(d, manifest=_b64(dec["manifest"]), code=_b64(dec["code"]), tests=_b64(dec["tests"]),
                   pubkey=_b64(dec["pubkey"]), sig=_b64(dec["sig"]))
    if _canon(rebuilt) != blob:                    # not byte-for-byte what an exporter writes
        raise BundleError("malformed", "bundle is not in canonical form")
    return {**d, **{"_" + k: v for k, v in dec.items()}}


def import_bundle(blob: bytes, *, store: fs.Store, trusted_keys: Mapping[str, str] | Iterable[str] | None,
                  checker: Callable[..., Any] | None = None, now: float | None = None,
                  validate_kw: Mapping[str, Any] | None = None, allow_new_version: bool = False,
                  password: str | None = None, max_age_days: float = MAX_AGE_DAYS,
                  _hub: "Mapping[str, Any] | None" = None) -> ImportResult:
    """Verify and store a bundle as a new DRAFT. Never raises; never executes bundle content.

    TEST / LIBRARY ENTRY: ``validate_kw`` and ``checker`` are caller-chosen here. Production code (REST, CLI, Workshop)
    must call ``import_bundle_for_hub`` instead, which hard-codes them (SA-F3 F-7).

    ``checker(source: str, permissions) -> Verdict`` (default ``staticcheck.check``) is ALWAYS run here.
    ``validate_kw`` are the ``manifest.validate`` inventory arguments (known_tools, deny_tools, shadow_names,
    egress_of); the default knows no tools (fail closed for any manifest that needs one). ``allow_new_version`` is
    the owner's explicit consent to add a version to an existing tool name."""
    try:
        return _import(blob, store, trusted_keys, checker, now, validate_kw, allow_new_version, password,
                       max_age_days, _hub)
    except BundleError as exc:
        return ImportResult(False, "refused", exc.code, str(exc), name=getattr(exc, "name", "") or "")
    except Exception as exc:  # noqa: BLE001 - import must never raise; an internal fault is a structured refusal
        return ImportResult(False, "refused", "internal_error", f"import failed safely ({type(exc).__name__})")


def _import(blob, store, trusted_keys, checker, now, validate_kw, allow_new_version, password,
            max_age_days, hub=None) -> ImportResult:
    if is_encrypted(blob):
        if password is None:
            raise BundleError("password_required", "this bundle is password-protected")
        blob = decrypt_bundle(bytes(blob), password)
    d = _parse(blob)
    ts = float(store.now() if now is None else now)

    pub = d["_pubkey"]
    fp = fingerprint_of(pub)
    if d["hub_id"] != fp:
        raise BundleError("malformed", "hub id does not match the signing key")
    if pub not in _key_set(trusted_keys):
        raise BundleError("untrusted_key", f"signed by {fp}, which is not one of your paired hubs")
    manifest_bytes, code, tests = d["_manifest"], d["_code"], d["_tests"]
    msg = signing_message(d["hash"], hashlib.sha256(manifest_bytes).hexdigest(), fp, d["exported_at"])
    try:
        Ed25519PublicKey.from_public_bytes(pub).verify(d["_sig"], msg)
    except (InvalidSignature, ValueError) as exc:
        raise BundleError("bad_signature", "the signature does not verify") from exc

    age = ts - d["exported_at"]
    if age > max_age_days * 86400:
        raise BundleError("expired", f"bundle is older than {max_age_days:g} days")
    if -age > FUTURE_SKEW_S:
        raise BundleError("future_dated", "bundle is dated in the future")

    try:
        mf.check_bundle_sizes(code, tests)
    except mf.ManifestError as exc:
        raise BundleError("bad_contents", str(exc)) from exc
    if mf.hash_parts(manifest_bytes, code, tests) != d["hash"]:
        raise BundleError("hash_mismatch", "the contents do not match the bundle hash")

    if is_tombstoned(store, d["hash"]):                    # F-7: a purged / retired / rejected hash never comes back
        raise BundleError("tombstoned", "this exact version was removed from this hub and cannot be imported again")
    existing = store.get_version(d["hash"])
    if existing is not None and existing.tier in ("retired", "rejected"):
        raise BundleError("tombstoned", "this exact version was retired or rejected here and cannot be imported again")
    if existing is not None:
        return ImportResult(True, "already_present", "already_present", "this exact version is already present",
                            name=existing.name, hash=existing.hash, tier=existing.tier, exporter=fp)

    when = _iso(ts)
    exported_iso = _iso(d["exported_at"])
    prov_text = f"imported from {fp} at {when} (exported {exported_iso})"
    kw = dict(validate_kw or {})
    kw.setdefault("known_tools", frozenset())
    versions: list = []
    try:
        raw = _loads(manifest_bytes)
        if isinstance(raw, dict) and isinstance(raw.get("name"), str):
            versions = store.versions(raw["name"])
        kw.setdefault("other_forged", store.tool_names())
        _nm = raw.get("name") if isinstance(raw, dict) else None
        kw.setdefault("other_titles", [vs[-1].manifest.title for n in store.tool_names() if n != _nm
                                       for vs in [store.versions(n)] if vs])
        parent = versions[-1].hash if versions else None
        prov = mf.Provenance(author="import", task_id=None, session_taint="private", proposal_id=None,
                             parent_hash=parent, imported_from=fp, created_at=when, exported_at=exported_iso,
                             imported_at=when)
        manifest = mf.validate(raw, provenance=prov, **kw)
    except mf.ManifestError as exc:
        raise BundleError("bad_manifest", str(exc)) from exc
    if mf.canonical_json(manifest) != manifest_bytes:
        raise BundleError("bad_manifest", "manifest is not in canonical form")
    _anti_rollback(store, manifest.name, d["exported_at"])
    if versions and not allow_new_version:
        raise BundleError("name_collision", f"a tool named '{manifest.name}' already exists; "
                                            "importing needs your explicit permission to add a new version",
                          name=manifest.name)

    if checker is None:
        from hub.forge import staticcheck
        checker = staticcheck.check
    try:
        verdict = checker(code.decode("utf-8"), manifest.permissions)
        accepted = bool(getattr(verdict, "accepted", False))
    except Exception as exc:  # noqa: BLE001 - a checker fault is a refusal, never an accept
        raise BundleError("static_check_failed", "the static checker could not vet the code") from exc
    if not accepted:
        errs = getattr(verdict, "errors", ()) or ()
        why = getattr(errs[0], "message", "") if errs else ""
        raise BundleError("static_check_failed", f"the static checker rejected the code: {why or 'rejected'}"[:300])

    warnings: list[str] = []
    if hub is not None:                                   # F-7 (design 6.10 step 3): the bundled tests run in the sandbox
        warnings.extend(_run_bundled_tests(hub.get("runner"), raw, code, tests))
    try:
        v = store.put_version(manifest, code, tests)      # always a DRAFT: the store never takes a tier
    except fs.StoreError as exc:
        raise BundleError("store_refused", str(exc)) from exc
    if v.hash != d["hash"]:
        raise BundleError("hash_mismatch", "stored hash differs from the bundle hash")
    return ImportResult(True, "imported", "ok", "imported as a draft for you to check", name=v.name, hash=v.hash,
                        tier=v.tier, exporter=fp, provenance=prov_text, warnings=tuple(warnings))


# ------------------------------------------------------------------------------------------------------------ F-7 helpers
def _tomb_table(store: fs.Store) -> None:
    store._db.execute("CREATE TABLE IF NOT EXISTS forge_tombstones (hash TEXT PRIMARY KEY, ts REAL NOT NULL, "
                      "why TEXT NOT NULL DEFAULT '')")


def tombstone(store: fs.Store, hash_: str, why: str = "") -> None:
    """Remember a removed hash forever (called by the store when it purges a draft, and by retire / reject)."""
    with store._lock:
        _tomb_table(store)
        store._db.execute("INSERT OR IGNORE INTO forge_tombstones(hash, ts, why) VALUES(?,?,?)",
                          (hash_, store.now(), why[:200]))


def is_tombstoned(store: fs.Store, hash_: str) -> bool:
    with store._lock:
        _tomb_table(store)
        if store._db.execute("SELECT 1 FROM forge_tombstones WHERE hash=?", (hash_,)).fetchone():
            return True
        return store._db.execute("SELECT 1 FROM forge_events WHERE hash=? AND kind='purged'", (hash_,)).fetchone() is not None


def _anti_rollback(store: fs.Store, name: str, exported_at: int) -> None:
    """Refuse a signed bundle that is OLDER than the version currently active here (a stale, weaker manifest must not
    look like an upgrade). Compared with the active version's own export time when it was imported, else with the
    time it was created here."""
    cur = store.active(name)
    if cur is None:
        return
    prev = None
    ex = getattr(cur.provenance, "exported_at", "") or ""
    if ex:
        try:
            prev = time.mktime(time.strptime(ex, "%Y-%m-%dT%H:%M:%SZ")) - time.timezone
        except ValueError:
            prev = None
    if prev is None:
        prev = float(cur.created_at)
    if exported_at < int(prev):
        raise BundleError("older_than_current", "this bundle is older than the version you already use; "
                          "importing it would be a downgrade")


class SandboxTestRunner:
    """Adapts ``sandbox_runner.run_forged`` to ``testing.SandboxLike`` so the bundled tests run in the real sandbox."""

    def run_forged(self, code: str, entry_args: dict, *, limits: dict, bridge: Any):
        from hub.forge import sandbox_runner as sr
        from hub.forge import testing as ft
        res = sr.run_forged(code, entry_args.get("args", {}), limits=sr.SandboxLimits.from_manifest(limits), bridge=bridge,
                            seed=int(entry_args.get("seed", 0)), now=str(entry_args.get("now", "")))
        return ft.SandboxOutcome(ok=bool(res.ok), value=res.value, error=str(res.error or "")[:200],
                                 exit_reason=str(res.status), calls_made=int(res.calls), wall_ms=float(res.wall_s) * 1000)


def default_test_runner():
    """The real sandbox runner, or None when it cannot be loaded here."""
    try:
        from hub.forge import sandbox_runner  # noqa: F401
        return SandboxTestRunner()
    except Exception:  # noqa: BLE001 - unavailable: the import stays a draft that cannot be promoted without a report
        return None


def _run_bundled_tests(runner: Any, raw: Any, code: bytes, tests: bytes) -> list[str]:
    """Run the stored TESTS through ``testing.evaluate``. A failing report refuses the import; no runner = a warning (the
    draft cannot reach quarantine without a passing report anyway: the lifecycle demands it)."""
    if runner is None:
        return ["the bundled tests were not run (no sandbox runner here); this draft cannot be promoted without a "
                "passing test report"]
    from hub.forge import testing
    try:
        report = testing.evaluate(raw if isinstance(raw, dict) else {}, code, tests, runner)
    except Exception as exc:  # noqa: BLE001 - a fault in the evaluator is a refusal, never an accept
        raise BundleError("tests_failed", "the bundled tests could not be run") from exc
    if not report.passed:
        why = report.reasons[0] if report.reasons else "unknown"
        raise BundleError("tests_failed", f"the bundled tests do not pass here: {why}"[:300])
    return [] if report.quality_ok else ["the bundled tests pass but are not trustworthy: "
                                          + (report.reasons[0] if report.reasons else "unknown")[:200]]


def import_bundle_for_hub(blob: bytes, *, store: fs.Store, trusted_keys_provider: Callable[[], Any],
                          now: float | None = None, password: str | None = None, allow_new_version: bool = False,
                          runner: Any = "default") -> ImportResult:
    """THE production import (REST, CLI, Workshop). Nothing security relevant is caller-chosen:

    * trusted keys come from ``trusted_keys_provider()`` (the hub's paired-hub key store), never from the request;
    * ``known_tools`` / ``shadow_names`` are the live registry, ``deny_tools`` is derived from the SAME deny logic as the
      broker (every registry tool that is not on ``FORGE_HOP_ALLOWED``), ``egress_of`` is the real egress table;
    * ``checker`` is always the current static checker;
    * the stored TESTS run in the sandbox (``runner``; "default" = the real one, None = unavailable: the import then
      stays a draft that cannot be promoted without a passing report);
    * an older bundle of an existing tool and a purged / retired hash are refused.
    ``allow_new_version`` must come from an explicit on-screen owner confirmation."""
    try:
        keys = trusted_keys_provider()
    except Exception:  # noqa: BLE001 - no key store: nothing is trusted
        keys = {}
    try:
        from hub.connectors import egress
        from hub.forge import broker
        names = broker.registry_tool_names()
        kw = {"known_tools": names, "shadow_names": tuple(sorted(names)),
              "deny_tools": frozenset(t for t in names if broker.deny_reason(t) is not None),
              "egress_of": egress.egress_class}
    except Exception:  # noqa: BLE001 - cannot build the inventory: refuse rather than import with a weaker check
        return ImportResult(False, "refused", "inventory_unavailable", "this hub could not check the bundle's tools")
    run = default_test_runner() if runner == "default" else runner
    return import_bundle(blob, store=store, trusted_keys=keys, checker=None, now=now, validate_kw=kw,
                         allow_new_version=allow_new_version, password=password, _hub={"runner": run})
