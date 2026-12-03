"""SecretStore: where connector credentials live. API: get/set/delete(connector_id, key).

Backends, best first:
  1. Windows Credential Manager (ctypes CredWrite/CredRead; DPAPI-protected, per user). Values above the
     ~2.5 KB blob limit transparently go to backend 2.
  2. DPAPI-encrypted files (CryptProtectData, user scope + app entropy) under hub/secrets/ with an owner-only
     ACL (icacls on Windows, chmod 600 elsewhere).
  3. Non-Windows: ``keyring`` when installed, otherwise a 0600 file (doctor warns).
Secrets are never logged, never returned by REST, never put in exceptions. Every stored value (and each string
leaf of a JSON value) is registered with hub.logs so redaction masks it everywhere.

Under pytest the default backend is in-memory, so no test can touch the real credential store.

A plaintext credential file is retired only in favour of a persistent destination (``is_persistent``): one that
declares ``persistent = True``, on a hub that is not isolated. ``retire_plaintext`` is the only writer over such a
file and refuses anything else, so a memory, scratch or undeclared store can never leave the user without it.
"""
from __future__ import annotations

import base64
import json
import logging
import os
import re
import sys
import threading
from pathlib import Path
from typing import Protocol

log = logging.getLogger("iris.connectors.secrets")

_PART = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
_ENTROPY = b"iris-connectors-v1"
CRED_BLOB_MAX = 2400          # Credential Manager allows 2560 bytes; stay clear of it (UTF-16 not used: bytes)
_lock = threading.RLock()


class SecretError(Exception):
    """Storage problem. The message never contains a secret value."""


def namespace() -> str:
    """Credential namespace of this runtime: ``iris`` (production and dev: the one real store) or
    ``iris-staging``. Disjoint by construction, so a staging hub can never read or overwrite a production
    credential (Credential Manager target, keyring service, memory key and file directory all carry it)."""
    from hub import paths
    return "iris-staging" if paths.is_staging() else "iris"


def _check(connector_id: str, key: str) -> None:
    if not isinstance(connector_id, str) or not _PART.match(connector_id):
        raise SecretError("invalid connector id")
    if not isinstance(key, str) or not _PART.match(key):
        raise SecretError("invalid secret key")


class Backend(Protocol):
    name: str
    persistent: bool      # values outlive this process; otherwise (or undeclared) no plaintext file is retired
    def get(self, connector_id: str, key: str) -> str | None: ...
    def set(self, connector_id: str, key: str, value: str) -> None: ...
    def delete(self, connector_id: str, key: str) -> bool: ...


# --------------------------------------------------------------------------- memory (tests)
class MemoryBackend:
    name = "memory"
    persistent = False

    def __init__(self) -> None:
        self.data: dict[tuple[str, str, str], str] = {}

    def get(self, connector_id, key):
        return self.data.get((namespace(), connector_id, key))

    def set(self, connector_id, key, value):
        self.data[(namespace(), connector_id, key)] = value

    def delete(self, connector_id, key):
        return self.data.pop((namespace(), connector_id, key), None) is not None


# --------------------------------------------------------------------------- DPAPI + files
def _dpapi(data: bytes, protect: bool) -> bytes:
    import ctypes
    from ctypes import wintypes

    class BLOB(ctypes.Structure):
        _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]

    def mk(b: bytes) -> BLOB:
        buf = ctypes.create_string_buffer(b, len(b))
        return BLOB(len(b), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char))), buf

    crypt32, kernel32 = ctypes.windll.crypt32, ctypes.windll.kernel32
    inb, keep1 = mk(data)
    ent, keep2 = mk(_ENTROPY)
    out = BLOB()
    fn = crypt32.CryptProtectData if protect else crypt32.CryptUnprotectData
    ok = (fn(ctypes.byref(inb), None, ctypes.byref(ent), None, None, 0, ctypes.byref(out)) if protect
          else fn(ctypes.byref(inb), None, ctypes.byref(ent), None, None, 0, ctypes.byref(out)))
    if not ok:
        raise SecretError("DPAPI operation failed")
    try:
        return ctypes.string_at(out.pbData, out.cbData)
    finally:
        kernel32.LocalFree(out.pbData)
        del keep1, keep2


def default_dir() -> Path:
    env = os.environ.get("IRIS_SECRETS_DIR")
    if env:
        return Path(env)
    leaf = "secrets" if namespace() == "iris" else "secrets-staging"
    return Path(__file__).resolve().parent.parent / leaf


