"""Microsoft identity platform OAuth 2.0 device-code flow (public client) + refresh tokens.

* Device code: works from any device (the hub shows ``user_code`` + URL, the user signs in on
  any browser). No client secret, no redirect URI.
* Only the refresh token (and small non-secret metadata) is persisted, through an injected
  secret store (connector-core's SecretStore by default: Credential Manager / DPAPI).
  Access tokens live in memory only.
* Failures are classified (``MsAuthError.kind``) so the UI/voice can say something useful:
  tenant admin consent (AADSTS65001/90094), conditional access (53003...), expired or revoked
  refresh token (-> needs_reconnect), and so on. No token, device code or response body is
  ever put in an exception message or log line.
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Protocol

import httpx

from hub.connectors.microsoft import config

log = logging.getLogger("iris.connectors.microsoft")

REFRESH_SKEW_S = 120
DEVICE_GRANT = "urn:ietf:params:oauth:grant-type:device_code"
HTTP_TIMEOUT = 20.0


class MsAuthError(Exception):
    """kind: config | pending | slow_down | declined | expired | needs_reconnect | consent_required |
    admin_consent | conditional_access | network | other. ``message`` is safe to show to the user."""

    def __init__(self, kind: str, message: str, code: str | None = None):
        super().__init__(message)
        self.kind = kind
        self.message = message
        self.code = code        # e.g. "AADSTS65001"

    @property
    def needs_reconnect(self) -> bool:
        return self.kind in ("needs_reconnect", "expired")


# AADSTS code -> (kind, message). Messages say what to do next, in plain words.
_AADSTS: dict[str, tuple[str, str]] = {
    "65001": ("consent_required", "Microsoft needs your consent for one of the requested permissions. "
              "Reconnect and approve the prompt; if your school/work blocks it, ask IT for admin consent."),
    "90094": ("admin_consent", "Your organization requires an administrator to approve this app before you "
              "can use it. Ask IT for admin consent (see docs/connectors/microsoft.md), or use a personal "
              "Microsoft account."),
    "90095": ("admin_consent", "Your organization requires an administrator to approve this app. Ask IT for "
              "admin consent (see docs/connectors/microsoft.md)."),
    "65004": ("declined", "The sign-in was declined, so nothing was connected."),
    "65005": ("admin_consent", "The app requests permissions your tenant does not allow. Ask IT, or reduce "
              "the enabled capabilities."),
    "53003": ("conditional_access", "Your organization's conditional-access policy blocked this sign-in "
              "(often: compliant/managed device or approved location required). Sign in from a managed "
              "device or ask IT to allow this app."),
    "53000": ("conditional_access", "A conditional-access policy requires a compliant device for this sign-in."),
    "53001": ("conditional_access", "A conditional-access policy requires a domain-joined device."),
    "53002": ("conditional_access", "A conditional-access policy blocked this app."),
    "50076": ("conditional_access", "Your organization requires multi-factor authentication; finish the MFA "
              "prompt in the browser and connect again."),
    "50079": ("conditional_access", "Your organization requires you to enroll in multi-factor authentication first."),
    "50105": ("admin_consent", "Your account is not assigned to this app by your organization. Ask IT."),
    "700016": ("config", "The client ID was not found in this directory. Check IRIS_MS_CLIENT_ID and "
               "IRIS_MS_AUTHORITY (the app must allow the account type you sign in with)."),
    "700025": ("config", "The Entra app is not set to a public client. Enable 'Allow public client flows' "
               "under Authentication."),
    "7000218": ("config", "The Entra app is not set to a public client. Enable 'Allow public client flows' "
                "under Authentication."),
    "70011": ("config", "One of the requested permissions is not valid for this app registration."),
    "70000": ("config", "One of the requested permissions is not valid for this app registration."),
    "50059": ("config", "The tenant could not be determined. Set IRIS_MS_AUTHORITY to your tenant ID or domain."),
    "90002": ("config", "The tenant in IRIS_MS_AUTHORITY does not exist."),
    "50020": ("config", "This account type is not allowed by the app registration (supported account types)."),
    "70016": ("pending", "Waiting for you to finish signing in."),
    "70008": ("expired", "The sign-in code expired. Start the connection again."),
    "70043": ("needs_reconnect", "Your Microsoft sign-in expired (policy); reconnect Microsoft."),
    "700082": ("needs_reconnect", "Your Microsoft sign-in expired from inactivity; reconnect Microsoft."),
    "50173": ("needs_reconnect", "Your Microsoft password changed or the session was revoked; reconnect Microsoft."),
    "50132": ("needs_reconnect", "Your Microsoft session was revoked; reconnect Microsoft."),
    "50034": ("config", "That Microsoft account does not exist in the selected tenant."),
}
_ERROR_CODES: dict[str, tuple[str, str]] = {
    "authorization_pending": ("pending", "Waiting for you to finish signing in."),
    "slow_down": ("slow_down", "Microsoft asked IRIS to poll less often."),
    "authorization_declined": ("declined", "The sign-in was declined, so nothing was connected."),
    "access_denied": ("declined", "The sign-in was declined, so nothing was connected."),
    "expired_token": ("expired", "The sign-in code expired. Start the connection again."),
    "bad_verification_code": ("expired", "The sign-in code is no longer valid. Start the connection again."),
    "invalid_grant": ("needs_reconnect", "Microsoft no longer accepts the saved sign-in (expired or revoked). "
                      "Reconnect Microsoft."),
    "interaction_required": ("conditional_access", "Microsoft needs you to sign in interactively again "
                             "(MFA or policy). Reconnect Microsoft."),
    "consent_required": ("consent_required", "Microsoft needs your consent for the requested permissions. "
                         "Reconnect and approve them."),
    "invalid_client": ("config", "Microsoft rejected the client ID. Check IRIS_MS_CLIENT_ID and that "
                       "'Allow public client flows' is enabled."),
    "unauthorized_client": ("config", "This app is not allowed to use the device-code flow. Enable "
                            "'Allow public client flows' in the Entra app."),
    "invalid_scope": ("config", "One of the requested permissions is not valid for this app registration."),
}


def _aadsts(description: str | None) -> str | None:
    if not description:
        return None
    i = description.find("AADSTS")
    if i < 0:
        return None
    j = i + 6
    while j < len(description) and description[j].isdigit():
        j += 1
    return description[i + 6:j] or None


def classify_error(payload: Any, status: int = 400) -> MsAuthError:
    """Turn an Entra error body into an ``MsAuthError`` with a safe, actionable message."""
    if not isinstance(payload, dict):
        return MsAuthError("other", f"Microsoft sign-in failed (HTTP {status}).")
    code = _aadsts(str(payload.get("error_description") or ""))
    err = str(payload.get("error") or "")
    if err in ("authorization_pending", "slow_down", "authorization_declined", "access_denied", "expired_token"):  # device-flow states win over AADSTS text
        kind, msg = _ERROR_CODES[err]
        return MsAuthError(kind, msg, err)
    if code and code in _AADSTS:
        kind, msg = _AADSTS[code]
        return MsAuthError(kind, msg, f"AADSTS{code}")
    if err in _ERROR_CODES:
        kind, msg = _ERROR_CODES[err]
        return MsAuthError(kind, msg, f"AADSTS{code}" if code else err)
    tag = f"AADSTS{code}" if code else (err[:40] or f"HTTP {status}")
    return MsAuthError("other", f"Microsoft sign-in failed ({tag}).", tag)


# ------------------------------------------------------------------ secret storage

class SecretBackend(Protocol):
    def get(self, name: str) -> str | None: ...
    def set(self, name: str, value: str) -> None: ...
    def delete(self, name: str) -> None: ...


class MemorySecrets:
    """Process-memory only. Used when nothing durable is available (never a plain file)."""

    def __init__(self) -> None:
        self._d: dict[str, str] = {}

    def get(self, name: str) -> str | None:
        return self._d.get(name)

    def set(self, name: str, value: str) -> None:
        self._d[name] = value

    def delete(self, name: str) -> None:
        self._d.pop(name, None)


class CoreSecrets:
    """connector-core's SecretStore (Windows Credential Manager / DPAPI file / keyring), namespaced to this connector."""

    def __init__(self, connector_id: str = "microsoft") -> None:
        from hub.connectors import secrets as core_secrets  # noqa: PLC0415
        self._s, self._cid = core_secrets, connector_id

    def get(self, name: str) -> str | None:
        return self._s.get(self._cid, name)

    def set(self, name: str, value: str) -> None:
        self._s.set(self._cid, name, value)

    def delete(self, name: str) -> None:
        self._s.delete(self._cid, name)


