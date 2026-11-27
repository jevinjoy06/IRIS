"""The device-authorization flow: codes, grants, refresh rotation, revocation.

Synchronous and transport-free so the HTTP layer, the CLI and the tests all share it.
Errors are ``OAuthError`` carrying an RFC 8628 / 6749 error code.
"""
from __future__ import annotations

import logging
import re
import secrets
from collections import OrderedDict, deque
from contextvars import ContextVar
from dataclasses import dataclass, field

from hub.oauth import live, store, tokens

ACCESS_TTL = 900                 # 15 minutes
REFRESH_TTL = 30 * 86400         # 30 days, sliding (renewed on every rotation)
DEVICE_CODE_TTL = 600            # 10 minutes
POLL_INTERVAL = 5                # seconds; +5 on every slow_down
POLL_SLACK = 0.5                 # tolerated early poll, to absorb scheduling jitter

# 20 consonants: no vowels (no accidental words), no digits (no 0/O or 1/I/l confusion).
# 20^8 ~ 2.6e10 codes.
USER_CODE_ALPHABET = "BCDFGHJKLMNPQRSTVWXZ"
USER_CODE_LEN = 8

MAX_ACTIVE_CODES = 200           # memory guard only (SA-AUTH-09): the real limits are per peer, never a hub-wide kill switch
MAX_ACTIVE_PER_IP = 5
MAX_ACTIVE_ADMIN_PER_IP = 2      # an admin-scope request is rare and dangerous: tighter per-peer cap
REQUESTS_PER_IP_WINDOW = (6, 60.0)        # 6 device_authorization calls / minute / IP
ADMIN_REQUESTS_PER_IP_WINDOW = (3, 600.0)  # 3 admin-scope requests / 10 minutes / IP

# SA-AUTH-01 / SA2-01 / SA2-02 / QA-LIVE-01: wrong pairing codes are only ever DELAYED, never refused. The right code must
# always work (owner requirement), so there is no lockout, no subnet lock and no ticket kill threshold:
#   * every redeem attempt is evaluated; a peer's guesses go through ONE gate at a time (``guess_slot`` in routes.py), and
#     after each wrong guess the NEXT guess from that peer waits GUESS_DELAY_BASE * 2^(n-1) seconds (n = recent wrong guesses),
#     capped at GUESS_DELAY_CAP (30 s). Parallel requests queue behind the gate, so concurrency cannot beat the delay;
#   * a peer is its IPv4 address or its IPv6 /64 (aliases inside a /64 are free, so they share one state); the hub PC itself
#     (loopback, shared by every local process) gets only a small flat delay (LOOPBACK_DELAY), never escalating;
#   * a right code from the same or any other peer is evaluated and succeeds (after the delay at worst); a correct code resets
#     that peer's counter. Requests WAIT in a bounded per-peer queue and are evaluated in order, so a correct code is never
#     refused while the queue has room (SG-B1): at most GUESS_MAX_WAITERS (64) sleepers per peer and GUESS_MAX_WAITERS_GLOBAL
#     (2000) hub-wide. Only a peer over its own cap (or, when the hub-wide cap is reached, a peer already holding
#     GLOBAL_FAIR_SHARE sleepers) is told 429 ``slow_down`` + retry_after (unevaluated); a request from any other peer is
#     never affected. Loopback with the hub PC's local-owner proof / the owner's grant has its own bucket ("local-owner");
#   * the peer table is hard-capped at MAX_PEERS (oldest-first eviction, O(1) per request, SG-B2);
#   * a ticket is NEVER cancelled by wrong guesses; one warning is logged when it absorbs TICKET_FAIL_WARN;
#   * a global soft budget (GLOBAL_SOFT_CAP wrong codes / minute hub-wide) additionally slows wrong answers (``storm_delay``).
# Arithmetic in docs/AUTH.md and docs/security/review-auth-prod-2.md.
GUESS_DELAY_BASE = 0.2            # delay before the next guess after the first wrong one (s); doubles per wrong guess
GUESS_DELAY_CAP = 30.0
LOOPBACK_DELAY = 0.25             # flat delay after a wrong guess from the hub PC itself (all local processes share 127.0.0.1)
GUESS_MAX_WAITERS = 64            # sleeping attempts per peer (evaluated in order); only a peer over this is told to retry
GUESS_MAX_WAITERS_GLOBAL = 2000   # sleeping attempts hub-wide; at the cap only peers already holding GLOBAL_FAIR_SHARE are refused
GLOBAL_FAIR_SHARE = 4
MAX_PEERS = 20000                 # hard cap of the per-peer throttle table (oldest evicted first)
LOCAL_OWNER_BUCKET = "local-owner"
STRIKE_MEMORY = 600.0             # wrong-guess count is forgotten after this long without a wrong guess
GLOBAL_SOFT_CAP = (60, 60.0)      # wrong redeems hub-wide per minute before wrong answers are slowed
STORM_DELAY_MAX = 3.0             # seconds added to a WRONG answer during a storm (async sleep in the route)
TICKET_FAIL_WARN = 40             # wrong guesses an open ticket absorbs before one warning is logged (it is never cancelled)
APPROVE_FAIL_CAP = (10, 600.0)    # unknown codes typed by an authenticated owner, per owner peer

