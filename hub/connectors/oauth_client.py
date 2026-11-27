"""Small OAuth 2.0 client helpers shared by connectors: device flow (RFC 8628), loopback / paste-back-URL flow
with PKCE (RFC 7636), refresh and revoke. Pure HTTP via httpx; pass ``http`` (an httpx.AsyncClient) to point it
at a fake server in tests. Errors map onto the typed connector errors, with no provider text echoed back.
"""
from __future__ import annotations

import base64
import hashlib
import secrets
import time
from dataclasses import dataclass
from urllib.parse import parse_qs, urlencode, urlparse

import httpx

from hub.connectors.base import ConnectorError, NeedsReconnect, RateLimited, Unavailable

TIMEOUT = 15.0


@dataclass
class Pkce:
    verifier: str
    challenge: str
    state: str


def new_pkce() -> Pkce:
    verifier = secrets.token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    return Pkce(verifier, challenge, secrets.token_urlsafe(24))


def authorize_url(auth_endpoint: str, *, client_id: str, redirect_uri: str, scopes: list[str], pkce: Pkce,
                  extra: dict | None = None) -> str:
    q = {"response_type": "code", "client_id": client_id, "redirect_uri": redirect_uri, "scope": " ".join(scopes),
         "state": pkce.state, "code_challenge": pkce.challenge, "code_challenge_method": "S256", **(extra or {})}
    return auth_endpoint + ("&" if "?" in auth_endpoint else "?") + urlencode(q)


def parse_redirect(pasted: str, expected_state: str) -> str:
    """Paste-back flow: the user copies the dead ``http://127.0.0.1/...?code=..&state=..`` URL from the browser.
    Returns the code; raises ConnectorError (without echoing the pasted text) when it is wrong."""
    try:
        q = parse_qs(urlparse(pasted.strip()).query)
    except ValueError:
        raise ConnectorError("that does not look like the address from the browser", code="bad_redirect") from None
    if q.get("error"):
        raise ConnectorError("the sign-in was cancelled or refused", code="access_denied")
    if not secrets.compare_digest(q.get("state", [""])[0], expected_state):
        raise ConnectorError("that address belongs to a different sign-in attempt; start again", code="bad_state")
    code = q.get("code", [""])[0]
    if not code:
        raise ConnectorError("the address has no sign-in code", code="bad_redirect")
    return code


def _map_error(resp: httpx.Response) -> ConnectorError:
    try:
        body = resp.json()
    except ValueError:
        body = {}
    err = str(body.get("error", "")) if isinstance(body, dict) else ""
    if resp.status_code == 429:
        try:
            ra = float(resp.headers.get("retry-after", "30"))
        except ValueError:
            ra = 30.0
        return RateLimited("the provider asked IRIS to slow down", ra)
    if err in ("invalid_grant", "invalid_token", "unauthorized_client") or resp.status_code == 401:
        return NeedsReconnect("sign-in expired or was revoked")
    if resp.status_code >= 500:
        return Unavailable("the provider is having trouble right now")
    if err == "authorization_pending":
        return ConnectorError("waiting for you to approve the sign-in", code="pending")
    if err == "slow_down":
        return ConnectorError("polling too fast; waiting", code="pending")
    if err in ("access_denied", "expired_token"):
        return ConnectorError("the sign-in was refused or timed out; start again", code=err)
    return ConnectorError("the provider rejected the request", code="error")


async def _post(http: httpx.AsyncClient | None, url: str, data: dict) -> dict:
    from hub.connectors.egress import check_url
    check_url(url)
    owns = http is None
    client = http or httpx.AsyncClient(timeout=TIMEOUT)
    try:
        resp = await client.post(url, data=data)
    except httpx.HTTPError as e:
        raise Unavailable("could not reach the provider") from e
    finally:
        if owns:
            await client.aclose()
    if resp.status_code >= 400:
        raise _map_error(resp)
    try:
        body = resp.json()
    except ValueError:
        return {}
    return body if isinstance(body, dict) else {}


async def device_start(endpoint: str, client_id: str, scopes: list[str], http=None) -> dict:
    return await _post(http, endpoint, {"client_id": client_id, "scope": " ".join(scopes)})


async def device_poll(token_endpoint: str, client_id: str, device_code: str, http=None) -> dict:
    """One poll. Raises ConnectorError(code='pending') while the user has not approved yet."""
    return await _post(http, token_endpoint, {
        "client_id": client_id, "device_code": device_code,
        "grant_type": "urn:ietf:params:oauth:grant-type:device_code"})


async def exchange_code(token_endpoint: str, *, client_id: str, code: str, redirect_uri: str, verifier: str,
                        client_secret: str = "", http=None) -> dict:
    data = {"grant_type": "authorization_code", "client_id": client_id, "code": code,
            "redirect_uri": redirect_uri, "code_verifier": verifier}
    if client_secret:
        data["client_secret"] = client_secret
    return await _post(http, token_endpoint, data)


async def refresh(token_endpoint: str, *, client_id: str, refresh_token: str, client_secret: str = "",
                  http=None) -> dict:
    """Returns the token response. The caller must persist a rotated ``refresh_token`` BEFORE using the access
    token (hub.connectors.health.refresh_with_backoff serialises this per connector)."""
    data = {"grant_type": "refresh_token", "client_id": client_id, "refresh_token": refresh_token}
    if client_secret:
        data["client_secret"] = client_secret
    return await _post(http, token_endpoint, data)


async def revoke(endpoint: str, token: str, http=None) -> bool:
    """Best effort: True when the provider accepted the revocation."""
    try:
        await _post(http, endpoint, {"token": token})
        return True
    except ConnectorError:
        return False


def expires_at(token_response: dict, skew: int = 60) -> float:
    try:
        return time.time() + max(0, int(token_response.get("expires_in", 3600)) - skew)
    except (TypeError, ValueError):
        return time.time() + 1800
