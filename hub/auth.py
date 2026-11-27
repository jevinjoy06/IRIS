"""IRIS hub authentication, origin checking and rate limiting.

How a client authenticates
--------------------------
OAuth device grants (docs/AUTH.md) are the preferred credential: a client may present an access
token (``iat1.<...>``) anywhere the shared token below is accepted, subject to scope (``client`` for
/ws and /api/*, ``agent`` for /ws/agent, ``admin`` for grant management); see hub/api_auth.py.
``IRIS_AUTH_MODE=oauth_only`` restricts the shared token to loopback and the owner endpoints.

The legacy credential: the hub and every client share one secret, ``IRIS_TOKEN``. Set it in
``hub/.env`` (hub side) and as ``hub_token`` in each client's ``config.json``.
Generate one with::

    python -c "import secrets;print(secrets.token_urlsafe(32))"

WebSockets (``/ws`` and ``/ws/agent``) - any ONE of:

1. FIRST FRAME (recommended; keeps the token out of URLs and access logs).
   Right after the socket opens, send, within 5 seconds::

       {"type": "auth", "token": "<IRIS_TOKEN>"}

   The hub consumes this frame; it does not reply on success. Send your normal
   messages (``register_device`` etc.) after it.
2. QUERY PARAMETER: connect to ``ws://host:7865/ws?token=<IRIS_TOKEN>``.
   (The hub redacts ``token=`` from uvicorn access logs, but proxies may not.)
3. HEADER (native clients only; browsers cannot set WS headers):
   ``Authorization: Bearer <IRIS_TOKEN>`` on the upgrade request.

On failure the hub closes the socket with code 4401 and no explanation.
Code 4403 means a disallowed browser Origin; 4429 means too many concurrent unauthenticated sockets from one peer.

Failed-auth handling: there is no lockout. A correct token always authenticates,
from any peer, whatever its failure history. Brute force is infeasible because
the token carries 256 bits of entropy (a configured token shorter than 32 characters makes the hub refuse to start; see validate_token_config) (``token_urlsafe(32)``); on top of that each
peer's failed attempts are answered after an escalating delay (0.2 s doubling to
a 3 s cap, 1 s for same-machine peers; failures decay after a quiet minute), so
guessing is slow and costs only the attacker. At most 8 unauthenticated
websockets per peer may be open at once (4429 beyond that), and the 5 s
first-frame timeout stays. Authenticated /ws traffic keeps its per-connection
message cap.
"""
import asyncio
import hmac
import json
import logging
import os
from urllib.parse import urlparse
import re
import time
from collections import deque

from fastapi import HTTPException, Request, WebSocket

log = logging.getLogger("iris.auth")

AUTH_TIMEOUT_SECONDS = 5.0
CLOSE_UNAUTHORIZED = 4401
CLOSE_FORBIDDEN_ORIGIN = 4403
CLOSE_RATE_LIMITED = 4429

# Failed-auth tarpit. There is NO lockout and NO global counter: a correct token
# always authenticates from any peer, so nobody can degrade service for valid
# clients. Brute force is infeasible because of the token's entropy
# (token_urlsafe(32) = 256 bits); the tarpit only makes guessing slower and costs
# the attacker, never the user. Each peer's FAILED attempts are answered after an
# escalating delay (0.2 s, 0.4 s, ... capped); failures decay after a quiet minute.
TARPIT_BASE_SECONDS = 0.2
TARPIT_CAP_SECONDS = 3.0
TARPIT_CAP_LOOPBACK_SECONDS = 1.0   # same-machine peers: shorter cap
FAIL_DECAY_SECONDS = 60.0
# Sockets that are waiting on a first auth frame (not ones that already passed a
# header/query token) are counted per peer so idle sockets cannot exhaust
# connections. Non-loopback peers: hard cap. Loopback peers: a larger cap, and a
# shorter first-frame timeout once more than MAX_UNAUTH_CONNS_PER_PEER are waiting,
# so a local flood cannot starve valid local clients.
MAX_UNAUTH_CONNS_PER_PEER = 8
MAX_UNAUTH_CONNS_LOOPBACK = 32
AUTH_TIMEOUT_CROWDED_SECONDS = 2.0
# Parallel bad attempts from one peer queue behind a per-peer lock (so the tarpit
# cannot be bypassed with concurrency); beyond this queue length a bad attempt is
# refused fast. A valid token never touches the lock.
MAX_TARPIT_QUEUE = 4
# A shared secret shorter than this is a misconfiguration (the brute-force defence
# is the token's entropy): the hub falls back to loopback-only dev behaviour.
MIN_TOKEN_CHARS = 32