CLIENTS = {
    "iris-client": {"kind": "client", "scopes": ("client", "admin"), "default": "client"},
    "iris-agent": {"kind": "agent", "scopes": ("agent",), "default": "agent"},
    # R4-03a: the voice pipeline's own revocable grant. Plain client scope: it can talk to the hub like the app, and
    # can never reach an admin route (there is no admin scope on it to ask for).
    "iris-voice": {"kind": "client", "scopes": ("client",), "default": "client"},
    # edge devices (sensors / satellites): their own stand-alone scope, reaches ONLY /edge/v1/* (hub/api_edge.py)
    "iris-edge": {"kind": "agent", "scopes": ("edge",), "default": "edge"},
}

log = logging.getLogger("iris.oauth")


class OAuthError(Exception):
    def __init__(self, error: str, description: str = "", status: int = 400, *,
                 bad_credential: bool = False, extra: dict | None = None, revoked_grant: str | None = None):
        super().__init__(error)
        self.error = error
        self.description = description
        self.status = status
        self.bad_credential = bad_credential   # caller applies the failed-credential tarpit
        self.extra = extra or {}
        self.revoked_grant = revoked_grant     # the caller must close this grant's live sockets

    def body(self) -> dict:
        out = {"error": self.error}
        if self.description:
            out["error_description"] = self.description
        out.update(self.extra)
        return out


def _event(name: str, /, level: int = logging.INFO, **fields) -> None:
    try:
        from hub import logs
        logs.event(name, level, **fields)  # never includes a credential, only ids / names
    except Exception:  # noqa: BLE001
        pass


def _publish(payload: dict) -> None:
    try:
        from hub import events
        events.publish("oauth", payload)
    except Exception:  # noqa: BLE001
        pass


# --- user codes --------------------------------------------------------------

def generate_user_code() -> str:
    raw = "".join(secrets.choice(USER_CODE_ALPHABET) for _ in range(USER_CODE_LEN))
    return f"{raw[:4]}-{raw[4:]}"


def normalize_user_code(value: object) -> str | None:
    """'bcdf ghjk' / 'BCDFGHJK' / 'bcdf-ghjk' -> 'BCDF-GHJK'; None if not a well-formed code."""
    if not isinstance(value, str) or len(value) > 32:
        return None
    raw = re.sub(r"[\s-]", "", value).upper()
    if len(raw) != USER_CODE_LEN or any(c not in USER_CODE_ALPHABET for c in raw):
        return None
    return f"{raw[:4]}-{raw[4:]}"


def clean_device_name(value: object) -> str:
    text = value if isinstance(value, str) else ""
    text = "".join(ch for ch in text if ch.isprintable() and ch not in "<>\"'`&")
    text = " ".join(text.split())[:64]
    return text or "Unnamed device"


# --- in-memory abuse limits --------------------------------------------------