def _lock_down(path: Path, *, is_dir: bool) -> None:
    """Owner-only ACL. Best effort but loud in the log (without paths of secrets: these are our own files)."""
    try:
        if sys.platform == "win32":
            import getpass
            import subprocess
            from hub.tools.safe_env import build_minimal_env
            user = os.environ.get("USERNAME") or getpass.getuser()
            perm = "(OI)(CI)F" if is_dir else "F"
            subprocess.run(["icacls", str(path), "/inheritance:r", "/grant:r", f"{user}:{perm}"],
                           capture_output=True, timeout=15, check=True, env=build_minimal_env())
        else:
            os.chmod(path, 0o700 if is_dir else 0o600)
    except Exception as e:  # noqa: BLE001
        log.warning("could not restrict permissions on %s: %s", path.name, type(e).__name__)


class FileBackend:
    """One file per secret. DPAPI-encrypted on Windows; elsewhere a 0600 file (plaintext, doctor WARNs)."""
    name = "dpapi-file"
    persistent = True

    def __init__(self, directory: Path | None = None):
        self.dir = Path(directory) if directory else default_dir()
        if sys.platform != "win32":
            self.name = "file-0600"

    def _path(self, connector_id: str, key: str) -> Path:
        return self.dir / f"{connector_id}__{key}.sec"

    def _ensure_dir(self) -> None:
        if not self.dir.exists():
            self.dir.mkdir(parents=True, exist_ok=True)
            _lock_down(self.dir, is_dir=True)

    def get(self, connector_id, key):
        p = self._path(connector_id, key)
        try:
            raw = p.read_bytes()
        except FileNotFoundError:
            return None
        except OSError as e:
            raise SecretError(f"cannot read secret file ({type(e).__name__})") from e
        try:
            if sys.platform == "win32":
                raw = _dpapi(base64.b64decode(raw), protect=False)
            return raw.decode("utf-8")
        except (SecretError, ValueError) as e:
            raise SecretError("secret file is unreadable (different user or corrupted)") from e

    def set(self, connector_id, key, value):
        self._ensure_dir()
        p = self._path(connector_id, key)
        data = value.encode("utf-8")
        if sys.platform == "win32":
            data = base64.b64encode(_dpapi(data, protect=True))
        tmp = p.with_suffix(".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        os.replace(tmp, p)
        if sys.platform == "win32":
            _lock_down(p, is_dir=False)

    def delete(self, connector_id, key):
        try:
            self._path(connector_id, key).unlink()
            return True
        except FileNotFoundError:
            return False


# --------------------------------------------------------------------------- Windows Credential Manager
class CredManBackend:
    name = "windows-credential-manager"
    persistent = True

    def __init__(self, fallback: FileBackend | None = None):
        self.fallback = fallback or FileBackend()

    @staticmethod
    def _target(connector_id: str, key: str) -> str:
        return f"{namespace()}/{connector_id}/{key}"

    def _structs(self):
        import ctypes
        from ctypes import wintypes

        class FILETIME(ctypes.Structure):
            _fields_ = [("lo", wintypes.DWORD), ("hi", wintypes.DWORD)]

        class CREDENTIAL(ctypes.Structure):
            _fields_ = [("Flags", wintypes.DWORD), ("Type", wintypes.DWORD), ("TargetName", wintypes.LPWSTR),
                        ("Comment", wintypes.LPWSTR), ("LastWritten", FILETIME),
                        ("CredentialBlobSize", wintypes.DWORD), ("CredentialBlob", ctypes.POINTER(ctypes.c_ubyte)),
                        ("Persist", wintypes.DWORD), ("AttributeCount", wintypes.DWORD),
                        ("Attributes", ctypes.c_void_p), ("TargetAlias", wintypes.LPWSTR),
                        ("UserName", wintypes.LPWSTR)]
        return CREDENTIAL

    def get(self, connector_id, key):
        import ctypes
        CRED = self._structs()
        pcred = ctypes.POINTER(CRED)()
        adv = ctypes.windll.advapi32
        if adv.CredReadW(self._target(connector_id, key), 1, 0, ctypes.byref(pcred)):
            try:
                c = pcred.contents
                return ctypes.string_at(c.CredentialBlob, c.CredentialBlobSize).decode("utf-8")
            finally:
                adv.CredFree(pcred)
        return self.fallback.get(connector_id, key)       # oversize values live in the DPAPI file

    def set(self, connector_id, key, value):
        import ctypes
        data = value.encode("utf-8")
        if len(data) > CRED_BLOB_MAX:
            self.fallback.set(connector_id, key, value)      # the new copy exists before the old one goes
            self._delete_cred(connector_id, key)
            return
        CRED = self._structs()
        buf = ctypes.create_string_buffer(data, len(data))
        cred = CRED()
        cred.Type = 1                       # CRED_TYPE_GENERIC
        cred.TargetName = self._target(connector_id, key)
        cred.UserName = "iris"
        cred.CredentialBlobSize = len(data)
        cred.CredentialBlob = ctypes.cast(buf, ctypes.POINTER(ctypes.c_ubyte))
        cred.Persist = 2                    # CRED_PERSIST_LOCAL_MACHINE (this user, this machine)
        if not ctypes.windll.advapi32.CredWriteW(ctypes.byref(cred), 0):
            raise SecretError("Credential Manager write failed")
        self.fallback.delete(connector_id, key)

    def _delete_cred(self, connector_id, key) -> bool:
        import ctypes
        return bool(ctypes.windll.advapi32.CredDeleteW(self._target(connector_id, key), 1, 0))

    def delete(self, connector_id, key):
        a = self._delete_cred(connector_id, key)
        b = self.fallback.delete(connector_id, key)
        return a or b


class KeyringBackend:
    name = "keyring"
    persistent = True

    def __init__(self) -> None:
        import keyring
        self.kr = keyring

    def get(self, connector_id, key):
        return self.kr.get_password(f"{namespace()}/{connector_id}", key)

    def set(self, connector_id, key, value):
        self.kr.set_password(f"{namespace()}/{connector_id}", key, value)

    def delete(self, connector_id, key):
        try:
            self.kr.delete_password(f"{namespace()}/{connector_id}", key)
            return True
        except Exception:  # noqa: BLE001 - PasswordDeleteError when absent
            return False


# --------------------------------------------------------------------------- store
_backend: Backend | None = None
_values: set[str] = set()        # every secret string we have seen this process (for redaction)


def _default_backend() -> Backend:
    forced = os.environ.get("IRIS_SECRETS_BACKEND", "").lower()
    if forced == "memory" or (not forced and "PYTEST_CURRENT_TEST" in os.environ):
        return MemoryBackend()
    if forced == "file":
        return FileBackend()
    if sys.platform == "win32":
        return CredManBackend()
    try:
        return KeyringBackend()
    except Exception:  # noqa: BLE001 - keyring not installed / no agent
        return FileBackend()


def backend() -> Backend:
    global _backend
    with _lock:
        if _backend is None:
            _backend = _default_backend()
        return _backend


def set_backend(b: Backend | None) -> None:
    """Swap the backend (tests, doctor). ``None`` resets to the default."""
    global _backend
    with _lock:
        _backend = b


def _leaves(value: str) -> list[str]:
    out = [value]
    try:
        obj = json.loads(value)
    except ValueError:
        return out

    def walk(o):
        if isinstance(o, str):
            if len(o) >= 8:
                out.append(o)
        elif isinstance(o, dict):
            for v in o.values():
                walk(v)
        elif isinstance(o, list):
            for v in o:
                walk(v)
    walk(obj)
    return out


def _register(value: str | None) -> None:
    if not value:
        return
    with _lock:
        for v in _leaves(value):
            if len(v) >= 8:
                _values.add(v)


def redaction_values() -> list[str]:
    """Every stored secret seen so far, longest first (hub.logs masks these in all sinks)."""
    with _lock:
        return sorted(_values, key=len, reverse=True)


def get(connector_id: str, key: str) -> str | None:
    _check(connector_id, key)
    with _lock:
        val = backend().get(connector_id, key)
    _register(val)
    return val


def set(connector_id: str, key: str, value: str) -> None:  # noqa: A001 - public API name
    _check(connector_id, key)
    if not isinstance(value, str) or not value:
        raise SecretError("secret value must be a non-empty string")
    _register(value)                         # register BEFORE storing: a failure path must not leak it
    with _lock:
        backend().set(connector_id, key, value)


def delete(connector_id: str, key: str) -> bool:
    _check(connector_id, key)
    with _lock:
        return backend().delete(connector_id, key)


def has(connector_id: str, key: str) -> bool:
    return get(connector_id, key) is not None


def get_json(connector_id: str, key: str) -> dict | None:
    raw = get(connector_id, key)
    if raw is None:
        return None
    try:
        obj = json.loads(raw)
    except ValueError:
        return None
    return obj if isinstance(obj, dict) else None


def set_json(connector_id: str, key: str, obj: dict) -> None:
    set(connector_id, key, json.dumps(obj, separators=(",", ":")))


def preload(connector_id: str, keys) -> None:
    """Read the named secrets once so their values are registered for redaction (called at hub start)."""
    for k in keys:
        try:
            get(connector_id, k)
        except SecretError as e:
            log.warning("secret %s/%s unreadable: %s", connector_id, k, e)


# --------------------------------------------------------------------------- legacy plaintext migration
def is_persistent(destination: object | None = None) -> bool:
    """May a plaintext credential be retired in favour of ``destination`` (default: the backend in use)? Fails closed:
    only a store that declares ``persistent = True``, and never on an isolated hub (its store is scratch, while a
    legacy file can sit outside its folders and belong to the real hub)."""
    from hub import paths
    dest = backend() if destination is None else destination
    return getattr(dest, "persistent", False) is True and not paths.is_isolated()


def retire_plaintext(legacy_path: Path | str, stub: dict, destination: object) -> None:
    """Overwrite a plaintext credential file with ``stub``. The ONLY code that does so; call it after the value was
    read back from ``destination``. Raises SecretError, leaving the file alone, if that store is not persistent."""
    if destination is None or not is_persistent(destination):
        raise SecretError("the destination store is not persistent; plaintext kept")
    Path(legacy_path).write_text(json.dumps(stub), encoding="utf-8")


def _same_credential(stored: str, text: str) -> bool:
    """The store holds what the file holds: the same text, the same JSON, or the same refresh token."""
    if stored == text:
        return True
    try:
        a, b = json.loads(stored), json.loads(text)
    except ValueError:
        return False
    if a == b:
        return True
    if not (isinstance(a, dict) and isinstance(b, dict)):
        return False
    token = b.get("refresh_token")
    return bool(token) and a.get("refresh_token") == token


def migrate_plaintext(connector_id: str, key: str, legacy_path: Path | str) -> str:
    """Move a plaintext secret file into the store. Returns 'migrated', 'already' (store had it, plaintext
    file removed), 'none' (nothing to do), 'kept' (file untouched and nothing stored: the store is not
    persistent, or it holds a different credential) or 'failed' (plaintext kept).

    Sequence: write to the store, read it back and compare, and only then replace the plaintext file with a
    stub that records where the secret went (the backup note; it holds no secret). Never raises; never logs
    the content."""
    path = Path(legacy_path)
    try:
        if not path.is_file():
            return "none"
        text = path.read_text(encoding="utf-8")
        if not text.strip():
            return "none"
        if text.lstrip().startswith("{") and '"migrated_to_secret_store"' in text:
            return "none"                                   # already a stub
        with _lock:                                         # one backend from the check to the overwrite
            destination = backend()
            if not is_persistent(destination):
                return "kept"
            existing = get(connector_id, key)
            if existing is None:
                set(connector_id, key, text)
                if get(connector_id, key) != text:
                    log.warning("secret migration for %s could not be verified; plaintext kept", connector_id)
                    delete(connector_id, key)
                    return "failed"
                status = "migrated"
            elif _same_credential(existing, text):
                status = "already"
            else:
                log.warning("secret store and plaintext file for %s differ; plaintext kept", connector_id)
                return "kept"
            retire_plaintext(path, {"migrated_to_secret_store": f"{namespace()}/{connector_id}/{key}",
                                    "note": "credentials moved to the OS secret store; this stub is safe to delete"},
                             destination)
        log.info("migrated plaintext credential for %s into the secret store", connector_id)
        return status
    except Exception as e:  # noqa: BLE001 - migration must never take the hub down
        log.warning("secret migration for %s failed: %s", connector_id, type(e).__name__)
        return "failed"


def get_migrating(connector_id: str, key: str, legacy_path: Path | str) -> str | None:
    """get(), migrating a legacy plaintext file on first read. Falls back to the plaintext file only if it was not
    migrated (so a broken or non-persistent store never locks the user out)."""
    val = get(connector_id, key)
    if val is not None:
        return val
    if migrate_plaintext(connector_id, key, legacy_path) in ("migrated", "already"):
        return get(connector_id, key)
    try:
        p = Path(legacy_path)
        txt = p.read_text(encoding="utf-8") if p.is_file() else None
        return None if txt is None or '"migrated_to_secret_store"' in txt else txt
    except OSError:
        return None