# Per-connection message cap on /ws.
MSG_LIMIT = 30
MSG_WINDOW_SECONDS = 10.0

_LOOPBACK = ("127.0.0.1", "::1", "::ffff:127.0.0.1")

_failures: dict[str, dict] = {}         # peer -> {"n": consecutive failures, "last": t}
_unauth_conns: dict[str, int] = {}      # peer -> sockets waiting on a first auth frame
_tarpit_locks: dict[str, asyncio.Lock] = {}
_tarpit_waiters: dict[str, int] = {}
_warned_dev_mode = False
_sleep = asyncio.sleep                  # injectable for tests
TEST_SLEPT: list = []                   # tests record requested delays here


def _default_port() -> int:
    from hub import paths
    return paths.default_port()


def get_token() -> str:
    """The configured shared secret ('' if unset). Read lazily from the env."""
    return os.environ.get("IRIS_TOKEN", "").strip()


def validate_token_config() -> None:
    """Refuse to start with a weak shared secret.

    Unset IRIS_TOKEN keeps the loopback-only dev behaviour; a token that IS set but
    shorter than MIN_TOKEN_CHARS is a misconfiguration (the brute-force defence is
    the token's entropy) and must never silently become "no auth", so it raises.
    """
    token = get_token()
    if token and len(token) < MIN_TOKEN_CHARS:
        from hub import paths
        src = paths.token_source()
        where = ("taken from the PROCESS ENVIRONMENT, which overrides the env file; unset it or fix the shell/launcher"
                 if src == "process environment" else f"taken from the {src}")
        raise RuntimeError(
            f"IRIS_TOKEN ({where}) is only {len(token)} characters (minimum {MIN_TOKEN_CHARS}); refusing to "
            "start with a weak shared secret. Generate a strong one with: "
            'python -c "import secrets;print(secrets.token_urlsafe(32))" '
            "and put it in hub/.env (and each client's hub_token)."
        )
    if token:
        why = token_weakness(token)
        if why:
            log.warning("IRIS_TOKEN %s: it looks human-chosen. The public identity challenge is therefore answered "
                        "without it (so it cannot be dictionary-attacked offline) and paired devices should be used; "
                        "generate a random one with: python -c \"import secrets;print(secrets.token_urlsafe(32))\"", why)


def token_weakness(token: str) -> str | None:
    """Why ``token`` is a poor shared secret even though it is long enough, or None. A rough check for the human-chosen /
    patterned secrets an offline dictionary run recovers (SA-AUTH-03): few distinct characters, a repeated 8-character
    chunk (pattern, keyboard walk, a passphrase repeated to reach the minimum) or low total character entropy. Anything
    from ``secrets.token_urlsafe(32)`` / ``token_hex(16+)`` passes with a wide margin."""
    import math
    t = token or ""
    if len(t) < MIN_TOKEN_CHARS:
        return f"shorter than {MIN_TOKEN_CHARS} characters"
    if len(set(t)) < 10:
        return "uses fewer than 10 distinct characters"
    if any(t.count(t[i:i + 8]) > 1 for i in range(len(t) - 7)):
        return "repeats a chunk of itself (patterned, not random)"
    counts = {c: t.count(c) for c in set(t)}
    bits = -sum(n * math.log2(n / len(t)) for n in counts.values())
    if bits < 100:
        return "has too little character entropy to be random"
    return None