@dataclass
class _Window:
    stamps: deque = field(default_factory=deque)

    def hit(self, limit: int, span: float, now: float) -> bool:
        """Record an event; False if it exceeds ``limit`` per ``span`` seconds."""
        while self.stamps and now - self.stamps[0] > span:
            self.stamps.popleft()
        if len(self.stamps) >= limit:
            return False
        self.stamps.append(now)
        return True

    def count(self, span: float, now: float) -> int:
        while self.stamps and now - self.stamps[0] > span:
            self.stamps.popleft()
        return len(self.stamps)


_ip_requests: dict[str, _Window] = {}
_admin_requests: dict[str, _Window] = {}
_fail_windows: dict[str, _Window] = {}
_guess: "OrderedDict[str, _GuessState]" = OrderedDict()   # peer key -> redeem throttle state (delay only, never a refusal of the right code)
_global_fails = _Window()


_sleepers = 0                           # requests currently waiting in a guess_slot, hub-wide
_owner_bucket: ContextVar[bool] = ContextVar("iris_pair_owner_bucket", default=False)


def sleepers() -> int:
    return _sleepers


def add_sleeper(n: int) -> None:
    global _sleepers
    _sleepers = max(0, _sleepers + n)


def enter_owner_bucket(ip: str, proven: bool):
    """Mark this task's pairing guesses as the hub PC owner's (loopback + local-owner proof / valid grant): own bucket."""
    return _owner_bucket.set(bool(proven) and _is_loopback(ip))


def leave_owner_bucket(token) -> None:
    _owner_bucket.reset(token)


def reset_state() -> None:
    global _sleepers
    _sleepers = 0
    _ip_requests.clear()
    _admin_requests.clear()
    _fail_windows.clear()
    _guess.clear()
    _global_fails.stamps.clear()


def subnet_key(ip: str) -> str:
    """/24 for IPv4, /64 for IPv6; loopback and unparseable peers stay on their own literal."""
    import ipaddress
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return ip or "?"
    if addr.is_loopback:
        return str(addr)       # every local process shares one address anyway
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped:
        addr = addr.ipv4_mapped
    return str(ipaddress.ip_network(f"{addr}/{24 if addr.version == 4 else 64}", strict=False))


def _fail_keys(ip: str, scope: str) -> list:
    return [(f"approve:{ip}", APPROVE_FAIL_CAP)]


@dataclass
class _GuessState:
    strikes: int = 0          # recent wrong guesses
    last: float = 0.0         # time of the last wrong guess
    next_at: float = 0.0      # earliest time the next guess from this peer is evaluated
    waiters: int = 0          # requests queued or running (managed by routes.guess_slot)
    lock: object = None       # asyncio.Lock, created lazily by the async gate


def peer_key(ip: str) -> str:
    """The throttle identity: an IPv4 address, or an IPv6 /64 (the owner of a /64 can mint addresses at will)."""
    import ipaddress
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return ip or "?"
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped:
        addr = addr.ipv4_mapped
    if addr.is_loopback:
        return LOCAL_OWNER_BUCKET if _owner_bucket.get() else str(addr)
    if addr.version == 4:
        return str(addr)
    return str(ipaddress.ip_network(f"{addr}/64", strict=False))


def guess_state(ip: str) -> "_GuessState":
    """The peer's throttle state. The table is an LRU capped at MAX_PEERS: a new peer past the cap evicts the least recently
    used entry that has nobody waiting (a few probes at most, so O(1) amortised and no scan per request)."""
    key = peer_key(ip)
    st = _guess.get(key)
    if st is not None:
        _guess.move_to_end(key)
        return st
    probes = 0
    while len(_guess) >= MAX_PEERS and probes < 16:
        old_key, old = next(iter(_guess.items()))
        if old.waiters:
            _guess.move_to_end(old_key)       # in use: keep it, try the next oldest
        else:
            del _guess[old_key]
        probes += 1
    if len(_guess) >= MAX_PEERS:              # 16 busy entries at the front: drop the oldest regardless of use (never reached in practice)
        _guess.popitem(last=False)
    st = _guess[key] = _GuessState()
    return st


def _is_loopback(ip: str) -> bool:
    import ipaddress
    if ip == LOCAL_OWNER_BUCKET:
        return True
    try:
        return ipaddress.ip_address(ip).is_loopback
    except ValueError:
        return False


