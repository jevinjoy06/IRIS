"""Pairing and refresh for the installed web app (phone / tablet), AP-01 + AP-02 call site.

A phone never holds IRIS_TOKEN. The owner opens "Pair a phone" on the desktop (admin): the hub mints a short-lived,
single-use ticket whose 8-letter code (and the QR that carries it) is NOT a long-lived secret and only works while
that dialog keeps heartbeating. The installed app redeems it with its device PUBLIC key and receives a ``kind=web``,
``client``-scope grant: a 15-minute access token in the body and the 30-day rotating refresh token ONLY in an
HttpOnly cookie. Every refresh/unpair must additionally carry a proof signed by the device key (hub/oauth/pop.py).

Synchronous and transport-free (like service.py); routes.py adds the HTTP framing.
"""
from __future__ import annotations

import json
import logging
import os

from hub import auth, hub_id
from hub.oauth import pop, service, store
from hub.oauth.service import OAuthError

COOKIE = "__Secure-iris_rt"
COOKIE_PATH = "/oauth/web"
TICKET_TTL = 300                 # 5 minutes
DIALOG_STALE = 45                # the dialog must have heartbeated this recently for its code to work
MAX_ACTIVE_TICKETS = 3
REFRESH_GRACE = 10.0             # a retry of a just-rotated cookie (lost response) with a valid proof is not theft
REFRESH_ATTEMPTS = (120, 60.0)   # refresh/unpair calls per minute per peer

log = logging.getLogger("iris.oauth")

class _PeerWindows:
    """One sliding window per peer address (SA-AUTH-01): a budget one stranger exhausts is never shared with anyone else.
    ``stamps`` is the backing dict so tests can ``.stamps.clear()`` it like the old hub-wide window."""

    def __init__(self) -> None:
        self.stamps: dict[str, service._Window] = {}

    def hit(self, peer: str, limit: int, span: float, now: float) -> bool:
        ok = self.stamps.setdefault(peer or "?", service._Window()).hit(limit, span, now)
        if len(self.stamps) > 4096:
            for k in [k for k, w in self.stamps.items() if not w.count(span, now)]:
                self.stamps.pop(k, None)
        return ok


_refresh_attempts = _PeerWindows()
_ticket_fails: dict[str, int] = {}


def reset_state() -> None:
    _refresh_attempts.stamps.clear()
    _ticket_fails.clear()
    pop.default_cache.clear()


# --- request gate -------------------------------------------------------------

def public_origin() -> str | None:
    found = auth._public_origin()
    return found[0] if found else None


def check_request(request, *, need_csrf: bool = False) -> str:
    """Gate shared by every /oauth/web/* call; returns the public origin. Raises OAuthError(403/503).

    * Origin must equal IRIS_PUBLIC_ORIGIN exactly (a page on another site, or a missing Origin, is refused);
    * the request must have come through ``tailscale serve`` (loopback peer carrying ``Tailscale-User-Login``),
      and that login must equal IRIS_TAILSCALE_OWNER, which is REQUIRED (a direct tailnet/LAN connection could forge
      the header, so it is trusted only from the loopback proxy);
    * refresh/unpair also need the custom header ``X-IRIS-CSRF: 1`` (forces a CORS preflight the hub never allows).
    """
    origin = public_origin()
    if origin is None:
        raise OAuthError("temporarily_unavailable", "IRIS_PUBLIC_ORIGIN is not configured", 503)
    if request.headers.get("origin") != origin:
        raise OAuthError("access_denied", "origin not allowed", 403)
    owner = os.environ.get("IRIS_TAILSCALE_OWNER", "").strip()
    if not owner:  # without a pinned owner the header proves nothing: any local process or tailnet member could set it
        raise OAuthError("temporarily_unavailable", "set IRIS_TAILSCALE_OWNER to the owner's tailnet login", 503)
    login = (request.headers.get("tailscale-user-login") or "").strip()
    if not login or not auth.is_loopback_peer(request):
        raise OAuthError("access_denied", "this endpoint is only reachable through tailscale serve", 403)
    if login.lower() != owner.lower():
        raise OAuthError("access_denied", "not the hub owner's tailnet identity", 403)
    if need_csrf and request.headers.get("x-iris-csrf") != "1":
        raise OAuthError("access_denied", "missing X-IRIS-CSRF", 403)
    return origin


def startup_warning() -> str | None:
    """A line for the startup log when web pairing is configured but its identity pin is missing."""
    if public_origin() and not os.environ.get("IRIS_TAILSCALE_OWNER", "").strip():
        return ("IRIS_PUBLIC_ORIGIN is set but IRIS_TAILSCALE_OWNER is not: web pairing is REFUSED until you set "
                "IRIS_TAILSCALE_OWNER to your tailnet login (the Tailscale-User-Login header is otherwise forgeable)")
    return None