def default_secrets() -> SecretBackend:
    return CoreSecrets()


# ------------------------------------------------------------------ device flow + tokens

@dataclass
class DeviceFlow:
    """Returned by ``start_device_flow``. ``device_code`` is secret: never show or log it."""
    user_code: str
    verification_uri: str
    expires_at: float
    interval: float
    message: str
    capabilities: tuple[str, ...]
    scopes: list[str]
    device_code: str = field(repr=False, default="")

    def public(self) -> dict:
        return {"user_code": self.user_code, "verification_uri": self.verification_uri,
                "expires_in": max(0, int(self.expires_at - time.time())), "interval": self.interval,
                "message": self.message, "capabilities": list(self.capabilities), "scopes": self.scopes}


class MicrosoftAuth:
    def __init__(self, secrets: SecretBackend | None = None, *, transport: httpx.AsyncBaseTransport | None = None,
                 clock: Callable[[], float] = time.time) -> None:
        self._secrets = secrets
        self._transport = transport
        self._clock = clock
        self._lock = asyncio.Lock()
        self._access: tuple[str, float] | None = None       # (token, expires_at) - memory only
        self._state = "disconnected"                         # health: see status()
        self._last_error: str | None = None

    # -- helpers
    @property
    def secrets(self) -> SecretBackend:
        if self._secrets is None:
            self._secrets = default_secrets()
        return self._secrets

    def _client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=self._transport, timeout=HTTP_TIMEOUT, follow_redirects=False)

    async def _post(self, url: str, data: dict) -> tuple[int, dict]:
        from hub.connectors.egress import check_url
        check_url(url)
        try:
            async with self._client() as c:
                r = await c.post(url, data=data, headers={"Accept": "application/json"})
        except httpx.HTTPError as e:
            raise MsAuthError("network", f"Could not reach Microsoft sign-in ({type(e).__name__}). "
                                          "Check your connection and try again.") from None
        try:
            body = r.json()
        except ValueError:
            body = {}
        return r.status_code, body if isinstance(body, dict) else {}

    def _key(self, suffix: str) -> str:
        return suffix

    def meta(self) -> dict:
        raw = self.secrets.get(self._key("meta"))
        try:
            m = json.loads(raw) if raw else {}
        except ValueError:
            m = {}
        return m if isinstance(m, dict) else {}

    def _save(self, refresh: str | None, meta: dict) -> None:
        if refresh:
            self.secrets.set(self._key("refresh"), refresh)      # written BEFORE the access token is used
        self.secrets.set(self._key("meta"), json.dumps(meta))

    def granted_scopes(self) -> set[str]:
        return set(self.meta().get("scopes") or [])

    def is_connected(self) -> bool:
        return bool(self.secrets.get(self._key("refresh")))

    # -- device flow
    async def start_device_flow(self, capabilities=config.DEFAULT_READ_CAPABILITIES) -> DeviceFlow:
        """Begin sign-in. Incremental consent: ``capabilities`` are added to whatever is granted already."""
        try:
            caps = tuple(dict.fromkeys(capabilities))
            wanted = config.scopes_for(caps)
            for s in self.granted_scopes():            # keep what the user already consented to
                if s not in wanted:
                    wanted.append(s)
            cid = config.client_id()
            url = config.devicecode_url()
        except config.ConfigError as e:
            raise MsAuthError("config", str(e)) from None
        status, body = await self._post(url, {"client_id": cid, "scope": " ".join(wanted)})
        if status != 200 or "device_code" not in body:
            raise classify_error(body, status)
        self._state = "connecting"
        return DeviceFlow(
            user_code=str(body.get("user_code", "")), verification_uri=str(body.get("verification_uri")
                                                                           or "https://microsoft.com/devicelogin"),
            expires_at=self._clock() + float(body.get("expires_in") or 900),
            interval=max(1.0, float(body.get("interval") or 5)),
            message=str(body.get("message") or ""), capabilities=caps, scopes=wanted,
            device_code=str(body["device_code"]))

    async def poll_device_flow(self, flow: DeviceFlow) -> dict | None:
        """One poll. Returns account info when signed in, None while pending. Raises MsAuthError for
        slow_down (kind 'slow_down': the caller should add 5 s), declined, expired, tenant errors."""
        if self._clock() >= flow.expires_at:
            raise MsAuthError("expired", "The sign-in code expired. Start the connection again.")
        try:
            cid = config.client_id()
            url = config.token_url()
        except config.ConfigError as e:
            raise MsAuthError("config", str(e)) from None
        status, body = await self._post(url, {"grant_type": DEVICE_GRANT, "client_id": cid,
                                              "device_code": flow.device_code})
        if status == 200 and body.get("access_token"):
            return self._accept_tokens(body, flow.scopes)
        err = classify_error(body, status)
        if err.kind == "pending":
            return None
        self._remember_failure(err)
        raise err

    async def complete_device_flow(self, flow: DeviceFlow, *, sleep: Callable[[float], Any] = asyncio.sleep,
                                   on_code: Callable[[dict], Any] | None = None) -> dict:
        """Poll until done. Honors ``interval``, backs off on slow_down, stops at expiry."""
        if on_code is not None:
            res = on_code(flow.public())
            if asyncio.iscoroutine(res):
                await res
        interval = flow.interval
        while True:
            await sleep(interval)
            try:
                done = await self.poll_device_flow(flow)
            except MsAuthError as e:
                if e.kind == "slow_down":
                    interval += 5
                    continue
                raise
            if done is not None:
                return done

    def _accept_tokens(self, body: dict, requested: list[str] | None = None) -> dict:
        now = self._clock()
        scopes = [s for s in str(body.get("scope") or "").split() if s] or list(requested or [])
        # Graph returns full-URL scopes ("https://graph.microsoft.com/Mail.Read"); normalize to short names.
        scopes = [s.rsplit("/", 1)[-1] for s in scopes]
        meta = self.meta()
        meta.update({"scopes": sorted(set(scopes) | set(meta.get("scopes") or [])),
                     "authority": config.authority(),
                     "issued_at": meta.get("issued_at") or now, "refreshed_at": now})
        meta.setdefault("account", "")
        self._save(body.get("refresh_token"), meta)
        self._access = (str(body["access_token"]), now + float(body.get("expires_in") or 3600))
        self._state, self._last_error = "healthy", None
        return {"scopes": meta["scopes"], "authority": meta["authority"]}

    def set_account(self, label: str) -> None:
        meta = self.meta()
        meta["account"] = str(label)[:200]
        self.secrets.set(self._key("meta"), json.dumps(meta))

    # -- using tokens
    async def access_token(self) -> str:
        """A valid access token, refreshing lazily under a lock. invalid_grant -> needs_reconnect."""
        tok = self._access
        if tok and tok[1] - self._clock() > REFRESH_SKEW_S:
            return tok[0]
        async with self._lock:
            tok = self._access
            if tok and tok[1] - self._clock() > REFRESH_SKEW_S:
                return tok[0]
            return await self._refresh()

    def invalidate_access(self) -> None:
        self._access = None

    async def _refresh(self) -> str:
        rt = self.secrets.get(self._key("refresh"))
        if not rt:
            self._state = "disconnected"
            raise MsAuthError("needs_reconnect", "Microsoft is not connected. Connect it in Settings.")
        try:
            cid = config.client_id()
            url = config.token_url(self.meta().get("authority"))
        except config.ConfigError as e:
            raise MsAuthError("config", str(e)) from None
        scopes = " ".join(config.scopes_for(()) + sorted(self.granted_scopes() - set(config.BASE_SCOPES)))
        status, body = await self._post(url, {"grant_type": "refresh_token", "client_id": cid,
                                              "refresh_token": rt, "scope": scopes})
        if status == 200 and body.get("access_token"):
            self._accept_tokens(body)
            return str(body["access_token"])
        err = classify_error(body, status)
        self._remember_failure(err)
        raise err

    def _remember_failure(self, err: MsAuthError) -> None:
        self._last_error = err.message
        if err.needs_reconnect:
            self._state = "needs_reconnect"
            self._access = None
        elif err.kind in ("admin_consent", "consent_required", "conditional_access", "config"):
            self._state = "degraded"
        elif err.kind == "network":
            self._state = "degraded"

    # -- lifecycle
    def status(self) -> dict:
        connected = self.is_connected()
        state = self._state if connected or self._state in ("connecting", "needs_reconnect") else "disconnected"
        if connected and state == "disconnected":
            state = "healthy"
        meta = self.meta() if connected else {}
        return {"state": state, "account": meta.get("account", ""), "scopes": meta.get("scopes", []),
                "authority": meta.get("authority", ""), "issued_at": meta.get("issued_at"),
                "last_error": self._last_error}

    def mark_needs_reconnect(self, message: str) -> None:
        self._state, self._last_error, self._access = "needs_reconnect", message, None

    async def disconnect(self) -> dict:
        """Forget the sign-in locally. Microsoft offers no revoke endpoint for public-client refresh tokens;
        the user can remove the app at https://myapps.microsoft.com (work/school) or
        https://account.live.com/consent/Manage (personal)."""
        self.secrets.delete(self._key("refresh"))
        self.secrets.delete(self._key("meta"))
        self._access, self._state, self._last_error = None, "disconnected", None
        return {"ok": True, "note": "Removed from IRIS. To revoke at Microsoft, remove the app at "
                                    "myapps.microsoft.com (work/school) or account.live.com/consent/Manage (personal)."}