def token_is_strong(token: str) -> bool:
    return token_weakness(token) is None


def token_source_line() -> str:
    """One startup log line: where the token came from and how long it is. NEVER the value."""
    from hub import paths
    token = get_token()
    if not token:
        return "IRIS_TOKEN: not set (loopback-only dev mode)"
    return f"IRIS_TOKEN: source={paths.token_source()}, length={len(token)}"


def reset_state() -> None:
    """Clear limiter state and the one-time warning (used by tests)."""
    global _warned_dev_mode
    _failures.clear()
    _unauth_conns.clear()
    _tarpit_locks.clear()
    _tarpit_waiters.clear()
    _warned_dev_mode = False


def tokens_match(supplied: object, expected: str) -> bool:
    """Constant-time comparison. Never raises; non-str input never matches."""
    if not isinstance(supplied, str) or not expected:
        return False
    return hmac.compare_digest(supplied.encode("utf-8"), expected.encode("utf-8"))


def _accept(supplied: object, expected: str) -> bool:
    """tokens_match, but a weak secret (set after startup) fails closed."""
    matched = tokens_match(supplied, expected)
    return matched and len(expected) >= MIN_TOKEN_CHARS


def _peer(conn) -> str:
    client = getattr(conn, "client", None)
    return client.host if client is not None else "unknown"


def is_loopback_peer(conn) -> bool:
    client = getattr(conn, "client", None)
    return client is not None and client.host in _LOOPBACK


def host_allowed(conn) -> bool:
    """Dev-mode DNS-rebinding guard: the Host header must name this machine.

    A malicious web page can rebind its own hostname to 127.0.0.1 and reach a
    loopback-trusting server from the victim's browser; the browser still sends
    the attacker's hostname in Host, so pinning Host to loopback names (plus
    the configured HUB_HOST) closes that path.
    """
    raw = (conn.headers.get("host") or "").strip().lower()
    if raw.startswith("["):
        host = raw[1:raw.find("]")] if "]" in raw else raw
    else:
        host = raw.rsplit(":", 1)[0] if raw.count(":") == 1 else raw
    allowed = {"localhost", "127.0.0.1", "::1",
               os.environ.get("HUB_HOST", "127.0.0.1").strip().lower()}
    return host in allowed


def _host_only(raw: str) -> str:
    raw = (raw or "").strip().lower()
    if raw.startswith("["):
        return raw[1:raw.find("]")] if "]" in raw else raw
    return raw.rsplit(":", 1)[0] if raw.count(":") == 1 else raw


def _is_ip_literal(host: str) -> bool:
    import ipaddress
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        return False


def trusted_hosts() -> set[str]:
    """Host names this hub answers to by NAME (an IP literal can never be DNS-rebound, so those are always fine):
    loopback names, ``HUB_HOST``, this machine's own name, the hosts of ``IRIS_PUBLIC_ORIGIN`` / ``IRIS_PUBLIC_URL`` /
    ``IRIS_ALLOWED_ORIGINS`` and the comma separated ``IRIS_ALLOWED_HOSTS``. ``*.ts.net`` is matched separately."""
    import socket
    out = {"localhost", os.environ.get("HUB_HOST", "127.0.0.1").strip().lower()}
    try:
        me = socket.gethostname().strip().lower()
        if me:
            out |= {me, f"{me}.local"}
        fqdn = socket.getfqdn().strip().lower().rstrip(".")  # SA2-03: the machine's own domain name (router DNS suffix)
        if fqdn and fqdn != me:
            out.add(fqdn)
    except OSError:
        pass
    for var in ("IRIS_PUBLIC_ORIGIN", "IRIS_PUBLIC_URL"):
        raw = os.environ.get(var, "").strip()
        if raw:
            try:
                out.add((urlparse(raw).hostname or "").lower())
            except ValueError:
                pass
    for raw in os.environ.get("IRIS_ALLOWED_ORIGINS", "").split(","):
        raw = raw.strip()
        if raw and "://" in raw:
            try:
                out.add((urlparse(raw).hostname or "").lower())
            except ValueError:
                pass
    out |= {h.strip().lower() for h in os.environ.get("IRIS_ALLOWED_HOSTS", "").split(",") if h.strip()}
    out.discard("")
    return out


