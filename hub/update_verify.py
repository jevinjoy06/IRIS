"""Update verification: decide whether a downloaded update may be applied. Pure checks, no network, no execution.

Trust model: the hub ships with a short list of PINNED Ed25519 release public keys (``TRUSTED_KEYS``; a release key is
rotated by shipping a build that trusts both, then dropping the old one; ``REVOKED`` lists key ids refused outright).
An update arrives as a signed manifest (the exact bytes served, plus a detached signature) naming artifacts by SHA-256.
Order of checks, any failure refuses and nothing is staged:

1. signature over ``iris-update-v1\\n`` + the raw manifest bytes (not a re-serialisation), by a trusted, non-revoked key;
2. strict parse: bounded size, known schema, only fields we read are read -- metadata is DATA: no field is ever run,
   evaluated, templated or used as a path, command or interpreter argument (unknown fields such as ``run`` / ``script``
   are ignored, and the tests pin that);
3. channel matches, not expired (a replayed old manifest cannot freeze a machine on a vulnerable build);
4. DOWNGRADE PROTECTION: the version must be strictly newer than both the running version and the highest version this
   machine has ever verified (``update_state.json``), so a validly signed OLD manifest cannot roll a patched hub back.
   Going back is an owner action (previous installer / LKG rollback), never something update metadata can request;
5. ``min_from`` (a build older than this must update through an intermediate release);
6. artifact name is a bare file name, URL is https on an allow-listed host, size is bounded;
7. after download: the file is copied into a private staging directory FIRST and the SHA-256 and size are computed on
   that copy (no time-of-check/time-of-use gap), compared in constant time.

``prepare_update`` then takes the pre-update database backup (a failed backup blocks the update); the supervisor calls
``record_applied`` once the apply succeeded, so a failed apply can be retried with the same version. Applying (stopping the hub, swapping files) belongs to the supervisor and is not done here.
"""
from __future__ import annotations

import base64
import contextlib
import hashlib
import hmac
import json
import os
import re
import secrets
import shutil
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from hub import paths, version

PREFIX = b"iris-update-v1\n"
SCHEMA = 1
MAX_MANIFEST = 64 * 1024
MAX_ARTIFACT = 2 * 1024 ** 3
MAX_ARTIFACTS = 8
TRUSTED_KEYS: dict[str, str] = {}     # key id -> base64url Ed25519 public key; filled at release time (owner decision)
REVOKED: set[str] = set()
ALLOWED_HOSTS = ("github.com", "objects.githubusercontent.com", "release-assets.githubusercontent.com")
_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$")
_RESERVED = re.compile(r"^(con|prn|aux|nul|com[0-9]|lpt[0-9])(\.|$)", re.I)   # Windows device names
_SHA = re.compile(r"^[0-9a-f]{64}$")
_VER = re.compile(r"^\d{1,4}\.\d{1,4}\.\d{1,4}(?:-[A-Za-z0-9.]{1,20})?$")
STATE = "update_state.json"


class UpdateRefused(Exception):
    """The update must not be applied. The message is owner-safe (no key material)."""


@dataclass(frozen=True)
class Artifact:
    name: str
    sha256: str
    size: int
    url: str


@dataclass(frozen=True)
class Verified:
    version: str
    channel: str
    artifacts: tuple[Artifact, ...]
    schema_user_version: int | None
    key_id: str
    content_sha: str = ""      # SHA-256 over version/channel/artifacts: binds a retry to the SAME verified release


