"""Where the refresh token lives, and the small non-secret connection state.

``SecretStore`` is the seam to CONNECTOR-CORE's secret store (Credential Manager / DPAPI):
anything with get/set/delete(key) works. Until that lands (or when it is unavailable) a
0600 file is the fallback, the same protection the old ``hub/google/token.json`` had.
Only refresh tokens go in here. Access tokens stay in memory.
"""
from __future__ import annotations

import json
import logging
import os
import tempfile
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Protocol

log = logging.getLogger("iris.google")

SECRET_KEY = "iris/local/google/primary"
MIGRATED_MARK = "migrated_to_secret_store"


class SecretStore(Protocol):
    def get(self, key: str) -> str | None: ...
    def set(self, key: str, value: str) -> None: ...
    def delete(self, key: str) -> None: ...


def default_google_dir() -> Path:
    env = os.environ.get("IRIS_GOOGLE_DIR")
    if env:
        return Path(env)
    return Path(__file__).resolve().parent.parent.parent / "google"


def atomic_write_private(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path.parent, 0o700)
    except OSError:
        pass
    fd, tmp = tempfile.mkstemp(dir=path.parent, suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


class MemorySecretStore:
    persistent = False

    def __init__(self) -> None:
        self._d: dict[str, str] = {}

    def get(self, key: str) -> str | None:
        return self._d.get(key)

    def set(self, key: str, value: str) -> None:
        self._d[key] = value

    def delete(self, key: str) -> None:
        self._d.pop(key, None)


class FileSecretStore:
    """Fallback: one JSON file, owner-only. Used when no platform secret store is available."""

    persistent = True

    def __init__(self, path: Path | str) -> None:
        self.path = Path(path)
        self._lock = threading.Lock()

    def _load(self) -> dict[str, str]:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except FileNotFoundError:
            return {}
        except (OSError, ValueError) as e:
            log.warning("Google secret file unreadable (%s); treating as empty", type(e).__name__)
            return {}

    def get(self, key: str) -> str | None:
        with self._lock:
            v = self._load().get(key)
        return v if isinstance(v, str) else None

    def set(self, key: str, value: str) -> None:
        with self._lock:
            d = self._load()
            d[key] = value
            atomic_write_private(self.path, json.dumps(d))

    def delete(self, key: str) -> None:
        with self._lock:
            d = self._load()
            if d.pop(key, None) is not None:
                atomic_write_private(self.path, json.dumps(d))


class CoreSecretStore:
    """Adapter onto CONNECTOR-CORE's SecretStore (Credential Manager / DPAPI). One entry:
    secrets 'google'/'token' holds the authorized-user JSON, which keeps the older googleapiclient
    integration (hub/integrations/google.py) working off the same credential."""

    def __init__(self) -> None:
        from hub.connectors import secrets as core
        self._core = core

    @property
    def persistent(self) -> bool:
        return getattr(self._core.backend(), "persistent", False) is True

    def get(self, key: str) -> str | None:
        return self._core.get("google", "token")

    def set(self, key: str, value: str) -> None:
        self._core.set("google", "token", value)

    def delete(self, key: str) -> None:
        self._core.delete("google", "token")

    def migrate_plaintext(self, path: Path) -> str:
        return self._core.migrate_plaintext("google", "token", path)


def default_store(google_dir: Path) -> SecretStore:
    """CONNECTOR-CORE's store when present, else the private file."""
    try:
        return CoreSecretStore()
    except Exception as e:  # noqa: BLE001
        log.debug("core secret store unavailable (%s); using file fallback", type(e).__name__)
        return FileSecretStore(google_dir / "secrets.json")


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


class ConnectionState:
    """Non-secret bookkeeping persisted next to client_secret.json (git-ignored dir)."""

    DEFAULT: dict[str, Any] = {
        "needs_reconnect": False, "reason": "", "reconnect_notified": False,
        "expiring_notified": False, "last_ok": None, "last_error": "", "sends": {}, "publishing": "testing",
    }

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self._lock = threading.Lock()
        self._d = self._load()

    def _load(self) -> dict[str, Any]:
        d = dict(self.DEFAULT)
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                d.update({k: raw[k] for k in self.DEFAULT if k in raw})
        except FileNotFoundError:
            pass
        except (OSError, ValueError) as e:
            log.warning("Google state file unreadable (%s); using defaults", type(e).__name__)
        return d

    def get(self, key: str) -> Any:
        return self._d.get(key, self.DEFAULT.get(key))

    def update(self, **kw: Any) -> None:
        with self._lock:
            self._d.update(kw)
            try:
                atomic_write_private(self.path, json.dumps(self._d))
            except OSError as e:
                log.warning("Could not save Google state: %s", e)

    def reset(self) -> None:
        self.update(**{k: (dict(v) if isinstance(v, dict) else v) for k, v in self.DEFAULT.items()})

    # -- daily send cap ---------------------------------------------------
    def sends_today(self, today: str) -> int:
        s = self._d.get("sends") or {}
        return int(s.get(today, 0)) if isinstance(s, dict) else 0

    def record_send(self, today: str) -> None:
        self.update(sends={today: self.sends_today(today) + 1})   # older days drop out
