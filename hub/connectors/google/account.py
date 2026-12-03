"""The connected Google account: tokens, health state, and the one HTTP path every API call takes.

Responsibilities: refresh-token storage (via ``SecretStore``), in-memory access tokens, capability
checks, rate limiting, retry/backoff on 429/5xx, response-size and pagination caps, redaction of
every error message, and the needs_reconnect / expiring_soon state machine.
"""
from __future__ import annotations

import json
import logging
import os
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

import httpx

from hub.connectors import secrets
from hub.connectors.google import config as cfg
from hub.connectors.google import oauth
from hub.connectors.google.errors import (
    ApiFailure, NeedsReconnect, NotConnected, OAuthError, ScopeMissing,
)
from hub.connectors.google.redact import redact
from hub.connectors.google.store import (
    MIGRATED_MARK, SECRET_KEY, ConnectionState, SecretStore, default_google_dir, default_store,
)

log = logging.getLogger("iris.google")

Clock = Callable[[], float]
RETRY_STATUSES = frozenset({429, 500, 502, 503, 504})
MAX_ATTEMPTS = 4
BACKOFF_CAP_S = 8.0
RETRY_AFTER_CAP_S = 30.0


class _Bucket:
    """Client-side token bucket (rps with a burst) so a loop cannot hammer Google."""

    def __init__(self, rps: float, burst: int, clock: Callable[[], float], sleep: Callable[[float], None]):
        self.rps, self.cap, self.clock, self.sleep = rps, float(burst), clock, sleep
        self.tokens, self.last = float(burst), clock()
        self._lock = threading.Lock()

    def take(self) -> None:
        with self._lock:
            now = self.clock()
            self.tokens = min(self.cap, self.tokens + (now - self.last) * self.rps)
            self.last = now
            if self.tokens < 1:
                wait = (1 - self.tokens) / self.rps
                self.sleep(wait)
                self.tokens, self.last = 1.0, self.clock()
            self.tokens -= 1


def local_only() -> bool:
    try:        # the hub-wide switch (setting or env) owned by CONNECTOR-CORE
        from hub.connectors import egress
        if egress.local_only():
            return True
    except Exception:  # noqa: BLE001 - fall back to the env var alone
        pass
    return os.environ.get("IRIS_LOCAL_ONLY", "").strip().lower() in ("1", "true", "yes", "on")


