"""HTTP surface of the OAuth layer.

``public_router``   /oauth/*       device_authorization, token, revoke (credential = the code/token itself)
                                   and the owner approval page (/oauth/device*, cookie or owner Bearer)
``api_router``      /api/oauth/*   authenticated REST for the Command Center (mounted with the API auth dependency)
"""
from __future__ import annotations

import hmac
import asyncio
import contextlib
import json
import logging
import os
from urllib.parse import parse_qs, urlparse

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response

from hub import api_auth, auth
from hub.oauth import approval_page as page
from hub.oauth import live, pair, service, store, tokens, webpair
from hub.oauth.service import OAuthError

log = logging.getLogger("iris.oauth")

DEVICE_GRANT = "urn:ietf:params:oauth:grant-type:device_code"
COOKIE = "iris_owner_session"
MAX_BODY = 8192

public_router = APIRouter()
api_router = APIRouter(prefix="/api/oauth")

_NO_STORE = {"Cache-Control": "no-store", "Pragma": "no-cache"}
_PAGE_HEADERS = {
    **_NO_STORE,
    "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; frame-ancestors 'none'",
    "X-Frame-Options": "DENY", "Referrer-Policy": "no-referrer", "X-Content-Type-Options": "nosniff",
}


# --- helpers -------------------------------------------------------------------

def _peer(request: Request) -> str:
    return auth._peer(request)


async def _params(request: Request) -> dict:
    """Body as a dict: JSON or application/x-www-form-urlencoded (never multipart), size-capped."""
    # These endpoints are unauthenticated: refuse on the declared length, then stop reading at the cap,
    # so a multi-GB body is never buffered (request.body() would read all of it first).
    try:
        declared = int(request.headers.get("content-length", "0") or 0)
    except ValueError:
        declared = 0
    if declared > MAX_BODY:
        raise OAuthError("invalid_request", "body too large", 413)
    chunks: list[bytes] = []
    size = 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > MAX_BODY:
            raise OAuthError("invalid_request", "body too large", 413)
        chunks.append(chunk)
    raw = b"".join(chunks)
    ctype = request.headers.get("content-type", "").split(";")[0].strip().lower()
    try:
        if ctype == "application/json":
            data = json.loads(raw or b"{}")
            return data if isinstance(data, dict) else {}
        return {k: v[0] for k, v in parse_qs(raw.decode("utf-8"), keep_blank_values=True).items()}
    except (ValueError, UnicodeDecodeError):
        raise OAuthError("invalid_request", "unparseable body") from None


def _json(data: dict, status: int = 200) -> JSONResponse:
    headers = dict(_NO_STORE)
    if status == 429:  # the UI and the clients show "try again in N seconds" from this
        headers["Retry-After"] = str(int(data.get("retry_after") or 10))
    return JSONResponse(data, status_code=status, headers=headers)


def _html(markup: str, status: int = 200) -> HTMLResponse:
    return HTMLResponse(markup, status_code=status, headers=_PAGE_HEADERS)


def _base_url(request: Request) -> str:
    configured = os.environ.get("IRIS_PUBLIC_URL", "").strip().rstrip("/")
    return configured or str(request.base_url).rstrip("/")


async def _fail_credential(request: Request) -> None:
    """Tarpit a bad device code / refresh token / user code. Raises 429 if the peer is flooding."""
    peer = _peer(request)
    if not await auth._tarpit(peer, auth._lenient(request)):
        auth._log_auth_failure("oauth", peer, 429)
        raise OAuthError("slow_down", "too many failed attempts", 429, extra={"retry_after": int(auth.TARPIT_CAP_SECONDS) + 1})
    auth._log_auth_failure("oauth", peer, 400)


_storm_sleep = asyncio.sleep          # injectable for tests (conftest)


async def _storm_slow() -> None:
    """SA2-01: while the hub-wide wrong-code rate is above the soft budget, wrong answers are delayed (async, so a
    correct code from anyone else is not held up). Never refuses."""
    delay = service.storm_delay()
    if delay > 0:
        await _storm_sleep(delay)