def _budget(window: "_PeerWindows", cap: tuple[int, float], peer: str = "?") -> None:
    if not window.hit(peer, cap[0], cap[1], store.now()):
        raise OAuthError("slow_down", "too many attempts", 429)


def note_wrong_guess(peer: str) -> None:
    """A redeem that matched no open ticket: charge the peer (its NEXT guess is delayed, exponentially, service.py; nothing is ever refused) and count the guess against
    every OPEN ticket for visibility only. A ticket is NEVER cancelled by wrong guesses (SA2-01): that would let one actor
    with a few addresses destroy the owner's dialog. One warning is logged when a ticket absorbs TICKET_FAIL_WARN."""
    service.note_peer_failure(peer, "redeem")
    t = store.now()
    with store.db() as conn:
        rows = conn.execute("SELECT id FROM oauth_pair_tickets WHERE status='pending' AND expires_at > ? "
                            "AND dialog_seen > ?", (t, t - DIALOG_STALE)).fetchall()
    for row in rows:
        n = _ticket_fails.get(row["id"], 0) + 1
        _ticket_fails[row["id"]] = n
        if n == service.TICKET_FAIL_WARN:
            service._event("oauth.pair_ticket_under_attack", logging.WARNING, ticket=row["id"][:8], guesses=n)
    if len(_ticket_fails) > 1024:
        for k in list(_ticket_fails)[:512]:
            _ticket_fails.pop(k, None)


# --- tickets (desktop, admin) ----------------------------------------------------

def mint_ticket(user_id: str | None, session_id: object, ip: str, client: str | None = None) -> dict:
    origin = public_origin()  # optional: only the phone (installed web app) QR needs it
    t = store.now()
    code = service.generate_user_code()
    raw = code.replace("-", "")
    tid = store.new_id()
    with store.db() as conn:
        store.prune(conn)
        # only a dialog that is still open counts: cancelled / redeemed / expired tickets never do, and one whose
        # window vanished without cancelling (crash, closed laptop) stops counting once its heartbeat is stale
        active = conn.execute("SELECT COUNT(*) FROM oauth_pair_tickets WHERE status='pending' AND expires_at > ? "
                              "AND dialog_seen > ?", (t, t - DIALOG_STALE)).fetchone()[0]
        if active >= MAX_ACTIVE_TICKETS:
            raise OAuthError("slow_down", "too many open pairing dialogs; close one first", 429)
        conn.execute(
            "INSERT INTO oauth_pair_tickets(id, code_hash, session_id, created_by, created_ip, created, expires_at, "
            "dialog_seen, client) VALUES (?,?,?,?,?,?,?,?,?)",
            (tid, store.sha256(raw), str(session_id or "")[:64] or None,
             user_id or store.ensure_owner(conn), ip, t, t + TICKET_TTL, t, client))
    hid = hub_id.get_hub_id()
    return {"id": tid, "code": code, "expires_at": t + TICKET_TTL, "origin": origin, "hub_id": hid,
            # a fragment: never sent to a server or logged
            "qr": f"{origin}/app/#pair={raw}&h={hid}" if origin else None}


def heartbeat(ticket_id: str) -> bool:
    t = store.now()
    with store.db() as conn:
        cur = conn.execute("UPDATE oauth_pair_tickets SET dialog_seen=? WHERE id=? AND status='pending' "
                           "AND expires_at > ?", (t, ticket_id, t))
    return cur.rowcount == 1


def cancel_ticket(ticket_id: str) -> bool:
    with store.db() as conn:
        cur = conn.execute("UPDATE oauth_pair_tickets SET status='cancelled' WHERE id=? AND status='pending'",
                           (ticket_id,))
    return cur.rowcount == 1


# --- redeem (phone) ---------------------------------------------------------------

def _clean_platform(value: object) -> str:
    text = value if isinstance(value, str) else ""
    return " ".join("".join(c for c in text if c.isprintable() and c not in "<>\"'`&").split())[:32]


