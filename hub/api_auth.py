"""Who is calling? Credential resolution shared by REST and WebSocket auth.

hub/auth.py keeps the transport rules (origins, tarpit, first-frame handling); this module
decides whether a presented bearer string is acceptable and as whom:

* the legacy shared ``IRIS_TOKEN``  -> owner principal with every scope (``legacy``)
* an OAuth access token (``iat1.``) -> that grant's principal and scopes (``oauth``)
* no token, dev mode, loopback peer -> owner principal (``dev``)
* a direct loopback request on the hub machine, no credential -> owner principal (``local``, see is_local_owner)

``IRIS_AUTH_MODE=oauth_only`` switches the legacy token off except from loopback peers and for
the owner endpoints (approval page login, ``/api/oauth/*``), which is how the owner bootstraps.
"""
from __future__ import annotations

import logging
import os
from dataclasses import dataclass

from fastapi import HTTPException, Request

from hub import auth
from hub.oauth import service, store, tokens

SCOPES = ("client", "agent", "admin", "edge")
MODE_HYBRID = "hybrid"
MODE_OAUTH_ONLY = "oauth_only"

log = logging.getLogger("iris.auth")


@dataclass(frozen=True)
class Principal:
    user_id: str | None
    role: str                      # owner | member
    scopes: frozenset
    via: str                       # legacy | oauth | dev
    grant_id: str | None = None
    grant_name: str | None = None
    expires: float | None = None       # access token expiry (oauth only)
    secret_fp: str | None = None       # hub secret the token was verified under (oauth only)
    grant_kind: str | None = None      # the grant's SERVER-SIDE kind (oauth_grants.kind), never the device-chosen name
    component: str | None = None       # the grant's SERVER-SIDE component (app|agent|voice|edge); voice never approves anything

    @property
    def kind(self) -> str:
        """Credential kind decided at authentication time: owner (shared token / dev loopback), admin_client (an OAuth
        client grant holding the admin scope), client (no admin), agent, or whatever other grant kind is stored."""
        if self.via in ("legacy", "dev"):
            return "owner"
        gk = (self.grant_kind or "").lower()
        if gk == "client":
            return "admin_client" if "admin" in self.scopes else "client"
        return gk or "client"

    def allows(self, scope: str) -> bool:
        return scope_allows(self.scopes, scope)


def scope_allows(have: frozenset | set, need: str) -> bool:
    """``admin`` implies ``client``; ``agent`` stands alone (an agent token is not a UI token)."""
    if need == "client":
        return bool(have & {"client", "admin"})
    return need in have


def auth_mode() -> str:
    raw = os.environ.get("IRIS_AUTH_MODE", "").strip().lower().replace("-", "_")
    return MODE_OAUTH_ONLY if raw == MODE_OAUTH_ONLY else MODE_HYBRID


def legacy_permitted(conn, owner_endpoint: bool = False) -> bool:
    """May the shared IRIS_TOKEN be used on this request?"""
    if auth_mode() != MODE_OAUTH_ONLY:
        return True
    return owner_endpoint or (auth.is_loopback_peer(conn) and auth.host_allowed(conn))


def pwa_legacy_on() -> bool:
    """``IRIS_PWA_LEGACY=on`` re-allows the shared owner token from the installed web app's origin (default off)."""
    return os.environ.get("IRIS_PWA_LEGACY", "").strip().lower() in ("on", "1", "true", "yes")


def from_pwa_origin(conn) -> bool:
    """Is this request from a browser page on IRIS_PUBLIC_ORIGIN (where the installed web app lives)?

    Browsers always send ``Origin`` on WebSocket and POST requests, and ``Sec-Fetch-Site`` on everything (page
    script cannot set either). Native clients, the CLI and agents send neither, so a token client reaching the
    hub through the same ``tailscale serve`` name is not mistaken for the PWA."""
    public = auth._public_origin()
    if not public:
        return False
    origin = conn.headers.get("origin")
    if origin is not None:
        return origin == public[0]
    host = (conn.headers.get("host") or "").lower()
    return conn.headers.get("sec-fetch-site") == "same-origin" and host == public[0].split("://", 1)[1].lower()


# --- local owner (the hub machine itself) -----------------------------------------------------
# Someone who can open a socket from loopback on the hub machine can read hub/.env anyway, so such a caller is the
# owner with zero typing. Every signal that the request did NOT originate on this machine's own loopback turns it
# off: a non-loopback peer, a Host header that is not a loopback name (DNS rebinding), any proxy/forwarding header
# (tailscale serve, a reverse proxy or a tunnel terminate on loopback but carry a remote user), or a browser Origin
# that is not a loopback page (a web page in the owner's browser, incl. sandboxed "null"/file origins).
_LOCAL_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})
_FORWARD_HEADERS = ("forwarded", "x-forwarded-for", "x-forwarded-host", "x-forwarded-proto", "x-forwarded-port",
                    "x-forwarded-server", "x-real-ip", "via", "cf-connecting-ip", "true-client-ip", "x-client-ip",
                    "tailscale-user-login", "tailscale-user-name", "tailscale-user-profile-pic")