def _owner_proof(request: Request) -> bool:
    """True for a loopback request that proves it is the hub PC's owner (X-IRIS-Local / local-owner cookie) or carries a
    valid owner grant / token: it gets its own pairing bucket, so a stray local script cannot hold the owner's guesses.
    Fails closed (no proof) on any error."""
    try:
        if not auth.is_loopback_peer(request):
            return False
        if api_auth.is_local_owner(request):
            return True
        hdr = request.headers.get("authorization", "")
        if hdr[:7].lower() == "bearer ":
            principal, _fail = api_auth.resolve_bearer(hdr[7:].strip(), request, "client")
            return principal is not None
    except Exception:  # noqa: BLE001
        log.debug("owner-proof check failed (shared bucket)", exc_info=True)
    return False


@contextlib.asynccontextmanager
async def guess_slot(peer: str, *, owner_proof: bool = False):
    """QA-LIVE-01 / SG-B1: pairing codes are only ever DELAYED, never refused (the right code must always work). One guess
    from a peer is evaluated at a time, in arrival order; after a wrong one the peer's next guess waits
    (``service.guess_delay``: 0.2 s doubling to 30 s; loopback a flat 0.25 s). The wait is a deadline stored on the peer, so a
    client that disconnects early gains nothing. Requests queue (sleep) instead of being refused: at most GUESS_MAX_WAITERS per
    peer and GUESS_MAX_WAITERS_GLOBAL hub-wide; only a peer over its own cap (or already holding GLOBAL_FAIR_SHARE when the
    hub-wide cap is reached) is told to retry, unevaluated. Another peer is never affected by that peer's queue. A loopback
    request with ``owner_proof`` uses its own bucket."""
    bucket = service.enter_owner_bucket(peer, owner_proof)
    try:
        st = service.guess_state(peer)
        over_peer = st.waiters >= service.GUESS_MAX_WAITERS
        over_global = service.sleepers() >= service.GUESS_MAX_WAITERS_GLOBAL and st.waiters >= service.GLOBAL_FAIR_SHARE
        if over_peer or over_global:
            raise OAuthError("slow_down", "too many pairing attempts from this address are waiting; retry in a moment",
                             429, extra={"retry_after": service.peer_retry_after(peer)})
        st.waiters += 1
        service.add_sleeper(1)
        if st.lock is None:
            st.lock = asyncio.Lock()
        try:
            async with st.lock:                  # asyncio.Lock is FIFO: evaluated in arrival order
                wait = st.next_at - store.now()
                if wait > 0:
                    await _storm_sleep(wait)
                yield
        finally:
            st.waiters -= 1
            service.add_sleeper(-1)
    finally:
        service.leave_owner_bucket(bucket)


async def _wrong_code_answer(request: Request) -> None:
    """A wrong code was answered 400: log it and (during a hub-wide storm) delay the answer. Never refuses."""
    auth._log_auth_failure("oauth", _peer(request), 400)
    await _storm_slow()


def _same_origin(request: Request) -> bool:
    """Browsers send Origin on cross-site POSTs; a present Origin must be this very host, and that host must be one of
    ours (a DNS-rebound page compares equal to its own Host, so the Host allow-list is what stops it)."""
    if not auth.host_trusted(request):
        return False
    origin = request.headers.get("origin")
    if origin is not None:
        host = (request.headers.get("host") or "").lower()
        return origin != "null" and urlparse(origin).netloc.lower() == host and bool(host)
    return request.headers.get("sec-fetch-site", "same-origin") in ("same-origin", "none")


def _guard_public(request: Request) -> JSONResponse | None:
    """SA-AUTH-02: the public form-encoded POST endpoints are CORS 'simple requests', so any web page the owner visits could
    fire them. Refuse a foreign browser Origin (403) and a Host that is not ours (421, DNS rebinding); native clients send
    no Origin and an IP / name Host and pass. Returns the refusal response, or None."""
    if not auth.host_trusted(request):
        auth._log_auth_failure("oauth-host", _peer(request), 421)
        host = auth._host_only(request.headers.get("host") or "") or "(none)"
        known = sorted(h for h in auth.trusted_hosts() if h and not h.startswith("127.") and h != "localhost")[:3]
        hint = (f"; add it to IRIS_ALLOWED_HOSTS on the hub (comma separated) or use {' / '.join(known) or 'the hub IP address'}")
        log.warning("oauth: refused Host %r (421); the hub does not recognise this address%s", host[:100], hint)
        return _json({"error": "invalid_request", "code": "host_not_allowed", "host": host[:100],
                      "error_description": f"the hub doesn't recognise the address {host[:100]}{hint}"}, 421)
    if auth.browser_origin_refused(request) or request.headers.get("sec-fetch-site") == "cross-site":
        auth._log_auth_failure("oauth-origin", _peer(request), 403)
        return _json({"error": "access_denied", "error_description": "browser cross-origin requests are not accepted here"}, 403)
    return None


