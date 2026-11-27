"""OAuth 2.0 installed-app flow: PKCE (S256), loopback redirect, and paste-back-URL mode.

Both modes use the same redirect URI (http://127.0.0.1:<port>/cb) and the same verifier/state,
so a session started on the hub can be finished either by the hub's own loopback listener
(browser on the hub machine) or by pasting the dead 127.0.0.1 URL the browser lands on when
consent happened on another device (the laptop). The state is always checked.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import http.server
import json
import secrets
import socket
import threading
import time
from dataclasses import dataclass, field
from urllib.parse import parse_qs, urlencode, urlparse

import httpx

from hub.connectors.google.config import Endpoints
from hub.connectors.google.errors import NeedsReconnect, OAuthError
from hub.connectors.google.redact import redact

SESSION_TTL_S = 600


@dataclass
class ClientSecret:
    client_id: str
    client_secret: str = ""

    @classmethod
    def load(cls, path) -> "ClientSecret":
        try:
            raw = json.loads(open(path, encoding="utf-8").read())
        except (OSError, ValueError) as e:
            raise OAuthError(f"client_secret.json is unreadable ({type(e).__name__}); download it again "
                             "from Google Cloud > Credentials.") from e
        block = raw.get("installed") or raw.get("web")
        if not isinstance(block, dict) or not block.get("client_id"):
            raise OAuthError("client_secret.json has no 'installed' OAuth client. Create the OAuth client "
                             "as type 'Desktop app' and download its JSON.")
        return cls(str(block["client_id"]), str(block.get("client_secret") or ""))


def pkce_pair() -> tuple[str, str]:
    verifier = base64.urlsafe_b64encode(secrets.token_bytes(48)).rstrip(b"=").decode()
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    return verifier, challenge


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


_DONE_HTML = (b"<html><body style='font-family:sans-serif'><h3>IRIS is connected to Google.</h3>"
              b"You can close this tab.</body></html>")


class _Loopback:
    """One-shot HTTP listener on 127.0.0.1 that captures the redirect's query string."""

    def __init__(self, port: int = 0) -> None:
        self.result: dict[str, str] | None = None
        self._event = threading.Event()
        outer = self

        class H(http.server.BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802
                u = urlparse(self.path)
                if u.path != "/cb":
                    self.send_response(404)
                    self.end_headers()
                    return
                q = {k: v[0] for k, v in parse_qs(u.query).items()}
                outer.result = q
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.end_headers()
                self.wfile.write(_DONE_HTML)
                outer._event.set()

            def log_message(self, *a):  # silence: the query string holds the auth code
                pass

        self._srv = http.server.HTTPServer(("127.0.0.1", port), H)
        self.port = self._srv.server_address[1]
        self._thread = threading.Thread(target=self._srv.serve_forever, name="google-oauth-loopback", daemon=True)
        self._thread.start()

    def wait(self, timeout: float) -> dict[str, str] | None:
        self._event.wait(timeout)
        return self.result

    def close(self) -> None:
        try:
            self._srv.shutdown()
            self._srv.server_close()
        except Exception:  # noqa: BLE001
            pass


@dataclass
class ConnectSession:
    state: str
    verifier: str
    redirect_uri: str
    scopes: list[str]
    capabilities: list[str]
    url: str
    created: float = field(default_factory=time.time)
    listener: _Loopback | None = None

    def expired(self, now: float | None = None) -> bool:
        return (time.time() if now is None else now) - self.created > SESSION_TTL_S

    def close(self) -> None:
        if self.listener:
            self.listener.close()
            self.listener = None


def start_session(secret: ClientSecret, endpoints: Endpoints, scopes: list[str], capabilities: list[str],
                  *, listen: bool = True, login_hint: str | None = None) -> ConnectSession:
    verifier, challenge = pkce_pair()
    state = secrets.token_urlsafe(24)
    listener = _Loopback() if listen else None
    port = listener.port if listener else free_port()
    redirect = f"http://127.0.0.1:{port}/cb"
    params = {
        "client_id": secret.client_id, "redirect_uri": redirect, "response_type": "code",
        "scope": " ".join(["openid", "email", *scopes]), "state": state,
        "code_challenge": challenge, "code_challenge_method": "S256",
        "access_type": "offline", "prompt": "consent", "include_granted_scopes": "true",
    }
    if login_hint:
        params["login_hint"] = login_hint
    return ConnectSession(state, verifier, redirect, list(scopes), list(capabilities),
                          f"{endpoints.auth}?{urlencode(params)}", listener=listener)


def parse_redirect(pasted: str) -> dict[str, str]:
    """Accept the full redirect URL, or just its query string, or 'code=..&state=..'."""
    text = (pasted or "").strip().strip("<>\"'")
    if not text:
        raise OAuthError("Nothing was pasted. Copy the whole address from the browser's address bar "
                         "(it starts with http://127.0.0.1).")
    query = urlparse(text).query if "?" in text or text.startswith("http") else text.lstrip("?")
    q = {k: v[0] for k, v in parse_qs(query).items()}
    if not q:
        raise OAuthError("That does not look like the redirect address. It should contain 'code=' and 'state='.")
    return q


def check_redirect(session: ConnectSession, q: dict[str, str]) -> str:
    """Validate state / error and return the authorization code."""
    if session.expired():
        raise OAuthError("This sign-in attempt expired. Start the connection again.")
    if not hmac.compare_digest(str(q.get("state", "")), session.state):
        raise OAuthError("The sign-in response did not match this attempt (state mismatch). "
                         "Start the connection again and paste the newest address.")
    if q.get("error"):
        err = q["error"]
        if err == "access_denied":
            raise OAuthError("Google sign-in was cancelled or denied.")
        raise OAuthError(f"Google refused the sign-in ({redact(err)[:80]}).")
    code = q.get("code")
    if not code:
        raise OAuthError("The sign-in response had no authorization code.")
    return code


def _token_error(resp: httpx.Response) -> tuple[str, str]:
    try:
        j = resp.json()
        return str(j.get("error", "")), str(j.get("error_description", ""))
    except ValueError:
        return "", ""


def _post_token(http: httpx.Client, endpoints: Endpoints, data: dict) -> httpx.Response:
    from hub.connectors.egress import check_url
    check_url(endpoints.token)
    try:
        return http.post(endpoints.token, data=data)
    except httpx.HTTPError as e:
        raise OAuthError(f"Could not reach Google to finish sign-in ({type(e).__name__}).") from e


def exchange_code(http: httpx.Client, endpoints: Endpoints, secret: ClientSecret, session: ConnectSession,
                  code: str) -> dict:
    data = {"grant_type": "authorization_code", "code": code, "code_verifier": session.verifier,
            "redirect_uri": session.redirect_uri, "client_id": secret.client_id}
    if secret.client_secret:
        data["client_secret"] = secret.client_secret
    resp = _post_token(http, endpoints, data)
    if resp.status_code != 200:
        err, desc = _token_error(resp)
        raise OAuthError(f"Google rejected the sign-in code ({redact(err or resp.status_code)}"
                         f"{': ' + redact(desc)[:120] if desc else ''}).")
    return resp.json()


def refresh_access(http: httpx.Client, endpoints: Endpoints, secret: ClientSecret, refresh_token: str) -> dict:
    data = {"grant_type": "refresh_token", "refresh_token": refresh_token, "client_id": secret.client_id}
    if secret.client_secret:
        data["client_secret"] = secret.client_secret
    try:
        from hub.connectors.egress import check_url
        check_url(endpoints.token)
        resp = http.post(endpoints.token, data=data)
    except httpx.HTTPError as e:
        from hub.connectors.google.errors import ApiFailure
        raise ApiFailure(f"Could not reach Google to refresh the sign-in ({type(e).__name__}).",
                         retriable=True) from e
    if resp.status_code == 200:
        return resp.json()
    err, _ = _token_error(resp)
    if err in ("invalid_grant", "invalid_client", "unauthorized_client") or resp.status_code in (400, 401):
        raise NeedsReconnect("Google needs you to sign in again (the saved sign-in expired or was revoked).")
    from hub.connectors.google.errors import ApiFailure
    raise ApiFailure(f"Google could not refresh the sign-in (HTTP {resp.status_code}).",
                     status=resp.status_code, retriable=resp.status_code >= 500 or resp.status_code == 429)


def revoke_token(http: httpx.Client, endpoints: Endpoints, token: str) -> bool:
    """Best effort. True when Google acknowledged (200) or the token was already invalid (400)."""
    try:
        from hub.connectors.egress import check_url
        check_url(endpoints.revoke)
        resp = http.post(endpoints.revoke, data={"token": token})
    except httpx.HTTPError:
        return False
    return resp.status_code in (200, 400)


def id_token_email(id_token: str | None) -> str:
    """Display label only: the unverified email claim of the id_token."""
    try:
        payload = (id_token or "").split(".")[1]
        data = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
        email = data.get("email", "")
        return email if isinstance(email, str) else ""
    except Exception:  # noqa: BLE001 - label only
        return ""
