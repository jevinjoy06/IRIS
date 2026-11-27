"""Read-only Google API client (Calendar + Gmail).

Design rules:
- Only read-only scopes are ever requested. Outbound email is impossible here.
- Missing credentials never raise from the polling path; callers check
  ``is_configured()`` / ``is_authorized()`` or catch the typed errors.
"""
from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import Any, Callable

log = logging.getLogger(__name__)

SCOPES = [
    "https://www.googleapis.com/auth/calendar.readonly",
    "https://www.googleapis.com/auth/gmail.readonly",
]

NOT_CONNECTED_MESSAGE = "Google not connected. Open Connections and connect Google."


class GoogleError(Exception):
    """Base class for Google integration errors."""


class NotConfigured(GoogleError):
    """client_secret.json is missing."""


class NotAuthorized(GoogleError):
    """No valid token (consent flow not completed, or refresh failed)."""


class ApiError(GoogleError):
    """A Google API request failed."""


def default_google_dir() -> Path:
    env = os.environ.get("IRIS_GOOGLE_DIR")
    if env:
        return Path(env)
    return Path(__file__).resolve().parent.parent / "google"


def write_private(path: Path, text: str) -> None:
    """Write ``text`` to ``path`` atomically with owner-only permissions.

    The OAuth token grants read access to the user's mail and calendar, so it
    must not be group/world readable and must never be left half-written.
    (On Windows, chmod only toggles the read-only bit; the per-user profile
    ACL is what protects the file there. mkstemp still creates it 0600 on POSIX.)
    """
    import os
    import tempfile
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path.parent, 0o700)
    except OSError:
        pass  # best effort; not supported on every filesystem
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


class GoogleClient:
    def __init__(
        self,
        google_dir: Path | str | None = None,
        *,
        service_factory: Callable[[str, str, Any], Any] | None = None,
    ):
        self.dir = Path(google_dir) if google_dir else default_google_dir()
        self.client_secret_path = self.dir / "client_secret.json"
        self.token_path = self.dir / "token.json"
        self._service_factory = service_factory
        self._creds: Any = None
        self._services: dict[str, Any] = {}
        self._warned = False

    # -- state -----------------------------------------------------------
    def is_configured(self) -> bool:
        return self.client_secret_path.is_file()

    def is_authorized(self) -> bool:
        """True when a token exists, covers the scopes, and is usable/refreshable."""
        try:
            self._load_credentials()
        except GoogleError:
            return False
        return True

    def status(self) -> str:
        if not self.is_configured():
            return "not_configured"
        return "ready" if self.is_authorized() else "not_authorized"

    def warn_once(self, msg: str | None = None) -> None:
        if not self._warned:
            self._warned = True
            log.warning("Google integration disabled: %s", msg or NOT_CONNECTED_MESSAGE)

    # -- credentials -----------------------------------------------------
    def _load_credentials(self) -> Any:
        if self._creds is not None and getattr(self._creds, "valid", False):
            return self._creds
        if not self.is_configured():
            raise NotConfigured(f"{self.client_secret_path} not found")
        if not self.token_path.is_file():
            raise NotAuthorized("token.json missing; run scripts/google_auth.py")
        try:
            from google.auth.exceptions import RefreshError
            from google.auth.transport.requests import Request
            from google.oauth2.credentials import Credentials

            stored = self._stored_token()
            if stored is not None:      # token.json is a migration stub: the real token is in the secret store
                import json as _json
                creds = Credentials.from_authorized_user_info(_json.loads(stored), SCOPES)
            else:
                creds = Credentials.from_authorized_user_file(str(self.token_path), SCOPES)
        except Exception as e:  # corrupt token file etc.
            raise NotAuthorized(f"token.json unreadable: {e}") from e
        granted = set(creds.scopes or [])
        if granted and not granted.issuperset(SCOPES):
            raise NotAuthorized("token scopes insufficient; re-run scripts/google_auth.py")
        if not creds.valid:
            if creds.expired and creds.refresh_token:
                try:
                    creds.refresh(Request())
                except RefreshError as e:
                    raise NotAuthorized(f"token refresh failed: {e}") from e
                except Exception as e:
                    raise ApiError(f"token refresh error: {e}") from e
                try:
                    if self._stored_token() is not None:
                        from hub.connectors import secrets as _secrets
                        _secrets.set("google", "token", creds.to_json())
                    else:
                        write_private(self.token_path, creds.to_json())
                except Exception as e:
                    log.warning("Could not persist refreshed token: %s", e)
            else:
                raise NotAuthorized("token invalid and not refreshable")
        self._creds = creds
        return creds

    def _stored_token(self) -> str | None:
        """The token JSON from the secret store when ``token.json`` is only a migration stub, else None."""
        try:
            if '"migrated_to_secret_store"' not in self.token_path.read_text(encoding="utf-8"):
                return None
            from hub.connectors import secrets as _secrets
            return _secrets.get("google", "token")
        except Exception:  # noqa: BLE001 - fall back to the file path
            return None

    def credentials(self) -> Any:
        """Valid credentials or raise NotConfigured/NotAuthorized."""
        return self._load_credentials()

    # -- services --------------------------------------------------------
    def _service(self, name: str, version: str) -> Any:
        creds = self._load_credentials()
        key = f"{name}:{version}"
        if key not in self._services:
            if self._service_factory is not None:
                self._services[key] = self._service_factory(name, version, creds)
            else:
                from googleapiclient.discovery import build

                self._services[key] = build(name, version, credentials=creds, cache_discovery=False)
        return self._services[key]

    def calendar(self) -> Any:
        return self._service("calendar", "v3")

    def gmail(self) -> Any:
        return self._service("gmail", "v1")

    def execute(self, request: Any) -> dict:
        """Run a googleapiclient request, mapping failures to ApiError."""
        try:
            return request.execute()
        except GoogleError:
            raise
        except Exception as e:
            raise ApiError(str(e)) from e


_default: GoogleClient | None = None


def get_default_client() -> GoogleClient:
    global _default
    if _default is None:
        _default = GoogleClient()
    return _default