def guess_delay(ip: str) -> float:
    """Seconds the peer's NEXT guess waits after its recent wrong guesses: 0 with none, 0.2 s after one, doubling, capped at
    GUESS_DELAY_CAP. The hub PC (loopback) pays a small flat LOOPBACK_DELAY and never escalates."""
    st = _guess.get(peer_key(ip))
    if st is None or st.strikes <= 0 or store.now() - st.last > STRIKE_MEMORY:
        return 0.0
    if _is_loopback(ip):
        return LOOPBACK_DELAY
    return min(GUESS_DELAY_CAP, GUESS_DELAY_BASE * 2 ** min(st.strikes - 1, 20))


def peer_locked(ip: str, scope: str = "redeem") -> bool:
    """Never true for a pairing redeem (delay only). For an authenticated owner mistyping device codes (scope ``approve``)
    True once that owner peer used up APPROVE_FAIL_CAP misses."""
    if scope != "approve":
        return False
    now = store.now()
    for k, (limit, span) in _fail_keys(ip, scope):
        w = _fail_windows.get(k)
        if w is not None and w.count(span, now) >= limit:
            return True
    return False


def peer_retry_after(ip: str) -> int:
    """Whole seconds a queued-out peer should wait before retrying (its current guess delay, at least 1)."""
    return max(1, int(guess_delay(ip)) + 1)


def reset_peer(ip: str) -> None:
    """A correct code from this peer: forget its wrong guesses."""
    st = _guess.get(peer_key(ip))
    if st is not None:
        st.strikes = 0
        st.next_at = 0.0


def note_peer_failure(ip: str, scope: str = "redeem") -> None:
    now = store.now()
    if scope == "approve":
        for k, (limit, span) in _fail_keys(ip, scope):
            _fail_windows.setdefault(k, _Window()).stamps.append(now)
        if len(_fail_windows) > 4096:  # bounded memory under a spray from many addresses
            for k in [k for k, w in _fail_windows.items() if not w.count(600.0, now)]:
                _fail_windows.pop(k, None)
        return
    st = guess_state(ip)
    if now - st.last > STRIKE_MEMORY:
        st.strikes = 0
    st.strikes += 1
    st.last = now
    st.next_at = now + guess_delay(ip)     # the NEXT guess from this peer waits this long (routes.guess_slot)
    _global_fails.stamps.append(now)
    limit, span = GLOBAL_SOFT_CAP
    _global_fails.count(span, now)
    while len(_global_fails.stamps) > 4 * limit:
        _global_fails.stamps.popleft()


def storm_delay() -> float:
    """Seconds to add to a WRONG redeem answer while the hub-wide wrong-code rate is above the soft budget. Slows a
    guesser; never refuses anything and is never applied to a correct code."""
    limit, span = GLOBAL_SOFT_CAP
    n = _global_fails.count(span, store.now())
    if n <= limit:
        return 0.0
    return min(STORM_DELAY_MAX, (n - limit) / limit)


# --- device authorization ------------------------------------------------------