# --- RFC 8628 endpoints -----------------------------------------------------------

@public_router.post("/oauth/device_authorization")
async def device_authorization(request: Request) -> JSONResponse:
    if (refused := _guard_public(request)) is not None:
        return refused
    try:
        p = await _params(request)
        out = service.start_device_authorization(p.get("client_id"), p.get("scope"),
                                                 p.get("device_name") or p.get("name"), _peer(request))
    except OAuthError as e:
        return _json(e.body(), e.status)
    base = _base_url(request)
    out["verification_uri"] = f"{base}/oauth/device"
    out["verification_uri_complete"] = f"{base}/oauth/device?user_code={out['user_code']}"
    return _json(out)


@public_router.post("/oauth/token")
async def token_endpoint(request: Request) -> JSONResponse:
    if (refused := _guard_public(request)) is not None:
        return refused
    try:
        p = await _params(request)
        grant_type = p.get("grant_type")
        try:
            if grant_type == DEVICE_GRANT:
                out = service.exchange_device_code(p.get("device_code"), _peer(request))
            elif grant_type == "refresh_token":
                out = service.refresh(p.get("refresh_token"))
            else:
                raise OAuthError("unsupported_grant_type", "use the device_code or refresh_token grant")
        except OAuthError as e:
            if e.revoked_grant:
                await live.close_grant(e.revoked_grant)
            if e.bad_credential:
                await _fail_credential(request)
            raise
        return _json(out)
    except OAuthError as e:
        return _json(e.body(), e.status)


@public_router.post("/oauth/revoke")
async def revoke_endpoint(request: Request) -> JSONResponse:
    """RFC 7009. Always 200 (do not reveal whether a token existed)."""
    if (refused := _guard_public(request)) is not None:
        return refused
    try:
        p = await _params(request)
    except OAuthError:
        return _json({})
    gid = service.revoke_token(p.get("token"))
    if gid:
        await live.close_grant(gid)
    return _json({})


# --- installed web app (phone/tablet): pair, refresh, unpair  (AP-01) ---------------------
# The refresh token lives ONLY in an HttpOnly cookie scoped to /oauth/web; /ws and /api never read cookies.

def _set_refresh_cookie(resp: JSONResponse, token: str) -> None:
    resp.set_cookie(webpair.COOKIE, token, max_age=service.REFRESH_TTL, path=webpair.COOKIE_PATH,
                    httponly=True, secure=True, samesite="strict")


def _clear_refresh_cookie(resp: JSONResponse) -> None:
    resp.delete_cookie(webpair.COOKIE, path=webpair.COOKIE_PATH, httponly=True, secure=True, samesite="strict")


def _web_ok(out: dict) -> JSONResponse:
    out = dict(out)
    token = out.pop("refresh_token")
    out.pop("proof_key", None)  # the identity-challenge key is for token clients; the web app has no use for it
    resp = _json(out)
    resp.headers["X-Iris-Hub-Id"] = out.get("hub_id", "")
    _set_refresh_cookie(resp, token)
    return resp


def _web_error(e: OAuthError) -> JSONResponse:
    resp = _json(e.body(), e.status)
    if e.status == 401:
        _clear_refresh_cookie(resp)
    return resp


@public_router.post("/oauth/web/pair")
async def web_pair(request: Request) -> JSONResponse:
    try:
        webpair.check_request(request)
        p = await _params(request)
        try:
            async with guess_slot(_peer(request), owner_proof=_owner_proof(request)):
                out = webpair.redeem(p.get("code"), p.get("device_name"), p.get("platform"), p.get("pubkey_jwk"),
                                     p.get("expect_hub_id"), _peer(request))
        except OAuthError as e:
            if e.bad_credential:
                await _wrong_code_answer(request)
            raise
        return _web_ok(out)
    except OAuthError as e:
        return _web_error(e)