def local_owner_enabled() -> bool:
    """``IRIS_LOCAL_OWNER=off`` disables the loopback owner shortcut (then loopback needs the token like anyone)."""
    return os.environ.get("IRIS_LOCAL_OWNER", "").strip().lower() not in ("off", "0", "false", "no")


def _host_name(raw: str) -> str:
    raw = raw.strip().lower()
    if raw.startswith("["):
        return raw[1:raw.find("]")] if "]" in raw else raw
    return raw.rsplit(":", 1)[0] if raw.count(":") == 1 else raw


def _origin_is_local_page(origin: str) -> bool:
    from urllib.parse import urlparse
    try:
        u = urlparse(origin)
    except ValueError:
        return False
    return u.scheme in ("http", "https") and (u.hostname or "").lower() in _LOCAL_HOSTS


LOCAL_HEADER = "x-iris-local"
LOCAL_COOKIE = "iris_local_owner"
_secret_cache: dict = {}
_browser_code: dict = {"code": None, "expires": 0.0}


def local_secret() -> str | None:
    """The same-user proof: the contents of the owner-only ``local_owner.key`` in the hub data dir (created at hub
    start). Without a readable secret the local-owner shortcut is OFF, so a bare loopback request is just a
    request: any local process can connect to 127.0.0.1, but only the owner's own account can read this file."""
    from hub import paths
    path = paths.local_owner_file()
    key = str(path)
    try:
        mtime = path.stat().st_mtime_ns
    except OSError:
        _secret_cache.pop(key, None)
        return None
    hit = _secret_cache.get(key)
    if hit and hit[0] == mtime:
        return hit[1]
    try:
        value = path.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    value = value if len(value) >= 32 else None
    _secret_cache[key] = (mtime, value)
    return value


BROWSER_CODE_TTL = 600.0     # the one-time console link works for 10 minutes
SESSION_TTL = 12 * 3600.0
_sessions: dict[str, tuple[float, str]] = {}   # random cookie token -> (expiry, secret fingerprint it was minted under)


def secret_fingerprint(secret: str) -> str:
    """The key's generation: changes when local_owner.key is rotated, which ends every local session and socket."""
    import hashlib
    return hashlib.sha256(b"iris-local-owner-gen|" + secret.encode()).hexdigest()[:16]


def cookie_name() -> str:
    """Port-bound (cookies are shared across ports of one host): ``iris_local_owner_<hub port>``."""
    return f"{LOCAL_COOKIE}_{os.environ.get('HUB_PORT') or auth._default_port()}"


def link_file():
    from hub import paths
    return paths.local_owner_file().with_name("local_owner_link.txt")


def link_ttl(env=None) -> float:
    """Lifetime of the one-time browser link: 10 minutes. ``IRIS_LOCAL_LINK_TTL_S`` (minimum 5 s) shortens it for tests
    and QA, and is IGNORED unless ``IRIS_ISOLATED=1`` or running under pytest, so it can never weaken a real hub."""
    e = os.environ if env is None else env
    raw = (e.get("IRIS_LOCAL_LINK_TTL_S") or "").strip()
    if raw and ((e.get("IRIS_ISOLATED") or "").strip().lower() in ("1", "true", "yes", "on") or "PYTEST_CURRENT_TEST" in e):
        try:
            return max(5.0, min(float(raw), BROWSER_CODE_TTL))
        except ValueError:
            pass
    return BROWSER_CODE_TTL


def new_browser_code() -> str:
    """One-time code (10 min, single use) for opening the hub UI in a browser on this machine."""
    import secrets
    import time
    _browser_code["code"] = secrets.token_urlsafe(16)
    _browser_code["expires"] = time.monotonic() + link_ttl()
    return _browser_code["code"]


def drop_browser_code() -> None:
    _browser_code["code"] = None
    try:
        link_file().unlink(missing_ok=True)
    except OSError:
        pass


def consume_browser_code(supplied: object) -> tuple[str, float] | None:
    """If ``supplied`` is the pending, unexpired one-time code (constant time), burn it (and its link file) and
    return ``(random session token, lifetime seconds)``. The token is random and held server-side."""
    import hmac
    import secrets
    import time
    code, secret = _browser_code.get("code"), local_secret()
    if not code or not secret or not isinstance(supplied, str):
        return None
    if time.monotonic() > _browser_code.get("expires", 0):
        drop_browser_code()
        return None
    if not hmac.compare_digest(supplied.encode(), code.encode()):
        return None
    drop_browser_code()
    now = time.monotonic()
    for k in [k for k, (exp, _fp) in _sessions.items() if exp <= now]:
        _sessions.pop(k, None)
    token = secrets.token_urlsafe(32)
    _sessions[token] = (now + SESSION_TTL, secret_fingerprint(secret))
    return token, SESSION_TTL