def start_device_authorization(client_id: object, scope: object, device_name: object, ip: str) -> dict:
    spec = CLIENTS.get(client_id) if isinstance(client_id, str) else None
    if spec is None:
        raise OAuthError("invalid_client", "unknown client_id", 401)
    requested = str(scope or spec["default"]).replace(",", " ").split()
    if not requested or any(s not in spec["scopes"] for s in requested):
        raise OAuthError("invalid_scope", f"allowed scopes for {client_id}: {' '.join(spec['scopes'])}")
    scope_str = " ".join(sorted(set(requested)))
    t = store.now()
    limit, span = REQUESTS_PER_IP_WINDOW
    win = _ip_requests.setdefault(ip, _Window())
    if len(_ip_requests) > 2048:
        for k in [k for k, w in _ip_requests.items() if not w.count(span, t)]:
            _ip_requests.pop(k, None)
    if not win.hit(limit, span, t):
        raise OAuthError("slow_down", "too many authorization requests from this address", 429)
    wants_admin = "admin" in requested
    if wants_admin:
        alimit, aspan = ADMIN_REQUESTS_PER_IP_WINDOW
        if not _admin_requests.setdefault(ip, _Window()).hit(alimit, aspan, t):
            raise OAuthError("slow_down", "too many administrator-access requests from this address", 429)

    device_code = store.random_token("idc_", 32)
    with store.db() as conn:
        store.prune(conn)
        active = conn.execute("SELECT COUNT(*) FROM oauth_device_codes WHERE status IN ('pending','approved') "
                              "AND expires_at > ?", (t,)).fetchone()[0]
        mine = conn.execute("SELECT COUNT(*) FROM oauth_device_codes WHERE status='pending' AND ip=? "
                            "AND expires_at > ?", (ip, t)).fetchone()[0]
        if active >= MAX_ACTIVE_CODES or mine >= MAX_ACTIVE_PER_IP:
            raise OAuthError("slow_down", "too many pending device requests; try again shortly", 429)
        if wants_admin:
            mine_admin = conn.execute("SELECT COUNT(*) FROM oauth_device_codes WHERE status='pending' AND ip=? "
                                      "AND expires_at > ? AND (' ' || scope || ' ') LIKE '% admin %'", (ip, t)).fetchone()[0]
            if mine_admin >= MAX_ACTIVE_ADMIN_PER_IP:
                raise OAuthError("slow_down", "too many pending administrator-access requests", 429)
        for _ in range(20):
            user_code = generate_user_code()
            clash = conn.execute("SELECT 1 FROM oauth_device_codes WHERE user_code=? AND status='pending' "
                                 "AND expires_at > ?", (user_code, t)).fetchone()
            if not clash:
                break
        else:  # pragma: no cover - astronomically unlikely
            raise OAuthError("temporarily_unavailable", "could not allocate a code", 503)
        name = clean_device_name(device_name)
        conn.execute(
            "INSERT INTO oauth_device_codes(device_code_hash, user_code, client_id, kind, scope, device_name, "
            "ip, created, expires_at, interval) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (store.sha256(device_code), user_code, client_id, spec["kind"], scope_str, name, ip, t,
             t + DEVICE_CODE_TTL, POLL_INTERVAL))
    _event("oauth.device_request", kind=spec["kind"], name=name, peer=ip)
    _publish({"type": "device_request", "request": {
        "user_code": user_code, "device_name": name, "kind": spec["kind"], "scope": scope_str,
        "ip": ip, "created": t, "expires_at": t + DEVICE_CODE_TTL}})
    return {"device_code": device_code, "user_code": user_code, "expires_in": DEVICE_CODE_TTL,
            "interval": POLL_INTERVAL}


def _request_view(row) -> dict:
    return {"user_code": row["user_code"], "device_name": row["device_name"], "kind": row["kind"],
            "scope": row["scope"], "ip": row["ip"], "created": row["created"], "expires_at": row["expires_at"],
            "status": row["status"]}


def list_pending() -> list[dict]:
    with store.db() as conn:
        rows = conn.execute("SELECT * FROM oauth_device_codes WHERE status='pending' AND expires_at > ? "
                            "ORDER BY created", (store.now(),)).fetchall()
    return [_request_view(r) for r in rows]


def lookup_user_code(user_code: object, ip: str = "") -> dict | None:
    """Find a pending request by its user code. A miss counts toward the typing owner's own per-peer budget only."""
    code = normalize_user_code(user_code)
    if code is not None:
        with store.db() as conn:
            row = conn.execute("SELECT * FROM oauth_device_codes WHERE user_code=? AND status='pending' "
                               "AND expires_at > ?", (code, store.now())).fetchone()
        if row:
            return _request_view(row)
    note_peer_failure(ip or "?", "approve")
    return None


ADMIN_CONFIRM_PHRASE = "ADMIN"


def is_admin_request(scope: object) -> bool:
    return "admin" in str(scope or "").split()