def host_trusted(conn) -> bool:
    """SA-AUTH-02: the Host header must name this hub (an IP literal, a loopback/machine/configured name or a ``*.ts.net``
    name). A DNS-rebound page keeps the attacker's own hostname in Host, so it is refused here."""
    host = _host_only(conn.headers.get("host") or "")
    if not host:
        return False
    return _is_ip_literal(host) or host in trusted_hosts() or host.endswith(".ts.net")


def browser_origin_refused(conn) -> bool:
    """True when the request carries a browser ``Origin`` that is not one of this hub's own origins. Native clients
    (Python, Electron main process, curl) send no Origin and are never refused here. ``null`` / ``file://`` are refused
    on the public OAuth endpoints: any sandboxed iframe on any site sends ``Origin: null`` (SA-AUTH-14)."""
    origin = conn.headers.get("origin")
    if origin is None:
        return False
    if origin in ("null", "file://"):
        return True
    return origin not in allowed_origins(token_required=True)


def _warn_dev_mode_once() -> None:
    global _warned_dev_mode
    if not _warned_dev_mode:
        _warned_dev_mode = True
        log.warning(
            "IRIS_TOKEN is not set: running in dev mode, accepting loopback "
            "peers only. Set IRIS_TOKEN in hub/.env before exposing the hub."
        )


# --- failed-attempt tarpit -------------------------------------------------

def failure_delay(peer: str, lenient: bool = False, now: float | None = None) -> float:
    """Record one failed attempt by ``peer`` and return how long to stall the
    response (escalating, capped, per peer; failures decay after a quiet spell)."""
    now = time.monotonic() if now is None else now
    entry = _failures.get(peer)
    if entry is None or now - entry["last"] > FAIL_DECAY_SECONDS:
        entry = {"n": 0, "last": now}
    entry["n"] += 1
    entry["last"] = now
    _failures[peer] = entry
    if len(_failures) > 4096:  # bounded memory under a spray from many peers
        for k in [k for k, v in _failures.items() if now - v["last"] > FAIL_DECAY_SECONDS]:
            _failures.pop(k, None)
    cap = TARPIT_CAP_LOOPBACK_SECONDS if lenient else TARPIT_CAP_SECONDS
    return min(cap, TARPIT_BASE_SECONDS * (2 ** min(entry["n"] - 1, 10)))


async def _tarpit(peer: str, lenient: bool) -> bool:
    """Stall a bad-token response. Parallel bad attempts from one peer are
    serialized behind a per-peer lock (concurrency cannot bypass the delay);
    past MAX_TARPIT_QUEUE queued attempts the request is refused fast.
    Returns False if refused fast (the caller answers 429 / 4429)."""
    if _tarpit_waiters.get(peer, 0) >= MAX_TARPIT_QUEUE:
        return False
    _tarpit_waiters[peer] = _tarpit_waiters.get(peer, 0) + 1
    try:
        lock = _tarpit_locks.setdefault(peer, asyncio.Lock())
        async with lock:
            await _sleep(failure_delay(peer, lenient))
    finally:
        left = _tarpit_waiters.get(peer, 1) - 1
        if left > 0:
            _tarpit_waiters[peer] = left
        else:
            _tarpit_waiters.pop(peer, None)
            _tarpit_locks.pop(peer, None)
    return True


def _lenient(conn) -> bool:
    return is_loopback_peer(conn) and host_allowed(conn)