def _local_proof_kind(conn, secret: str) -> str | None:
    """``"header"`` (X-IRIS-Local: the caller read the key file), ``"cookie"`` (browser session) or None."""
    import hmac
    import time
    sent = conn.headers.get(LOCAL_HEADER)
    if sent is not None and hmac.compare_digest(sent.strip().encode(), secret.encode()):
        return "header"
    cookie = conn.cookies.get(cookie_name()) if hasattr(conn, "cookies") else None
    entry = _sessions.get(cookie) if cookie else None
    if entry is None:
        return None
    exp, fp = entry
    if exp <= time.monotonic() or fp != secret_fingerprint(secret):
        _sessions.pop(cookie, None)
        return None
    return "cookie"


def _has_local_proof(conn, secret: str) -> bool:
    return _local_proof_kind(conn, secret) is not None


def _origin_is_hub_page(origin: str) -> bool:
    """A loopback page served by THIS hub (same port). Cookies ignore ports, so any other localhost web server
    (a dev server, another app) shares the browser session cookie and must not ride it."""
    from urllib.parse import urlparse
    try:
        u = urlparse(origin)
        port = u.port
    except ValueError:
        return False
    want = int(os.environ.get("HUB_PORT") or auth._default_port())
    return u.scheme in ("http", "https") and (u.hostname or "").lower() in _LOCAL_HOSTS and (port or (443 if u.scheme == "https" else 80)) == want


def is_local_owner(conn) -> bool:
    """True only for a direct, same-machine request that ALSO proves it can read the owner-only secret file
    (header ``X-IRIS-Local`` for native clients, or the cookie from the one-time ``/local-owner?code=`` visit)."""
    if not local_owner_enabled() or not auth.is_loopback_peer(conn):
        return False
    secret = local_secret()
    kind = _local_proof_kind(conn, secret) if secret is not None else None
    if kind is None:
        return False
    headers = conn.headers
    if _host_name(headers.get("host") or "") not in _LOCAL_HOSTS:
        return False
    if any(h in headers for h in _FORWARD_HEADERS) or any(k.lower().startswith("x-forwarded-") for k in headers.keys()):
        return False
    origin = headers.get("origin")
    if origin is not None and not _origin_is_local_page(origin):
        return False
    if kind == "cookie" and origin is not None and not _origin_is_hub_page(origin):
        return False  # SEC-R5-01: the browser cookie only counts for this hub's own pages, not other localhost ports
    if headers.get("sec-fetch-site", "same-origin") not in ("same-origin", "none"):
        return False
    return True


def local_owner_principal(conn) -> "Principal | None":
    if not is_local_owner(conn):
        return None
    secret = local_secret()
    return Principal(None, "owner", frozenset(SCOPES), "local", secret_fp=secret_fingerprint(secret) if secret else None)


def _owner_principal(via: str) -> Principal:
    # user_id stays None: it is resolved lazily (store.get_owner_id) by the few callers that
    # need it, so ordinary legacy-token requests never touch the OAuth tables.
    return Principal(None, "owner", frozenset(SCOPES), via)


def dev_principal() -> Principal:
    return _owner_principal("dev")


def verify_access(token: object) -> Principal | None:
    """A Principal for a valid, unexpired, unrevoked OAuth access token; else None."""
    payload = tokens.verify_access_token(token)
    if payload is None:
        return None
    grant = service.grant_valid(str(payload.get("g", "")))
    if grant is None:
        return None
    store.touch_grant(grant["id"])
    scopes = frozenset(str(payload.get("s", "")).split()) & frozenset(grant["scope"].split())
    return Principal(grant["user_id"], "owner", scopes, "oauth", grant["id"], grant["name"],
                     float(payload["e"]), tokens.secret_fingerprint(), grant.get("kind"), grant.get("component"))


def principal_still_valid(principal: Principal | None) -> bool:
    """Re-check a principal that authenticated earlier (a long-lived socket): the access token has
    not expired, the grant is not revoked, and the hub secret has not been rotated since."""
    if principal is None:
        return False
    if principal.via == "local":  # rotating local_owner.key (a new generation) ends every local session and socket
        secret = local_secret()
        return secret is not None and principal.secret_fp == secret_fingerprint(secret)
    if principal.via != "oauth":
        return True
    try:
        return (principal.expires is not None and principal.expires > store.now()
                and principal.secret_fp == tokens.secret_fingerprint()
                and service.grant_valid(principal.grant_id or "") is not None)
    except Exception:  # noqa: BLE001 - fail closed
        log.exception("principal re-validation failed")
        return False