def decide(user_code: object, approve: bool, user_id: str | None = None, ip: str = "",
           confirm_admin: object = None) -> dict:
    """Approve or deny a pending request. Single-use: only a pending, unexpired request qualifies.

    Approving an ``admin``-scope request needs ``confirm_admin`` (the owner typed ADMIN, or the REST caller said
    ``true``): a friendly device name must never be enough to hand out an administrator grant (SA-AUTH-09)."""
    code = normalize_user_code(user_code)
    if approve and code is not None and not (confirm_admin is True or str(confirm_admin or "").strip() == ADMIN_CONFIRM_PHRASE):
        with store.db() as conn:
            peek = conn.execute("SELECT scope FROM oauth_device_codes WHERE user_code=? AND status='pending' "
                                "AND expires_at > ?", (code, store.now())).fetchone()
        if peek is not None and is_admin_request(peek["scope"]):
            raise OAuthError("admin_confirmation_required",
                             "this device asks for ADMINISTRATOR access (it can change every setting and approve other "
                             "devices); type ADMIN to approve it", 400)
    status = "approved" if approve else "denied"
    user_id = user_id or store.get_owner_id()
    t = store.now()
    row = None
    if code is not None:
        with store.db() as conn:
            cur = conn.execute("UPDATE oauth_device_codes SET status=?, user_id=? WHERE user_code=? "
                               "AND status='pending' AND expires_at > ?", (status, user_id, code, t))
            if cur.rowcount == 1:
                row = conn.execute("SELECT * FROM oauth_device_codes WHERE user_code=? AND status=? "
                                   "ORDER BY id DESC LIMIT 1", (code, status)).fetchone()
    if row is None:
        note_peer_failure(ip or "?", "approve")
        raise OAuthError("invalid_request", "unknown, expired or already-decided code", 404)
    _event("oauth.device_decision", decision=status, name=row["device_name"], kind=row["kind"])
    _publish({"type": "device_request_resolved", "user_code": row["user_code"], "status": status})
    return _request_view(row)


# --- token endpoint ------------------------------------------------------------

def _issue(conn, grant_id: str, user_id: str, scope: str) -> dict:
    refresh = store.random_token("irt_", 32)
    t = store.now()
    conn.execute("INSERT INTO oauth_refresh_tokens(grant_id, token_hash, created, expires_at) VALUES (?,?,?,?)",
                 (grant_id, store.sha256(refresh), t, t + REFRESH_TTL))
    conn.execute("UPDATE oauth_grants SET last_seen=? WHERE id=?", (t, grant_id))
    return {"access_token": tokens.make_access_token(grant_id, user_id, scope, ACCESS_TTL),
            "token_type": "Bearer", "expires_in": ACCESS_TTL, "refresh_token": refresh,
            "scope": scope, "grant_id": grant_id,
            "proof_key": tokens.proof_key(grant_id)}  # per-device key for GET /api/hub-identity