class GoogleAccount:
    def __init__(
        self,
        google_dir: Path | str | None = None,
        *,
        store: SecretStore | None = None,
        endpoints: cfg.Endpoints | None = None,
        transport: httpx.BaseTransport | None = None,
        clock: Clock = time.time,
        sleep: Callable[[float], None] = time.sleep,
        rps: float = 5.0,
        burst: int = 10,
    ):
        self.dir = Path(google_dir) if google_dir else default_google_dir()
        self.client_secret_path = self.dir / "client_secret.json"
        self.legacy_token_path = self.dir / "token.json"
        self.store = store if store is not None else default_store(self.dir)
        self.endpoints = endpoints or cfg.Endpoints.from_env()
        self.clock, self.sleep = clock, sleep
        self.state = ConnectionState(self.dir / "connection.json")
        self._http = httpx.Client(transport=transport, timeout=20.0, follow_redirects=False)
        self._bucket = _Bucket(rps, burst, time.monotonic if clock is time.time else clock, sleep)
        self._access: tuple[str, float] | None = None
        self._lock = threading.Lock()
        self._pending: dict[str, oauth.ConnectSession] = {}
        self.degraded = False
        self.migrate_legacy_token()

    # ------------------------------------------------------------------ records
    def is_configured(self) -> bool:
        return self.client_secret_path.is_file()

    def _record(self) -> dict | None:
        raw = self.store.get(SECRET_KEY)
        if not raw:
            return None
        try:
            d = json.loads(raw)
        except ValueError:
            return None
        if not (isinstance(d, dict) and d.get("refresh_token")):
            return None
        if not d.get("issued_at"):           # migrated legacy token: age unknown, start counting now
            d["issued_at"] = self.clock()
            self._save_record(d)
        return d

    def _save_record(self, rec: dict) -> None:
        # authorized-user shape (refresh_token/client_id/client_secret/token_uri) so the older
        # googleapiclient integration keeps working from the same stored credential.
        full = {"type": "authorized_user", "token_uri": self.endpoints.token, **rec}
        try:
            sec = oauth.ClientSecret.load(self.client_secret_path)
            full.setdefault("client_id", sec.client_id)
            full.setdefault("client_secret", sec.client_secret)
        except Exception:  # noqa: BLE001 - no client file yet; legacy fields stay as they were
            pass
        self.store.set(SECRET_KEY, json.dumps(full))

    def is_connected(self) -> bool:
        return self._record() is not None

    def granted_scopes(self) -> set[str]:
        rec = self._record()
        return set(rec.get("scopes") or []) if rec else set()

    def capabilities(self) -> list[str]:
        return cfg.granted_capabilities(self.granted_scopes())

    def has_capability(self, capability: str) -> bool:
        return cfg.capability_granted(self.granted_scopes(), capability)

    def _secret(self) -> oauth.ClientSecret:
        if not self.is_configured():
            raise NotConnected(f"Google is not set up: {self.client_secret_path} is missing. See docs/connectors/google.md.")
        return oauth.ClientSecret.load(self.client_secret_path)

    # ------------------------------------------------------------------ migration
    def migrate_legacy_token(self) -> bool:
        """Move the plaintext hub/google/token.json refresh token into the secret store once.

        The old file is overwritten with a stub (so the old plaintext is gone), one log line is written. With a store
        that is not persistent (memory, isolated hub, tests) nothing is read or written: the file is the only copy.
        """
        if not secrets.is_persistent(self.store):
            return False
        p = self.legacy_token_path
        try:
            if not p.is_file() or self._record() is not None:
                return False
            text = p.read_text(encoding="utf-8")
            if MIGRATED_MARK in text:
                return False
            data = json.loads(text)
        except (OSError, ValueError):
            return False
        if not isinstance(data, dict) or not data.get("refresh_token"):
            return False
        native = getattr(self.store, "migrate_plaintext", None)
        if callable(native):             # core store: verified write, stub with a backup note
            if native(p) not in ("migrated", "already"):
                return False
            return True
        scopes = data.get("scopes") or []
        if isinstance(scopes, str):
            scopes = scopes.split()
        try:
            issued = p.stat().st_mtime
        except OSError:
            issued = self.clock()
        self._save_record({**data, "scopes": list(scopes), "issued_at": issued, "email": ""})
        if (self._record() or {}).get("refresh_token") != data["refresh_token"]:
            log.warning("Google token migration could not be verified; token.json kept")
            return False
        try:
            secrets.retire_plaintext(p, {MIGRATED_MARK: SECRET_KEY}, self.store)
        except OSError as e:
            log.warning("Google token migrated but the old token.json could not be overwritten (%s); delete it by hand",
                        type(e).__name__)
        log.info("Google token migrated from token.json into the secret store")
        return True

    # ------------------------------------------------------------------ health
    def state_name(self) -> str:
        if local_only():
            return "blocked"
        if not self.is_connected():
            return "needs_reconnect" if self.state.get("needs_reconnect") else "disconnected"
        if self.state.get("needs_reconnect"):
            return "needs_reconnect"
        days = self.token_age_days()
        if self.state.get("publishing") == "testing" and days is not None and days >= cfg.EXPIRING_SOON_DAYS:
            return "expiring_soon"
        return "degraded" if self.degraded else "healthy"

    def token_age_days(self) -> float | None:
        rec = self._record()
        if not rec or not rec.get("issued_at"):
            return None
        return max(0.0, (self.clock() - float(rec["issued_at"])) / 86400)

    def status(self) -> dict[str, Any]:
        rec = self._record() or {}
        age = self.token_age_days()
        return {
            "state": self.state_name(),
            "configured": self.is_configured(),
            "connected": bool(rec),
            "account": rec.get("email", ""),
            "capabilities": self.capabilities(),
            "scopes": sorted(self.granted_scopes()),
            "issued_at": rec.get("issued_at"),
            "expires_in_days": (None if age is None or self.state.get("publishing") != "testing"
                                else round(max(0.0, cfg.TESTING_TOKEN_DAYS - age), 2)),
            "last_ok": self.state.get("last_ok"),
            "last_error": self.state.get("last_error") or "",
        }

    def mark_needs_reconnect(self, reason: str) -> None:
        self._access = None
        self.state.update(needs_reconnect=True, reason=redact(reason)[:200], last_error=redact(reason)[:200])

    # ------------------------------------------------------------------ connect / disconnect
    def begin_connect(self, capabilities: list[str], *, listen: bool = True,
                      keep_existing: bool = True, login_hint: str | None = None) -> oauth.ConnectSession:
        """Start a consent attempt. Scopes = requested capabilities (+ what is already granted)."""
        secret = self._secret()
        wanted = list(capabilities)
        if keep_existing:
            wanted += [c for c in self.capabilities() if c not in wanted]
        scopes = cfg.scopes_for(wanted)
        self._prune_pending()
        sess = oauth.start_session(secret, self.endpoints, scopes, wanted, listen=listen, login_hint=login_hint)
        self._pending[sess.state] = sess
        return sess

    def _prune_pending(self) -> None:
        for k, s in list(self._pending.items()):
            if s.expired():
                s.close()
                self._pending.pop(k, None)

    def finish_loopback(self, session: oauth.ConnectSession, timeout: float = 300) -> dict:
        if session.listener is None:
            raise OAuthError("This attempt has no local listener; paste the redirect address instead.")
        q = session.listener.wait(timeout)
        if q is None:
            raise OAuthError("Timed out waiting for Google sign-in. If your browser is on another "
                             "device, paste the address it ended on instead.")
        return self._finish(session, q)

    def finish_paste(self, pasted_url: str, state: str | None = None) -> dict:
        q = oauth.parse_redirect(pasted_url)
        st = state or q.get("state", "")
        session = self._pending.get(st)
        if session is None:
            raise OAuthError("No sign-in attempt matches that address (it may have expired or was already used). "
                             "Start the connection again.")
        return self._finish(session, q)

    def _finish(self, session: oauth.ConnectSession, q: dict[str, str]) -> dict:
        code = oauth.check_redirect(session, q)
        tok = oauth.exchange_code(self._http, self.endpoints, self._secret(), session, code)
        self._pending.pop(session.state, None)
        session.close()
        granted = set(str(tok.get("scope", "")).split()) - set(cfg.OPENID_SCOPES) - {
            "https://www.googleapis.com/auth/userinfo.email", "https://www.googleapis.com/auth/userinfo.profile"}
        old = self._record() or {}
        refresh = tok.get("refresh_token") or old.get("refresh_token")
        if not refresh:
            raise OAuthError("Google did not return a long-lived sign-in. Remove IRIS from "
                             "https://myaccount.google.com/permissions and connect again.")
        email = oauth.id_token_email(tok.get("id_token")) or old.get("email", "")
        issued = self.clock()
        self._save_record({"refresh_token": refresh, "scopes": sorted(granted), "issued_at": issued, "email": email})
        self._access = (str(tok["access_token"]), self.clock() + float(tok.get("expires_in", 3600)) - 60) \
            if tok.get("access_token") else None
        self.state.update(needs_reconnect=False, reason="", reconnect_notified=False, expiring_notified=False,
                          last_error="", last_ok=self._iso())
        self.degraded = False
        missing = [s for s in session.scopes if not cfg.covered(granted, s)]
        return {"account": email, "capabilities": self.capabilities(), "missing_scopes": missing}

    def disconnect(self) -> dict:
        """Revoke at Google, delete the secret, clear state. Never raises on a network failure."""
        rec = self._record()
        revoked = False
        if rec and not local_only():
            revoked = oauth.revoke_token(self._http, self.endpoints, rec["refresh_token"])
        self.store.delete(SECRET_KEY)
        self._access = None
        self.state.reset()
        if secrets.is_persistent(self.store):    # a store that forgets never took the file over: leave it
            try:
                self.legacy_token_path.unlink()
            except OSError:
                pass
        return {"revoked": revoked, "note": "" if revoked or not rec else
                "Could not reach Google to revoke; remove IRIS at https://myaccount.google.com/permissions."}

    # ------------------------------------------------------------------ tokens
    def _iso(self) -> str:
        return datetime.fromtimestamp(self.clock(), tz=timezone.utc).isoformat(timespec="seconds")

    def access_token(self) -> str:
        with self._lock:
            if self._access and self.clock() < self._access[1]:
                return self._access[0]
            rec = self._record()
            if rec is None:
                raise NotConnected("Google is not connected. Open Connections and connect Google.")
            if self.state.get("needs_reconnect"):
                raise NeedsReconnect("Google needs you to sign in again. Reconnect it in Settings, then Connectors, then Google.")
            try:
                tok = oauth.refresh_access(self._http, self.endpoints, self._secret(), rec["refresh_token"])
            except NeedsReconnect as e:
                self.mark_needs_reconnect(str(e))
                raise
            self._access = (str(tok["access_token"]), self.clock() + float(tok.get("expires_in", 3600)) - 60)
            return self._access[0]

    def invalidate_access(self) -> None:
        self._access = None

    # ------------------------------------------------------------------ requests
    def _base(self, api: str) -> str:
        try:
            return getattr(self.endpoints, api)
        except AttributeError as e:
            raise ValueError(f"unknown Google API '{api}'") from e

    def request(self, api: str, method: str, path: str, *, params: dict | None = None,
                json_body: Any = None, content: bytes | None = None, headers: dict | None = None,
                capability: str | None = None, raw: bool = False) -> Any:
        """One Google API call. Returns parsed JSON ({} for 204), or bytes when ``raw``."""
        if local_only():
            raise ApiFailure("Local-only mode is on, so Google is blocked. Turn it off to use Google.")
        if capability and not self.has_capability(capability):
            if not self.is_connected():
                self.access_token()          # raises the precise NotConnected/NeedsReconnect
            raise ScopeMissing(capability)
        url = self._base(api) + path
        refreshed = False
        last_status: int | None = None
        for attempt in range(MAX_ATTEMPTS):
            token = self.access_token()
            self._bucket.take()
            hdrs = {"Authorization": f"Bearer {token}", **(headers or {})}
            try:
                body, status, resp_headers = self._send(method, url, params, json_body, content, hdrs, raw)
            except httpx.HTTPError as e:
                last_status = None
                if attempt + 1 < MAX_ATTEMPTS:
                    self.sleep(min(BACKOFF_CAP_S, 0.5 * 2 ** attempt))
                    continue
                self.degraded = True
                self._note_error(f"network error ({type(e).__name__})")
                raise ApiFailure("Could not reach Google (network error). Try again shortly.", retriable=True) from e
            last_status = status
            if status < 400:
                self.degraded = False
                self.state.update(last_ok=self._iso(), last_error="")
                return body
            if status == 401 and not refreshed:
                refreshed = True
                self.invalidate_access()
                continue
            reason = self._error_reason(body)
            if status == 403 and ("scope" in reason.lower() or "insufficient" in reason.lower()):
                raise ScopeMissing(capability or "?", "Google says this sign-in lacks permission for that action. "
                                   "Enable the matching capability in Settings, then Connectors, then Google and reconnect.")
            retriable = status in RETRY_STATUSES or (status == 403 and "ratelimit" in reason.lower().replace(" ", ""))
            if retriable and attempt + 1 < MAX_ATTEMPTS:
                ra = self._retry_after(resp_headers)
                self.sleep(ra if ra is not None else min(BACKOFF_CAP_S, 0.5 * 2 ** attempt))
                continue
            if status == 401:
                self.mark_needs_reconnect("Google rejected the access token twice")
                raise NeedsReconnect("Google needs you to sign in again. Reconnect it in Settings, then Connectors, then Google.")
            if retriable:
                self.degraded = True
            msg = self._friendly(status, reason)
            self._note_error(msg)
            raise ApiFailure(msg, status=status, retriable=retriable)
        raise ApiFailure(f"Google kept failing (HTTP {last_status}).", status=last_status, retriable=True)

    def _send(self, method, url, params, json_body, content, headers, raw):
        from hub.connectors.egress import check_url
        check_url(url)
        kwargs: dict[str, Any] = {"params": params, "headers": headers}
        if json_body is not None:
            kwargs["json"] = json_body
        if content is not None:
            kwargs["content"] = content
        with self._http.stream(method, url, **kwargs) as r:
            buf = bytearray()
            for chunk in r.iter_bytes():
                buf += chunk
                if len(buf) > cfg.MAX_RESPONSE_BYTES:
                    raise ApiFailure("Google's response was too large to handle safely.", status=r.status_code)
            status, resp_headers = r.status_code, r.headers
        if status >= 400:
            return self._try_json(bytes(buf)), status, resp_headers
        if raw:
            return bytes(buf), status, resp_headers
        if not buf:
            return {}, status, resp_headers
        try:
            return json.loads(bytes(buf)), status, resp_headers
        except ValueError as e:
            raise ApiFailure("Google returned something that was not JSON.", status=status) from e

    @staticmethod
    def _try_json(b: bytes) -> Any:
        try:
            return json.loads(b)
        except ValueError:
            return {}

    @staticmethod
    def _error_reason(body: Any) -> str:
        if isinstance(body, dict):
            err = body.get("error")
            if isinstance(err, dict):
                bits = [str(err.get("message", ""))]
                bits += [str(e.get("reason", "")) for e in err.get("errors", []) if isinstance(e, dict)]
                return " ".join(b for b in bits if b)
            if isinstance(err, str):
                return err
        return ""

    @staticmethod
    def _retry_after(headers: httpx.Headers) -> float | None:
        v = headers.get("retry-after")
        try:
            return min(RETRY_AFTER_CAP_S, max(0.0, float(v))) if v is not None else None
        except ValueError:
            return None

    @staticmethod
    def _friendly(status: int, reason: str) -> str:
        from hub.mcp import sanitize
        reason = sanitize.clean_text(redact(reason), 200).strip()
        base = {400: "Google rejected the request", 401: "Google sign-in was rejected", 403: "Google denied that action",
                404: "Google could not find that item", 409: "Google reports a conflict", 429: "Google is rate limiting IRIS",
                }.get(status, f"Google had a problem (HTTP {status})")
        return f"{base}: {reason}" if reason else f"{base} (HTTP {status})."

    def _note_error(self, msg: str) -> None:
        self.state.update(last_error=redact(msg)[:200])

    # ------------------------------------------------------------------ pagination
    def paged(self, api: str, path: str, *, params: dict, items_key: str, limit: int,
              capability: str | None = None, page_param: str = "pageToken") -> list[dict]:
        out: list[dict] = []
        params = dict(params)
        for _ in range(cfg.MAX_PAGES):
            data = self.request(api, "GET", path, params=params, capability=capability)
            out.extend(data.get(items_key) or [])
            token = data.get("nextPageToken")
            if len(out) >= limit or not token:
                break
            params[page_param] = token
        return out[:limit]

    def close(self) -> None:
        for s in list(self._pending.values()):
            s.close()
        self._http.close()


_default: GoogleAccount | None = None
_default_lock = threading.Lock()


def get_default_account() -> GoogleAccount:
    global _default
    with _default_lock:
        if _default is None:
            _default = GoogleAccount()
        return _default


def set_default_account(acct: GoogleAccount | None) -> None:
    """Tests (and the hub lifespan) can swap the process-wide account."""
    global _default
    with _default_lock:
        _default = acct