@public_router.post("/oauth/web/refresh")
async def web_refresh(request: Request) -> JSONResponse:
    try:
        origin = webpair.check_request(request, need_csrf=True)
        try:
            out = webpair.refresh(request.cookies.get(webpair.COOKIE), request.headers.get("x-iris-proof"), origin, _peer(request))
        except OAuthError as e:
            if e.revoked_grant:
                await live.close_grant(e.revoked_grant)
            if e.bad_credential:
                await _storm_slow()
                await _fail_credential(request)
            raise
        return _web_ok(out)
    except OAuthError as e:
        return _web_error(e)


@public_router.post("/oauth/web/revoke")
async def web_revoke(request: Request) -> JSONResponse:
    try:
        origin = webpair.check_request(request, need_csrf=True)
        try:
            gid = webpair.unpair(request.cookies.get(webpair.COOKIE), request.headers.get("x-iris-proof"), origin, _peer(request))
        except OAuthError as e:
            if e.bad_credential:
                await _fail_credential(request)
            raise
        await live.close_grant(gid)
        resp = _json({"ok": True})
        _clear_refresh_cookie(resp)
        return resp
    except OAuthError as e:
        return _web_error(e)


# --- native pairing: laptop client / agent / CLI redeem a code from the hub UI's "Pair a device" dialog --------

@public_router.post("/oauth/pair/redeem")
async def pair_redeem(request: Request) -> JSONResponse:
    if (refused := _guard_public(request)) is not None:
        return refused
    try:
        p = await _params(request)
        try:
            async with guess_slot(_peer(request), owner_proof=_owner_proof(request)):
                out = pair.redeem(p.get("code"), p.get("device_name"), p.get("platform"), p.get("client_id"),
                                  _peer(request), p.get("also"))
        except OAuthError as e:
            if e.bad_credential:
                await _wrong_code_answer(request)
            raise
        return _json(out)
    except OAuthError as e:
        return _json(e.body(), e.status)


@public_router.get("/local-owner")
async def local_owner_visit(request: Request, code: str = "") -> Response:
    """One-time browser sign-in for the hub machine: the code is printed on the hub console only. Loopback, local
    Host, no proxy headers; the code is single use. Sets an HttpOnly SameSite=Strict cookie that is only worth
    anything together with the owner-only secret file the hub holds."""
    direct = (auth.is_loopback_peer(request) and api_auth._host_name(request.headers.get("host") or "") in api_auth._LOCAL_HOSTS
              and not any(h in request.headers for h in api_auth._FORWARD_HEADERS))
    session = api_auth.consume_browser_code(code) if direct else None
    if session is None:
        if direct:
            try:
                await _fail_credential(request)
            except OAuthError:
                return _html(page.error_page("Too many attempts. Wait a moment."), 429)
        return _html(page.error_page("That link is not valid (it works once; restart the hub for a new one)."), 403)
    resp = RedirectResponse("/", status_code=303, headers=_NO_STORE)
    resp.set_cookie(api_auth.cookie_name(), session[0], max_age=int(session[1]), path="/", httponly=True, samesite="strict")
    return resp


# --- owner approval page -----------------------------------------------------------

def _owner(request: Request) -> tuple[str | None, str | None]:
    """(owner user id, session cookie or None). A Bearer owner/admin credential or a valid cookie.

    A cookie is only as good as the credential that minted it: it is re-checked on EVERY request
    (grant still active with admin scope, or IRIS_TOKEN unchanged), so revoking the grant or
    rotating the token / hub secret ends the browser session at once.
    """
    header = request.headers.get("authorization", "")
    if header[:7].lower() == "bearer ":
        principal, _why = api_auth.resolve_bearer(header[7:].strip(), request, "admin", owner_endpoint=True)
        if principal is not None:
            return principal.user_id or store.get_owner_id(), None
    cookie = request.cookies.get(COOKIE)
    if not cookie and api_auth.is_local_owner(request):  # the hub machine itself: no sign-in to type
        return store.get_owner_id(), None
    payload = tokens.verify_session(cookie) if cookie else None
    if payload is None or not payload.get("u") or not _session_source_valid(payload):
        return None, None
    return str(payload["u"]), cookie