class MessageRateLimiter:
    """Sliding-window cap on messages for one connection."""

    def __init__(self, limit: int | None = None, window: float | None = None):
        self.limit = MSG_LIMIT if limit is None else limit
        self.window = MSG_WINDOW_SECONDS if window is None else window
        self._stamps: deque = deque()

    def allow(self) -> bool:
        now = time.monotonic()
        while self._stamps and now - self._stamps[0] > self.window:
            self._stamps.popleft()
        if len(self._stamps) >= self.limit:
            return False
        self._stamps.append(now)
        return True


# --- origins ----------------------------------------------------------------

def allowed_origins(token_required: bool | None = None) -> list[str]:
    """Allowed browser origins. The opaque ``null``/``file://`` origins (used by
    packaged Electron, but also by any sandboxed iframe on any site) are only
    included when a token is required, so dev mode never trusts them."""
    if token_required is None:
        token_required = bool(get_token())
    configured = os.environ.get("IRIS_ALLOWED_ORIGINS", "").strip()
    public = _public_origin()
    if configured:
        return [o.strip() for o in configured.split(",") if o.strip()] + public
    port = os.environ.get("HUB_PORT") or str(_default_port())
    host = os.environ.get("HUB_HOST", "127.0.0.1")
    hub_hosts = {"localhost", "127.0.0.1", host}
    origins = ["http://localhost:5173", "http://127.0.0.1:5173"]
    if token_required:
        origins += ["null", "file://"]
    origins += [f"http://{h}:{port}" for h in sorted(hub_hosts) if h not in ("0.0.0.0", "")]
    return origins + public


def _public_origin() -> list[str]:
    """``IRIS_PUBLIC_ORIGIN``: the one HTTPS origin the installed web app is served from (e.g. the
    ``tailscale serve`` name), added to the defaults. Exactly scheme://host[:port]; anything else is ignored."""
    raw = os.environ.get("IRIS_PUBLIC_ORIGIN", "").strip().rstrip("/")
    if not raw:
        return []
    u = urlparse(raw)
    if u.scheme not in ("https", "http") or not u.hostname or u.path or u.query or u.fragment or u.username:
        return []
    return [raw]


def origin_allowed(origin: str | None, token_required: bool) -> bool:
    if origin is None:
        return True  # native clients usually send no Origin
    if origin in ("null", "file://") and not token_required:
        return False
    return origin in allowed_origins(token_required)


# --- WebSocket auth ---------------------------------------------------------

def _log_auth_failure(kind: str, peer: str, code: int) -> None:
    """One line per refused attempt: peer and reason only, never the credential."""
    try:
        from hub import logs
        logs.event("auth.fail", logging.WARNING, kind=kind, peer=peer, code=code)
    except Exception:  # noqa: BLE001 - logging must never change auth behaviour
        pass


async def _reject(ws: WebSocket, code: int) -> bool:
    _log_auth_failure("ws", _peer(ws), code)
    try:
        await ws.close(code=code)
    except Exception:
        pass  # socket already gone; nothing more to do
    return False