def exchange_device_code(device_code: object, ip: str) -> dict:
    if not isinstance(device_code, str) or not device_code or len(device_code) > 256:
        raise OAuthError("invalid_grant", "unknown device_code", bad_credential=True)
    h = store.sha256(device_code)
    t = store.now()
    revoke_gid: str | None = None
    with store.db() as conn:
        row = conn.execute("SELECT * FROM oauth_device_codes WHERE device_code_hash=?", (h,)).fetchone()
        if row is None:
            raise OAuthError("invalid_grant", "unknown device_code", bad_credential=True)
        if row["status"] == "consumed":
            # A device code is single-use. Seeing it again means it leaked (or a client bug):
            # kill the grant it produced rather than leave two holders of one credential.
            revoke_gid = row["grant_id"]
            if revoke_gid and store.revoke_grant_row(conn, revoke_gid, "device_code_reuse"):
                _event("oauth.device_code_reuse", logging.WARNING, grant=revoke_gid[:8])
            raise OAuthError("invalid_grant", "device_code already used", bad_credential=True,
                             revoked_grant=revoke_gid)
        if row["expires_at"] <= t:
            raise OAuthError("expired_token", "the device code expired; start over")
        if row["status"] == "denied":
            raise OAuthError("access_denied", "the owner denied this device")
        # Polling discipline: too early -> slow_down and the interval grows by 5 s.
        last, interval = row["last_poll"], row["interval"]
        conn.execute("UPDATE oauth_device_codes SET last_poll=? WHERE id=?", (t, row["id"]))
        if last is not None and t - last < interval - POLL_SLACK:
            conn.execute("UPDATE oauth_device_codes SET interval=? WHERE id=?", (interval + POLL_INTERVAL, row["id"]))
            raise OAuthError("slow_down", "polling too fast", extra={"interval": interval + POLL_INTERVAL})
        if row["status"] == "pending":
            raise OAuthError("authorization_pending", "waiting for the owner to approve")
        # approved: atomically consume, then mint the grant.
        cur = conn.execute("UPDATE oauth_device_codes SET status='consumed' WHERE id=? AND status='approved'",
                           (row["id"],))
        if cur.rowcount != 1:
            raise OAuthError("invalid_grant", "device_code already used", bad_credential=True)
        grant_id = store.new_id()
        conn.execute("INSERT INTO oauth_grants(id, user_id, name, kind, scope, created, last_seen, created_ip) "
                     "VALUES (?,?,?,?,?,?,?,?)",
                     (grant_id, row["user_id"], row["device_name"], row["kind"], row["scope"], t, t, row["ip"]))
        conn.execute("UPDATE oauth_device_codes SET grant_id=? WHERE id=?", (grant_id, row["id"]))
        out = _issue(conn, grant_id, row["user_id"], row["scope"])
    _event("oauth.grant_created", grant=grant_id[:8], name=row["device_name"], kind=row["kind"])
    _publish({"type": "grants_changed"})
    return out


def refresh(refresh_token: object, allow_web: bool = False, grace: float = 0.0) -> dict:
    """Rotate a refresh token. ``allow_web`` is True only from webpair.refresh, which has already verified the
    device-key proof; a web grant's token (kind='web' / bound device key) presented anywhere else is refused
    WITHOUT being consumed and without reuse detection, so the generic endpoint is neither a proof bypass nor a
    way to revoke a victim's grant by replaying through it.

    ``grace`` (web only, proof already verified): a token consumed within this many seconds whose single successor
    is still unused is treated as a lost response, not theft; the unused successor is superseded and a new one
    issued. A successor that was already used, or any retry after the window, is real reuse and revokes."""
    if not isinstance(refresh_token, str) or not refresh_token or len(refresh_token) > 256:
        raise OAuthError("invalid_grant", "unknown refresh_token", bad_credential=True)
    h = store.sha256(refresh_token)
    t = store.now()
    reused: str | None = None
    with store.db() as conn:
        row = conn.execute("SELECT rt.id AS rid, rt.used_at, rt.expires_at, g.* FROM oauth_refresh_tokens rt "
                           "JOIN oauth_grants g ON g.id = rt.grant_id WHERE rt.token_hash=?", (h,)).fetchone()
        if row is None:
            raise OAuthError("invalid_grant", "unknown refresh_token", bad_credential=True)
        gid = row["id"]
        if not allow_web and (row["kind"] == "web" or row["device_jwk"]):
            raise OAuthError("invalid_grant", "this grant refreshes only through /oauth/web/refresh",
                             bad_credential=True)
        if row["revoked_at"] is not None:
            raise OAuthError("invalid_grant", "grant revoked", bad_credential=True)
        if row["used_at"] is not None:
            lost = None
            if allow_web and grace > 0 and t - row["used_at"] <= grace and row["revoked_at"] is None:
                lost = conn.execute("SELECT id, used_at FROM oauth_refresh_tokens WHERE grant_id=? AND id>? "
                                    "ORDER BY id", (gid, row["rid"])).fetchall()
            if lost and all(x["used_at"] is None for x in lost):
                conn.execute("UPDATE oauth_refresh_tokens SET used_at=? WHERE grant_id=? AND used_at IS NULL", (t, gid))
                out = _issue(conn, gid, row["user_id"], row["scope"])
            else:
                reused = gid
        elif row["expires_at"] <= t:
            raise OAuthError("invalid_grant", "refresh_token expired")
        else:
            cur = conn.execute("UPDATE oauth_refresh_tokens SET used_at=? WHERE id=? AND used_at IS NULL",
                               (t, row["rid"]))
            if cur.rowcount != 1:
                reused = gid
        if reused:
            store.revoke_grant_row(conn, gid, "refresh_reuse")
        elif row["used_at"] is None:
            out = _issue(conn, gid, row["user_id"], row["scope"])
    if reused:
        live.schedule_close([reused])
        _event("oauth.refresh_reuse", logging.WARNING, grant=reused[:8], action="family_revoked")
        _publish({"type": "grants_changed"})
        raise OAuthError("invalid_grant", "refresh token reuse detected; the grant was revoked",
                         bad_credential=True, revoked_grant=reused)
    return out