def _unb64(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def _verify_signature(raw: bytes, sig_b64: str, trusted: dict[str, str], revoked: set[str]) -> str:
    try:
        sig = _unb64(sig_b64.strip())
    except (ValueError, TypeError, AttributeError) as exc:
        raise UpdateRefused("the update signature is malformed") from exc
    for kid, pub in trusted.items():
        if kid in revoked:
            continue
        try:
            Ed25519PublicKey.from_public_bytes(_unb64(pub)).verify(sig, PREFIX + raw)
            return kid
        except (InvalidSignature, ValueError):
            continue
    raise UpdateRefused("the update is not signed by a trusted IRIS release key")


def _state_path(data: Path | None) -> Path:
    return (data or paths.data_dir()) / "runtime" / STATE


def highest_seen(data: Path | None = None) -> str:
    try:
        v = json.loads(_state_path(data).read_text(encoding="utf-8")).get("highest")
        return v if isinstance(v, str) and _VER.match(v) else "0.0.0"
    except (OSError, ValueError, AttributeError):
        return "0.0.0"


def _read_state(data: Path | None) -> dict:
    try:
        d = json.loads(_state_path(data).read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def _write_state(data: Path | None, state: dict) -> None:
    """Atomic, exclusive write: a uniquely named temp file created O_EXCL (never follows a pre-planted link), owner-only
    where the platform supports it, fsynced, then swapped in. A symlinked state file is refused."""
    sp = _state_path(data)
    sp.parent.mkdir(parents=True, exist_ok=True)
    if sp.is_symlink():
        raise OSError(f"refusing to write through a symlink: {sp.name}")
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    tmp = sp.with_name(f".{sp.name}.{os.getpid()}.{secrets.token_hex(8)}.tmp")
    fd = os.open(tmp, flags, 0o600)
    try:
        with os.fdopen(fd, "wb") as f:   # flush to disk before the atomic swap: a crash leaves old or new, never half
            f.write(json.dumps(state).encode("utf-8"))
            f.flush()
            os.fsync(f.fileno())
        paths.restrict_to_owner(tmp)
        os.replace(tmp, sp)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    if sys.platform != "win32":
        try:
            dfd = os.open(sp.parent, os.O_RDONLY)
            try:
                os.fsync(dfd)
            finally:
                os.close(dfd)
        except OSError:
            pass   # directory fsync is best effort; the file itself is already durable


LOCK_TIMEOUT_S = 10.0


@contextlib.contextmanager
def _locked(data: Path | None):
    """Exclusive advisory lock (``update_state.json.lock``; fcntl / msvcrt) around a read-modify-write of the state."""
    sp = _state_path(data)
    sp.parent.mkdir(parents=True, exist_ok=True)
    lp = sp.with_name(sp.name + ".lock")
    if lp.is_symlink():
        raise OSError(f"refusing to lock through a symlink: {lp.name}")
    fd = os.open(lp, os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0), 0o600)
    deadline = time.monotonic() + LOCK_TIMEOUT_S
    try:
        while True:
            try:
                if sys.platform == "win32":
                    import msvcrt
                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                if time.monotonic() > deadline:
                    raise TimeoutError("update state is locked by another process") from None
                time.sleep(0.05)
        try:
            yield
        finally:
            try:
                if sys.platform == "win32":
                    import msvcrt
                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass   # closing the descriptor releases the lock anyway
    finally:
        os.close(fd)


def _content_sha(new: str, chan: str, arts: list[Artifact]) -> str:
    body = json.dumps([new, chan, sorted([a.name, a.sha256, a.size, a.url] for a in arts)], separators=(",", ":"))
    return hashlib.sha256(body.encode()).hexdigest()


def _attempt(data: Path | None) -> tuple[str, str] | None:
    a = _read_state(data).get("attempt")
    if isinstance(a, dict) and isinstance(a.get("version"), str) and _VER.match(a["version"])             and isinstance(a.get("sha"), str):
        return a["version"], a["sha"]
    return None


def verify_manifest(raw: bytes, signature: str, *, current: str | None = None, channel: str = "stable",
                    data: Path | None = None, now: float | None = None,
                    trusted: dict[str, str] | None = None, revoked: set[str] | None = None,
                    allowed_hosts: tuple[str, ...] = ALLOWED_HOSTS) -> Verified:
    if not isinstance(raw, (bytes, bytearray)) or len(raw) > MAX_MANIFEST:
        raise UpdateRefused("the update manifest is missing or too large")
    kid = _verify_signature(bytes(raw), signature, TRUSTED_KEYS if trusted is None else trusted,
                            REVOKED if revoked is None else revoked)
    try:
        m = json.loads(raw)
    except ValueError as exc:
        raise UpdateRefused("the update manifest is not valid JSON") from exc
    if not isinstance(m, dict) or m.get("schema") != SCHEMA:
        raise UpdateRefused("the update manifest format is not supported")
    new, chan = m.get("version"), m.get("channel")
    if not isinstance(new, str) or not _VER.match(new):
        raise UpdateRefused("the update has no valid version")
    if chan != channel:
        raise UpdateRefused("the update is for a different release channel")
    exp = m.get("expires")
    if not isinstance(exp, (int, float)) or isinstance(exp, bool) or (time.time() if now is None else now) > exp:
        raise UpdateRefused("the update manifest has expired; check again for a fresh one")
    cur = current or version.get_version()
    floor = max(version.parse(cur), version.parse(highest_seen(data)))
    att = _attempt(data)
    if version.parse(new) <= floor:
        raise UpdateRefused(f"refusing {new}: it is not newer than {cur} (downgrade protection)")
    # A failed apply may be retried, but only with the release that was being applied (same verified content), and
    # never with anything older than it: otherwise a failed apply would reopen every version between running and tried.
    if att and version.parse(new) < version.parse(att[0]):
        raise UpdateRefused(f"refusing {new}: an update to {att[0]} was already started (downgrade protection)")
    min_from = m.get("min_from")
    if min_from is not None and (not isinstance(min_from, str) or not _VER.match(min_from)):
        raise UpdateRefused("the update has an invalid min_from")
    if min_from and version.parse(cur) < version.parse(min_from):
        raise UpdateRefused(f"this build ({cur}) must first update to {min_from}")
    items = m.get("artifacts")
    if not isinstance(items, list) or not 1 <= len(items) <= MAX_ARTIFACTS:
        raise UpdateRefused("the update lists no usable artifacts")
    arts: list[Artifact] = []
    for it in items:
        if not isinstance(it, dict):
            raise UpdateRefused("the update has a malformed artifact entry")
        name, sha, size, url = it.get("name"), it.get("sha256"), it.get("size"), it.get("url")
        if not isinstance(name, str) or not _NAME.match(name) or ".." in name or name.endswith(".") \
                or _RESERVED.match(name):
            raise UpdateRefused("the update has an unsafe artifact name")
        if not isinstance(sha, str) or not _SHA.match(sha):
            raise UpdateRefused("the update has an invalid checksum")
        if not isinstance(size, int) or isinstance(size, bool) or not 0 < size <= MAX_ARTIFACT:
            raise UpdateRefused("the update has an invalid size")
        try:
            sp = urlsplit(url) if isinstance(url, str) else None
            port = sp.port if sp else None    # raises ValueError on a malformed port
        except ValueError:
            sp, port = None, None
        if (not sp or sp.scheme != "https" or sp.username or sp.password or port not in (None, 443)
                or (sp.hostname or "").lower() not in allowed_hosts):
            raise UpdateRefused("the update points at a download location IRIS does not trust")
        arts.append(Artifact(name, sha, size, url))
    if len({a.name for a in arts}) != len(arts):
        raise UpdateRefused("the update lists the same file twice")
    suv = m.get("schema_user_version")
    if suv is not None and (not isinstance(suv, int) or isinstance(suv, bool) or suv < 0):
        raise UpdateRefused("the update has an invalid schema version")
    csha = _content_sha(new, chan, arts)
    if att and new == att[0] and not hmac.compare_digest(csha, att[1]):
        raise UpdateRefused(f"refusing this {new}: it differs from the {new} update that was already started")
    return Verified(new, chan, tuple(arts), suv, kid, csha)


def stage_artifact(downloaded: Path, art: Artifact, staging: Path) -> Path:
    """Copy ``downloaded`` into ``staging`` under the verified name and check hash + size ON THE COPY."""
    staging.mkdir(parents=True, exist_ok=True)
    paths.restrict_to_owner(staging)   # nobody else may swap the file between this check and the apply step
    dest = staging / art.name
    if dest.resolve().parent != staging.resolve():
        raise UpdateRefused("the update has an unsafe artifact name")
    h, total = hashlib.sha256(), 0
    try:
        with open(downloaded, "rb") as src, open(dest, "wb") as out:
            for chunk in iter(lambda: src.read(1 << 20), b""):
                total += len(chunk)
                if total > art.size:
                    break
                h.update(chunk)
                out.write(chunk)
    except OSError as exc:
        dest.unlink(missing_ok=True)
        raise UpdateRefused(f"could not stage the download ({exc.strerror or exc})") from exc
    if total != art.size or not hmac.compare_digest(h.hexdigest(), art.sha256):
        dest.unlink(missing_ok=True)
        raise UpdateRefused(f"{art.name} does not match its signed checksum; the download was discarded")
    return dest


def prepare_update(v: Verified, data: Path | None = None, db: Path | None = None) -> dict:
    """Take the pre-update backup (failure blocks the update). Does NOT raise the applied floor: a failed apply must be
    retryable. It does record WHICH release is being applied (version + content hash): the retry must be that same
    release and nothing older. The supervisor calls ``record_applied`` after the apply succeeded."""
    from hub import backup
    db = db or paths.db_path()
    snap = None
    if db.is_file():
        try:
            snap = backup.pre_migration_snapshot(db, (data or paths.data_dir()) / "backups")
        except Exception as exc:  # noqa: BLE001
            raise UpdateRefused(f"could not back up your data first ({exc}); the update was not started") from exc
    with _locked(data):
        st = _read_state(data)
        st["attempt"] = {"version": v.version, "sha": v.content_sha}
        _write_state(data, st)
    return {"version": v.version, "backup": str(snap) if snap else None}


def _older_than_known(st: dict, ver: str) -> bool:
    """True when ``ver`` is older than the floor or than the version of the last recorded outcome: such a record is
    late or replayed and must not overwrite ``last``."""
    hi = st.get("highest")
    known = [version.parse(hi)] if isinstance(hi, str) and _VER.match(hi) else []
    last = st.get("last")
    if isinstance(last, dict) and isinstance(last.get("version"), str) and _VER.match(last["version"]):
        known.append(version.parse(last["version"]))
    return bool(known) and version.parse(ver) < max(known)


def _attempt_version(st: dict) -> str | None:
    a = st.get("attempt")
    if isinstance(a, dict) and isinstance(a.get("version"), str) and _VER.match(a["version"]):
        return a["version"]
    return None


def record_applied(v: Verified, data: Path | None = None) -> None:
    """Raise the downgrade/replay floor, only after the new version is in place. Idempotent (recording the same
    version again changes nothing, the original time is kept) and monotonic (the floor never goes down). A late or
    replayed record for an OLDER version neither clears an in-flight attempt for a higher version nor overwrites
    ``last``; the attempt is cleared only when its version is <= the applied one."""
    with _locked(data):
        st = _read_state(data)
        old_high = st.get("highest") if isinstance(st.get("highest"), str) and _VER.match(st["highest"]) else "0.0.0"
        stale = _older_than_known(st, v.version)
        att_v = _attempt_version(st)
        clear_attempt = "attempt" in st and (att_v is None or version.parse(att_v) <= version.parse(v.version))
        last = st.get("last") if isinstance(st.get("last"), dict) else {}
        if (not stale and last.get("version") == v.version and last.get("result") == "applied"
                and not clear_attempt and version.parse(old_high) >= version.parse(v.version)):
            return
        now = time.time()
        if version.parse(v.version) > version.parse(old_high):
            st["highest"], st["at"] = v.version, now
        else:
            st["highest"] = old_high
            st.setdefault("at", now)
        if clear_attempt:
            st.pop("attempt", None)
        if not stale:
            st["last"] = {"version": v.version, "at": now, "result": "applied"}
        _write_state(data, st)


def record_failed(v: Verified, reason: str = "", data: Path | None = None) -> None:
    """Record a failed apply. The floor is NOT raised. The in-flight attempt becomes the NEWER of the existing one and
    this version (so nothing older is reopened and a newer in-flight attempt is never replaced); a late failure for an
    older version does not overwrite ``last``. ``reason`` is a short owner-safe string (truncated)."""
    with _locked(data):
        st = _read_state(data)
        att_v = _attempt_version(st)
        if att_v is None or version.parse(v.version) > version.parse(att_v):
            st["attempt"] = {"version": v.version, "sha": v.content_sha}
        if not _older_than_known(st, v.version):
            st["last"] = {"version": v.version, "at": time.time(), "result": "failed", "reason": str(reason)[:200]}
        _write_state(data, st)


def last_result(data: Path | None = None) -> dict | None:
    """The last apply outcome ``{version, at, result, [reason]}``, or None. Malformed state reads as None."""
    last = _read_state(data).get("last")
    if isinstance(last, dict) and isinstance(last.get("version"), str) and last.get("result") in ("applied", "failed"):
        return last
    return None


def apply_update(v: Verified, apply, data: Path | None = None, db: Path | None = None) -> dict:
    """Supervisor entry: prepare (backup + attempt), run ``apply(v)`` (the caller's stop/swap/start; raises or returns
    False on failure), then record the outcome. Success -> ``record_applied``; any failure -> ``record_failed`` and the
    original error is re-raised. A crash between apply and the record leaves the attempt in place, so the same release
    is retryable and nothing older is."""
    info = prepare_update(v, data=data, db=db)
    try:
        ok = apply(v)
    except Exception as exc:  # noqa: BLE001 - recorded, then re-raised
        record_failed(v, f"{type(exc).__name__}: {exc}", data=data)
        raise
    if ok is False:
        record_failed(v, "apply reported failure", data=data)
        raise UpdateRefused(f"applying {v.version} failed; it was recorded and can be retried")
    record_applied(v, data=data)
    return {**info, "result": "applied"}


def cleanup(staging: Path) -> None:
    shutil.rmtree(staging, ignore_errors=True)