async def ws_authenticate(ws: WebSocket, scope: str = "client") -> bool:
    """Accept the socket and authenticate it. Returns True if allowed.

    On False the socket has already been closed (4401/4403/4429); the caller
    must just return. Must be called before any other processing and before
    any reader task consumes frames, because it may consume the auth frame.
    ``scope`` is the OAuth scope the endpoint needs ("client" for /ws, "agent" for
    /ws/agent); the legacy IRIS_TOKEN carries every scope. A wrong scope closes 4403.
    A correct token is always accepted (compared first, in constant time); a bad
    one is answered after a per-peer tarpit delay (see the module constants).
    On success ``ws.state.principal`` holds the caller's api_auth.Principal, and an OAuth
    socket is registered so revoking its grant closes it at once.
    """
    from hub import api_auth
    from hub.oauth import live

    await ws.accept()
    peer = _peer(ws)
    expected = get_token()

    if not origin_allowed(ws.headers.get("origin"), token_required=bool(expected)):
        return await _reject(ws, CLOSE_FORBIDDEN_ORIGIN)

    if not expected:
        _warn_dev_mode_once()
        if is_loopback_peer(ws) and host_allowed(ws):
            ws.state.principal = api_auth.dev_principal()
            return True

    supplied = ws.query_params.get("token")
    if supplied is None:
        header = ws.headers.get("authorization", "")
        if header[:7].lower() == "bearer ":
            supplied = header[7:].strip()
    if supplied is None and expected:
        local = api_auth.local_owner_principal(ws)  # the hub machine itself: no credential to type
        if local is not None:
            ws.state.principal = local
            _start_watchdog(ws)  # a rotated local_owner.key closes this socket within REVALIDATE_SECONDS
            return True
        supplied = await _read_first_frame_token(ws, peer)
        if supplied is _REFUSED:
            return await _reject(ws, CLOSE_RATE_LIMITED)

    # constant time, every attempt; a match returns at once
    principal, why = api_auth.resolve_bearer(supplied, ws, scope)
    if principal is not None:
        ws.state.principal = principal
        if principal.grant_id:
            live.register(principal.grant_id, ws)
            _start_watchdog(ws)
        return True
    if why == "scope":
        return await _reject(ws, CLOSE_FORBIDDEN_ORIGIN)
    if not await _tarpit(peer, _lenient(ws)):
        return await _reject(ws, CLOSE_RATE_LIMITED)
    return await _reject(ws, CLOSE_UNAUTHORIZED)


REVALIDATE_SECONDS = 30.0   # how often a live OAuth socket is re-checked (revocation, expiry, secret rotation)
_watchdogs: set = set()


async def ws_revalidate(ws: WebSocket) -> bool:
    """Is this socket's credential still good? If not, close it (4401) and return False.
    Called before acting on each inbound message and periodically by the watchdog."""
    from hub import api_auth
    principal = getattr(ws.state, "principal", None)
    if principal is None or api_auth.principal_still_valid(principal):
        return True
    _log_auth_failure("ws-revalidate", _peer(ws), CLOSE_UNAUTHORIZED)
    try:
        await ws.close(code=CLOSE_UNAUTHORIZED)
    except Exception:  # noqa: BLE001 - already closed
        pass
    return False


async def ws_reauth(ws: WebSocket, supplied: object, scope: str) -> bool:
    """In-band token renewal on a live socket: ``{"type":"auth","token":<fresh access token>}``.

    Access tokens live 15 minutes but a socket should not have to reconnect (dropping a turn in
    flight) every time one expires. A fresh token for the SAME grant replaces the socket's
    principal; anything else is ignored (the old credential simply runs out and the socket is
    closed by ws_revalidate).
    """
    from hub import api_auth
    current = getattr(ws.state, "principal", None)
    if current is None or current.via != "oauth":
        return False
    principal, _why = api_auth.resolve_bearer(supplied, ws, scope)
    if principal is None or principal.via != "oauth" or principal.grant_id != current.grant_id:
        return False
    ws.state.principal = principal
    return True


def _start_watchdog(ws: WebSocket) -> None:
    async def run() -> None:
        while ws.application_state.name == "CONNECTED":
            await asyncio.sleep(REVALIDATE_SECONDS)
            if ws.application_state.name != "CONNECTED" or not await ws_revalidate(ws):
                return
    task = asyncio.get_running_loop().create_task(run())
    _watchdogs.add(task)
    task.add_done_callback(_watchdogs.discard)


_REFUSED = object()


async def _read_first_frame_token(ws: WebSocket, peer: str):
    """Wait for ``{"type":"auth","token":...}``. Only sockets sitting in this wait
    are counted against the per-peer unauthenticated cap."""
    loopback = is_loopback_peer(ws)
    waiting = _unauth_conns.get(peer, 0)
    if waiting >= (MAX_UNAUTH_CONNS_LOOPBACK if loopback else MAX_UNAUTH_CONNS_PER_PEER):
        return _REFUSED
    timeout = (AUTH_TIMEOUT_CROWDED_SECONDS
               if loopback and waiting >= MAX_UNAUTH_CONNS_PER_PEER else AUTH_TIMEOUT_SECONDS)
    _unauth_conns[peer] = waiting + 1
    try:
        frame = await asyncio.wait_for(ws.receive_text(), timeout)
        data = json.loads(frame)
        if isinstance(data, dict) and data.get("type") == "auth":
            return data.get("token")
    except Exception:
        pass  # timeout, disconnect, bad JSON: all fail closed
    finally:
        left = _unauth_conns.get(peer, 1) - 1
        if left > 0:
            _unauth_conns[peer] = left
        else:
            _unauth_conns.pop(peer, None)
    return None