def revoke_token(token: object, allow_web: bool = False) -> str | None:
    """RFC 7009: revoke by refresh token or access token. Returns the revoked grant id (or None).
    Unknown tokens are silently accepted (the endpoint always answers 200)."""
    gid = None
    if isinstance(token, str) and token.startswith(tokens.ACCESS_PREFIX):
        payload = tokens.verify_access_token(token)
        gid = payload.get("g") if payload else None
    elif isinstance(token, str) and token:
        with store.db() as conn:
            row = conn.execute("SELECT grant_id FROM oauth_refresh_tokens WHERE token_hash=?",
                               (store.sha256(token),)).fetchone()
            gid = row["grant_id"] if row else None
    if gid:
        with store.db() as conn:
            g = store.grant_row(conn, gid)
        if g is not None and not allow_web and (g["kind"] == "web" or g["device_jwk"]):
            return None  # web grants unpair only via the proof-checked /oauth/web/revoke or the owner
        return gid if revoke_grant(gid, "client_revoked") else None
    return None


# --- grants (admin) -------------------------------------------------------------

def revoke_grant(grant_id: str, reason: str = "owner_revoked") -> bool:
    """Revoke a grant AND every other live grant of the same machine (``device_group``): removing a device removes its
    app, agent and voice sockets together, never leaving a half-paired machine behind."""
    closed = [grant_id]
    with store.db() as conn:
        done = store.revoke_grant_row(conn, grant_id, reason)
        row = store.grant_row(conn, grant_id)
        group = row["device_group"] if row is not None and "device_group" in row.keys() else None
        if group:
            for r in conn.execute("SELECT id FROM oauth_grants WHERE device_group=? AND id<>? AND revoked_at IS NULL", (group, grant_id)).fetchall():
                if store.revoke_grant_row(conn, r["id"], reason):
                    closed.append(r["id"])
                    done = True
    if done:
        for gid in closed:
            _event("oauth.grant_revoked", grant=gid[:8], reason=reason)
        _publish({"type": "grants_changed"})
        live.schedule_close(closed)
    return done


def revoke_all(reason: str = "owner_reset") -> list[str]:
    with store.db() as conn:
        ids = [r["id"] for r in conn.execute("SELECT id FROM oauth_grants WHERE revoked_at IS NULL")]
        for gid in ids:
            store.revoke_grant_row(conn, gid, reason)
    live.schedule_close(ids)
    return ids


def list_grants(include_revoked: bool = False) -> list[dict]:
    with store.db() as conn:
        sql = "SELECT * FROM oauth_grants" + ("" if include_revoked else " WHERE revoked_at IS NULL")
        rows = conn.execute(sql + " ORDER BY created DESC").fetchall()
        exp = dict(conn.execute("SELECT grant_id, MAX(expires_at) FROM oauth_refresh_tokens GROUP BY grant_id").fetchall())
    out = [store.public_grant(r) for r in rows]
    for g in out:
        g["expires"] = exp.get(g["id"])  # when the newest refresh token lapses (sliding 30 days); None = never issued
    return out


def count_active_grants() -> int:
    with store.db() as conn:
        return conn.execute("SELECT COUNT(*) FROM oauth_grants WHERE revoked_at IS NULL").fetchone()[0]


def grant_valid(grant_id: str) -> dict | None:
    """The grant row (as a dict) if it exists and is not revoked, else None."""
    with store.db() as conn:
        row = store.grant_row(conn, grant_id)
    return store.public_grant(row) if row is not None and row["revoked_at"] is None else None