def resolve_bearer(supplied: object, conn, scope: str, owner_endpoint: bool = False, approval_login: bool = False):
    """Return ``(principal, failure)``; failure is '' on success, else 'bad' / 'scope' / 'legacy_disabled'.

    The installed web app's origin never gets the shared owner token (D10; IRIS_PWA_LEGACY=on overrides): a phone
    holds only a per-device grant. ``approval_login`` (the owner typing the token into /oauth/device) is the one
    browser use left."""
    expected = auth.get_token()
    if isinstance(supplied, str) and supplied:
        if expected and auth._accept(supplied, expected):
            if not approval_login and not pwa_legacy_on() and from_pwa_origin(conn):
                return None, "legacy_disabled"
            if legacy_permitted(conn, owner_endpoint):
                return _owner_principal("legacy"), ""
            return None, "legacy_disabled"
        if supplied.startswith(tokens.ACCESS_PREFIX):
            principal = verify_access(supplied)
            if principal is not None:
                return (principal, "") if principal.allows(scope) else (None, "scope")
    return None, "bad"


# F6-2: settings that govern the Tool Forge or what it (and the dev / serial tools) may touch. Writing them needs the same
# credential the /api/forge routes demand (``forge.api.owner_ok``): voice / edge / agent / phone components are refused.
FORGE_GOVERNING_KEYS = frozenset({
    "forge_enabled", "forge_max_tier", "forge_drafts_per_day", "forge_test_runs_per_day", "forge_sandbox_s_per_day",
    "forge_proposals_enabled", "forge_proposals_per_day", "dev_projects", "serial_allowed_ports",
    # Wave 6 foundation: programs the toolchain runner starts, WoL targets, sqlite files, branches git_write may commit on, and the
    # contact string sent to public APIs (it widens what leaves the machine)
    "hw_toolchains", "wol_devices", "sqlite_allowed", "git_write_allow_branches", "public_api_contact"})


def require_admin_for(request: Request, keys) -> None:
    """403 unless the caller holds ``admin`` when ``keys`` is non-empty (used by settings writers)."""
    if not keys:
        return
    principal = getattr(request.state, "principal", None)
    if principal is None or not principal.allows("admin"):
        raise HTTPException(status_code=403, detail="Changing " + ", ".join(sorted(keys)) + " needs the admin scope")
    if not can_write_autonomy(principal):
        raise HTTPException(status_code=403, detail="This credential cannot change autonomy settings")
    if FORGE_GOVERNING_KEYS & set(keys):
        from hub.forge.api import owner_ok           # lazy: hub.forge.api imports this module
        if not owner_ok(principal):
            raise HTTPException(status_code=403, detail="This credential cannot change the Tool Forge settings")


async def require_admin_auth(request: Request) -> None:
    """Route dependency: the caller must hold the ``admin`` scope (owner token or an admin grant).

    Runs after ``auth.require_api_auth`` (which every /api route already carries and which
    stores the principal on ``request.state``); an agent or plain client token gets 403.
    """
    principal = getattr(request.state, "principal", None)
    if principal is None:
        await auth.require_api_auth(request)
        principal = getattr(request.state, "principal", None)
    if principal is None or not principal.allows("admin"):
        raise HTTPException(status_code=403, detail="This action needs the admin scope")


# Credential kinds that may change autonomy state (approve, grant, accept goals, enable rules, promote memory, toggle the
# executor). Allow-list, not a deny-list of names: web / phone / shortcut / agent and anything unknown are read-only at most.
AUTONOMY_WRITER_KINDS = frozenset({"owner", "local_owner", "admin_client"})


def can_write_autonomy(principal: "Principal | None") -> bool:
    return principal is not None and principal.allows("admin") and getattr(principal, "kind", "") in AUTONOMY_WRITER_KINDS


def can_read_sensitive(principal: "Principal | None") -> bool:
    """READ access to sensitive memory text: every writer, plus the hub PC's own local sign-in (``via == "local"``),
    which is not a writer. It gates reads only: never use it to allow a change of any kind."""
    return can_write_autonomy(principal) or (principal is not None and principal.via == "local"
                                             and principal.allows("admin"))


async def require_sensitive_read(request: Request) -> None:
    """Dependency for a read that carries sensitive text (the privacy export): admin scope AND ``can_read_sensitive``."""
    await require_admin_auth(request)
    if not can_read_sensitive(getattr(request.state, "principal", None)):
        raise HTTPException(status_code=403, detail="This credential cannot read sensitive memory")


async def require_autonomy_writer(request: Request) -> None:
    """The ONE dependency for every autonomy write route: admin scope AND a writer credential kind."""
    await require_admin_auth(request)
    if not can_write_autonomy(getattr(request.state, "principal", None)):
        raise HTTPException(status_code=403, detail="This credential cannot change autonomy settings")