def _session_source_valid(payload: dict) -> bool:
    gid, fp = payload.get("g"), payload.get("k")
    if gid:
        grant = service.grant_valid(str(gid))
        return grant is not None and "admin" in grant["scope"].split()
    if fp:
        expected = auth.get_token()
        return bool(expected) and len(expected) >= auth.MIN_TOKEN_CHARS and             hmac.compare_digest(str(fp).encode(), tokens.legacy_fingerprint(expected).encode())
    return False


@public_router.get("/oauth/device")
async def device_page(request: Request, user_code: str = "") -> HTMLResponse:
    uid, session = _owner(request)
    if uid is None:
        return _html(page.login_page(user_code))
    csrf = tokens.csrf_for(session) if session else ""
    if not user_code.strip():
        return _html(page.enter_code_page(csrf))
    if service.peer_locked(_peer(request), "approve"):
        return _html(page.error_page("Too many wrong codes from this address. Wait a few minutes and try again."), 429)
    req = service.lookup_user_code(user_code, _peer(request))
    if req is None:
        await auth._tarpit(_peer(request), auth._lenient(request))
        return _html(page.enter_code_page(csrf, user_code, "No pending device has that code (it may have expired)."), 404)
    return _html(page.confirm_page(csrf, req))


@public_router.post("/oauth/device/login")
async def device_login(request: Request) -> HTMLResponse:
    if not _same_origin(request):
        return _html(page.error_page("Cross-origin request refused."), 403)
    try:
        p = await _params(request)
    except OAuthError:
        return _html(page.error_page("Bad request."), 400)
    principal, _why = api_auth.resolve_bearer(p.get("token"), request, "admin", owner_endpoint=True,
                                              approval_login=True)
    if principal is None:
        try:
            await _fail_credential(request)
        except OAuthError:
            return _html(page.error_page("Too many attempts. Wait a moment."), 429)
        return _html(page.login_page(str(p.get("user_code") or ""), "That token was not accepted."), 401)
    code = service.normalize_user_code(p.get("user_code")) or ""
    resp = RedirectResponse(f"/oauth/device?user_code={code}" if code else "/oauth/device", status_code=303,
                            headers=_PAGE_HEADERS)
    legacy_fp = tokens.legacy_fingerprint(auth.get_token()) if principal.via == "legacy" else None
    session = tokens.make_session(principal.user_id or store.get_owner_id(), principal.grant_id, legacy_fp)
    resp.set_cookie(COOKIE, session, max_age=tokens.SESSION_TTL, path="/oauth",
                    httponly=True, samesite="strict",
                    secure=request.url.scheme == "https" or request.headers.get("x-forwarded-proto") == "https")
    return resp


@public_router.post("/oauth/device/decision")
async def device_decision(request: Request) -> HTMLResponse:
    uid, session = _owner(request)
    if uid is None:
        return _html(page.error_page("Sign in first."), 401)
    try:
        p = await _params(request)
    except OAuthError:
        return _html(page.error_page("Bad request."), 400)
    if session is not None:  # ambient credential (cookie): defend against CSRF
        if not _same_origin(request) or not tokens.csrf_ok(session, p.get("csrf")):
            auth._log_auth_failure("oauth-csrf", _peer(request), 403)
            return _html(page.error_page("Security check failed (cross-site request). Reload the page."), 403)
    approve = p.get("action") == "approve"
    if p.get("action") not in ("approve", "deny"):
        return _html(page.error_page("Unknown action."), 400)
    if service.peer_locked(_peer(request), "approve"):
        return _html(page.error_page("Too many wrong codes from this address. Wait a few minutes."), 429)
    try:
        req = service.decide(p.get("user_code"), approve, uid, _peer(request), p.get("confirm_admin"))
    except OAuthError as e:
        if e.error == "admin_confirmation_required":
            pend = service.lookup_user_code(p.get("user_code"), _peer(request))
            if pend is not None:
                return _html(page.confirm_page(tokens.csrf_for(session) if session else "", pend, e.description), 400)
        await auth._tarpit(_peer(request), auth._lenient(request))
        return _html(page.error_page(e.description or "Request not found."), e.status)
    return _html(page.result_page(approve, req["device_name"]))