def redeem(code: object, device_name: object, platform: object, pubkey_jwk: object, expect_hub_id: object,
           ip: str) -> dict:
    """Consume a pending ticket and mint the web grant. The returned dict still carries ``refresh_token``: the
    route moves it into the cookie and never puts it in the body."""
    try:
        jwk = pop.normalize_jwk(pubkey_jwk)
    except pop.PopError:
        raise OAuthError("invalid_request", "pubkey_jwk must be a public P-256 JWK") from None
    hid = hub_id.get_hub_id()
    if not isinstance(expect_hub_id, str) or expect_hub_id != hid:
        # nothing is consumed or minted: the phone is pointed at the wrong machine
        raise OAuthError("hub_mismatch", "this is not the hub the app expects", 409)
    norm = service.normalize_user_code(code)
    t = store.now()
    name = service.clean_device_name(device_name)
    platform_clean = _clean_platform(platform)
    with store.db() as conn:
        row = None
        if norm is not None:
            h = store.sha256(norm.replace("-", ""))
            cur = conn.execute(
                "UPDATE oauth_pair_tickets SET status='consumed' WHERE code_hash=? AND status='pending' AND client IS NULL "
                "AND expires_at > ? AND dialog_seen > ?", (h, t, t - DIALOG_STALE))
            if cur.rowcount == 1:
                row = conn.execute("SELECT * FROM oauth_pair_tickets WHERE code_hash=?", (h,)).fetchone()
        if row is None:
            note_wrong_guess(ip)
            raise OAuthError("invalid_grant", "unknown, expired or already-used pairing code", 400,
                             bad_credential=True)
        gid = store.new_id()
        conn.execute(
            "INSERT INTO oauth_grants(id, user_id, name, kind, scope, created, last_seen, created_ip, platform, "
            "device_jwk, device_thumb) VALUES (?,?,?,'web','client',?,?,?,?,?,?)",
            (gid, row["created_by"], name, t, t, ip, platform_clean or None,
             json.dumps(jwk, separators=(",", ":"), sort_keys=True), pop.thumbprint(jwk)))
        conn.execute("UPDATE oauth_pair_tickets SET grant_id=? WHERE id=?", (gid, row["id"]))
        out = service._issue(conn, gid, row["created_by"], "client")
    service.reset_peer(ip)
    service._event("oauth.web_paired", grant=gid[:8], name=name, peer=ip)
    service._publish({"type": "pair_redeemed", "grant_id": gid, "ticket_id": row["id"], "device_name": name,
                      "platform": platform_clean, "ip": ip})
    service._publish({"type": "grants_changed"})
    out["hub_id"] = hid
    return out


# --- refresh / unpair (cookie + device-key proof) -----------------------------------

def _web_grant_for_cookie(conn, cookie: object):
    if not isinstance(cookie, str) or not cookie or len(cookie) > 256:
        return None
    row = conn.execute("SELECT g.* FROM oauth_refresh_tokens rt JOIN oauth_grants g ON g.id = rt.grant_id "
                       "WHERE rt.token_hash=?", (store.sha256(cookie),)).fetchone()
    if row is None or row["kind"] != "web" or row["revoked_at"] is not None or not row["device_jwk"]:
        return None
    return row


def _authenticate(cookie: object, proof: object, origin: str, path: str) -> str:
    """Return the grant id if the cookie names a live web grant AND ``proof`` is a valid, fresh device-key proof
    bound to this method/URL/hub/grant. The refresh token is not touched (not rotated, not marked used) until
    this passes, so a stolen cookie without the key can neither refresh nor burn the real device's token."""
    with store.db() as conn:
        row = _web_grant_for_cookie(conn, cookie)
    if row is None:
        raise OAuthError("invalid_grant", "not paired", 401, bad_credential=True)
    try:
        pop.verify(proof, json.loads(row["device_jwk"]), htm="POST", htu=origin + path, hub_id=hub_id.get_hub_id(),
                   grant_id=row["id"], now=store.now())
    except (pop.PopError, ValueError) as exc:
        service._event("oauth.web_proof_refused", logging.WARNING, grant=row["id"][:8],
                       reason=getattr(exc, "reason", "bad_key"))
        raise OAuthError("invalid_grant", "device proof refused", 401, bad_credential=True) from None
    return row["id"]


def refresh(cookie: object, proof: object, origin: str, peer: str = "?") -> dict:
    _budget(_refresh_attempts, REFRESH_ATTEMPTS, peer)
    _authenticate(cookie, proof, origin, COOKIE_PATH + "/refresh")
    try:
        out = service.refresh(cookie, allow_web=True, grace=REFRESH_GRACE)  # rotation + reuse detection (a replayed old cookie revokes the grant)
    except OAuthError as e:
        e.status = 401
        raise
    out["hub_id"] = hub_id.get_hub_id()
    return out


def unpair(cookie: object, proof: object, origin: str, peer: str = "?") -> str:
    """Revoke the calling device's own grant. Returns the grant id (the route closes its sockets)."""
    _budget(_refresh_attempts, REFRESH_ATTEMPTS, peer)
    gid = _authenticate(cookie, proof, origin, COOKIE_PATH + "/revoke")
    service.revoke_grant(gid, "device_unpaired")
    return gid