# --- REST auth --------------------------------------------------------------

async def require_api_auth(request: Request) -> None:
    """FastAPI dependency: Bearer token - the legacy IRIS_TOKEN or an OAuth access token with the
    ``client`` (or ``admin``) scope - or loopback in dev mode. Stores the caller on
    ``request.state.principal``; hub/api_auth.require_admin_auth narrows to the admin scope."""
    from hub import api_auth

    peer = _peer(request)
    expected = get_token()
    if not origin_allowed(request.headers.get("origin"), token_required=bool(expected)):
        _log_auth_failure("api-origin", peer, 403)
        raise HTTPException(status_code=403, detail="Origin not allowed")
    header = request.headers.get("authorization", "")
    supplied = header[7:].strip() if header[:7].lower() == "bearer " else None
    owner_endpoint = request.url.path.startswith("/api/oauth/")
    principal, why = api_auth.resolve_bearer(supplied, request, "client", owner_endpoint)
    if principal is not None:
        request.state.principal = principal
        return
    if why == "scope":
        _log_auth_failure("api-scope", peer, 403)
        raise HTTPException(status_code=403, detail="Token scope does not allow this endpoint")
    # the hub machine itself, presenting NO credential: Settings/pairing work with no typing. A wrong credential
    # is still a failure (a stale token should be loud, not silently upgraded).
    local = api_auth.local_owner_principal(request) if supplied is None else None
    if local is not None:
        request.state.principal = local
        return
    if not expected:
        _warn_dev_mode_once()
        if is_loopback_peer(request) and host_allowed(request):
            request.state.principal = api_auth.dev_principal()
            return
    if supplied is None:
        # SA-AUTH-12: a request that presents NO credential guessed nothing. Answer at once with a machine-readable
        # reason (the UI turns it into "this device is not paired") instead of feeding the failed-guess tarpit, so an
        # unconfigured client polling every few seconds never escalates its own delay or crowds out a real login.
        _log_auth_failure("api-nocred", peer, 401)
        raise HTTPException(status_code=401, detail="Unauthorized",
                            headers={"WWW-Authenticate": "Bearer", "X-IRIS-Auth": "no-credential"})
    if not await _tarpit(peer, False if not expected else _lenient(request)):
        _log_auth_failure("api", peer, 429)
        raise HTTPException(status_code=429, detail="Too many failed attempts",
                            headers={"Retry-After": str(int(TARPIT_CAP_SECONDS) + 1)})
    _log_auth_failure("api", peer, 401)
    raise HTTPException(
        status_code=401, detail="Unauthorized", headers={"WWW-Authenticate": "Bearer"}
    )


# --- log redaction ----------------------------------------------------------

_TOKEN_RE = re.compile(r"([?&](?:token|code|user_code)=)[^&\s\"']+")


class _RedactTokenFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        try:
            if isinstance(record.args, tuple):
                record.args = tuple(
                    _TOKEN_RE.sub(r"\1[redacted]", a) if isinstance(a, str) else a
                    for a in record.args
                )
            if isinstance(record.msg, str):
                record.msg = _TOKEN_RE.sub(r"\1[redacted]", record.msg)
        except Exception:
            pass  # never let log redaction break request handling
        return True


for _name in ("uvicorn.access", "uvicorn.error", "uvicorn"):
    logging.getLogger(_name).addFilter(_RedactTokenFilter())