# --- REST for the Command Center (/api/oauth/*) ---------------------------------------

_ADMIN = [Depends(api_auth.require_admin_auth)]


def _principal(request: Request):
    return request.state.principal


@api_router.get("/me")
async def me(request: Request) -> dict:
    p = _principal(request)
    return {"via": p.via, "role": p.role, "scopes": sorted(p.scopes), "grant_id": p.grant_id,
            "auth_mode": api_auth.auth_mode()}


@api_router.get("/pending", dependencies=_ADMIN)
async def pending() -> dict:
    return {"requests": service.list_pending()}


async def _decide(request: Request, approve: bool) -> dict:
    p = _principal(request)
    if service.peer_locked(_peer(request), "approve"):
        raise HTTPException(status_code=429, detail="Too many wrong codes; try again in a few minutes",
                            headers={"Retry-After": "60"})
    try:
        body = await _params(request)
        req = service.decide(body.get("user_code"), approve, p.user_id or store.get_owner_id(), _peer(request),
                             body.get("confirm_admin"))
    except OAuthError as e:
        if e.status == 404:
            await auth._tarpit(_peer(request), auth._lenient(request))
        raise HTTPException(status_code=e.status, detail=e.description or e.error) from None
    return {"ok": True, "request": req}


@api_router.post("/approve", dependencies=_ADMIN)
async def approve(request: Request) -> dict:
    return await _decide(request, True)


@api_router.post("/deny", dependencies=_ADMIN)
async def deny(request: Request) -> dict:
    return await _decide(request, False)


# Desktop "Pair a phone" dialog: the ticket lives only while the dialog heartbeats (cancel on close).

@api_router.post("/pair_tickets", dependencies=_ADMIN)
async def create_pair_ticket(request: Request) -> JSONResponse:
    try:
        try:
            body = await _params(request)
        except OAuthError:
            body = {}
        out = webpair.mint_ticket(_principal(request).user_id, body.get("session_id"), _peer(request),
                                  "iris-edge" if body.get("client") == "iris-edge" else None)
    except OAuthError as e:
        return _json(e.body(), e.status)
    out.update(_pair_addresses(request, out["code"], out["hub_id"]))
    return _json(out)


def _pair_addresses(request: Request, code: str, hid: str) -> dict:
    """Where a remote device should connect, and the QR payload (hub address + ticket; no long-lived secret)."""
    from urllib.parse import quote
    port = os.environ.get("HUB_PORT") or str(auth._default_port())
    bind = os.environ.get("HUB_HOST", "127.0.0.1").strip()
    addrs: list[str] = []
    public = webpair.public_origin()
    if public:
        addrs.append(public.replace("https://", "wss://", 1).replace("http://", "ws://", 1) + "/ws")
    try:
        from hub import doctor
        names = sorted(doctor.local_addresses())
    except Exception:  # noqa: BLE001 - listing addresses is a convenience
        names = []
    import ipaddress
    ips = []
    for n in names:
        try:
            ip = ipaddress.ip_address(n)
        except ValueError:
            continue
        if ip.version == 4 and not ip.is_loopback and not ip.is_link_local and not ip.is_unspecified:
            ips.append(ip)
    ts = ipaddress.ip_network("100.64.0.0/10")
    ips.sort(key=lambda a: (a not in ts, str(a)))  # Tailscale first
    addrs += [f"ws://{a}:{port}/ws" for a in ips]
    from hub import net_bind
    bound = net_bind.bound_hosts()  # R4-01: loopback + (when switched on) the Tailscale address
    beyond = bind not in ("127.0.0.1", "localhost", "::1") or any(h not in ("127.0.0.1", "::1", "localhost") for h in bound)
    code_raw = code.replace("-", "")
    first = addrs[0] if addrs else f"ws://localhost:{port}/ws"
    from hub import hub_key
    pub = hub_key.public_b64()
    from hub import api_identity, safety_words
    return {"addresses": addrs, "listening_beyond_loopback": beyond, "hub_fingerprint": hub_key.fingerprint(pub),
            "hub_key": pub, "words": list(safety_words.words_for(pub) or []),
            "pairing_words": list(safety_words.pairing_words(pub, code_raw) or []), "hub_display_name": api_identity.display_name(),
            "qr_payload": f"iris://pair?hub={quote(first, safe='')}&code={code_raw}&h={quote(hid, safe='')}&k={pub}"}


@api_router.get("/pair_tickets/{ticket_id}", dependencies=_ADMIN)
async def pair_ticket_status(ticket_id: str) -> JSONResponse:
    out = pair.ticket_status(ticket_id)
    if out is None:
        raise HTTPException(status_code=404, detail="No such pairing ticket")
    return _json(out)


@api_router.post("/local_grant", dependencies=_ADMIN)
async def local_grant(request: Request) -> JSONResponse:
    """The desktop app on the hub machine gets its own revocable admin grant with zero typing."""
    if _principal(request).via != "local":
        raise HTTPException(status_code=403, detail="Only the hub machine itself may use this")
    try:
        body = await _params(request)
        out = pair.local_grant(body.get("device_name"), body.get("platform"), body.get("scope"), _peer(request))
    except OAuthError as e:
        return _json(e.body(), e.status)
    return _json(out)


@api_router.post("/pair_tickets/{ticket_id}/heartbeat", dependencies=_ADMIN)
async def pair_ticket_heartbeat(ticket_id: str) -> dict:
    if not webpair.heartbeat(ticket_id):
        raise HTTPException(status_code=404, detail="No such open pairing ticket")
    return {"ok": True}


@api_router.delete("/pair_tickets/{ticket_id}", dependencies=_ADMIN)
async def cancel_pair_ticket(ticket_id: str) -> dict:
    return {"ok": webpair.cancel_ticket(ticket_id)}


# Opt-in: pin the tailnet identity that may pair phones through `tailscale serve` (IRIS_TAILSCALE_OWNER).
# Separate from native pairing and local-owner access, which never depend on it. Never silent: the owner clicks.

def _tailscale_owner_state() -> dict:
    from hub import bootstrap
    detected = bootstrap.tailscale_login()
    current = os.environ.get("IRIS_TAILSCALE_OWNER", "").strip()
    return {"detected": detected, "current": current or None, "configured": bool(current),
            "matches": bool(current and detected and current.lower() == detected.lower()),
            "needs_public_origin": not webpair.public_origin()}


@api_router.get("/tailscale_owner", dependencies=_ADMIN)
async def tailscale_owner() -> JSONResponse:
    return _json(_tailscale_owner_state())


@api_router.post("/tailscale_owner", dependencies=_ADMIN)
async def set_tailscale_owner(request: Request) -> JSONResponse:
    """Write the DETECTED login (never a client-supplied one) to the hub env file. Body must say {"confirm": true}."""
    from hub import bootstrap, paths
    try:
        body = await _params(request)
    except OAuthError:
        body = {}
    if body.get("confirm") is not True:
        return _json({"error": "confirm_required"}, 400)
    login = bootstrap.tailscale_login()
    if not login:
        return _json({"error": "tailscale_unavailable", "error_description": "Tailscale is not installed or not signed in on the hub machine"}, 409)
    res = bootstrap.set_env_key(paths.env_file(), "IRIS_TAILSCALE_OWNER", login)
    if res.status != "generated":
        return _json({"error": "write_failed", "error_description": res.reason}, 500)
    service._event("oauth.tailscale_owner_set", by=_principal(request).via)
    return _json(_tailscale_owner_state())


@api_router.get("/grants", dependencies=_ADMIN)
async def grants(request: Request, include_revoked: bool = False) -> dict:
    p = _principal(request)
    items = service.list_grants(include_revoked)
    for g in items:
        g["current"] = bool(p.grant_id and g["id"] == p.grant_id)
        g["live"] = live.open_count(g["id"]) > 0
    return {"grants": items, "auth_mode": api_auth.auth_mode()}


@api_router.delete("/grants/{grant_id}", dependencies=_ADMIN)
async def revoke_grant(grant_id: str) -> dict:
    if not service.revoke_grant(grant_id, "owner_revoked"):
        raise HTTPException(status_code=404, detail="No such active grant")
    closed = await live.close_grant(grant_id)
    return {"ok": True, "closed_sockets": closed}
