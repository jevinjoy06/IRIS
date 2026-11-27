"""Pair-a-device from the hub UI: native (laptop / agent / desktop app) redemption and local-owner grants.

The owner opens "Pair a device" in Settings; the hub mints a one-time ticket (hub/oauth/webpair.mint_ticket, shared
with the phone flow). The ticket's 8-character code is NOT a long-lived secret: it works once, for 5 minutes, only
while that dialog keeps heartbeating (closing the dialog cancels it), and only after the owner opened it.

``redeem`` (POST /oauth/pair/redeem, public) turns the code into the SAME kind of per-device OAuth grant the RFC 8628
device flow produces: a 15-minute access token, a 30-day rotating refresh token and the per-device ``proof_key``.
The owner token never leaves the hub machine. ``local_grant`` is the zero-typing variant for the desktop app that
runs ON the hub machine (the caller is the local owner, see api_auth.is_local_owner).

Synchronous and transport-free (like service.py / webpair.py); routes.py adds HTTP framing and the tarpit.
"""
from __future__ import annotations

import hmac

from hub import hub_id
from hub.oauth import live, service, store, webpair
from hub.oauth.service import OAuthError

NATIVE_CLIENTS = ("iris-client", "iris-agent", "iris-voice", "iris-edge")   # never admin: a code cannot mint an administrator
LOCAL_GRANT_ATTEMPTS = (60, 60.0)

_local_attempts = service._Window()


def reset_state() -> None:
    _local_attempts.stamps.clear()


def _platform(value: object) -> str:
    return webpair._clean_platform(value)


COMPONENT = {"iris-client": "app", "iris-agent": "agent", "iris-voice": "voice", "iris-edge": "edge"}
MAX_ALSO = 2


def _also_list(also: object, cid: str) -> list[str]:
    """``also`` may be one client id or a list. Only native clients, never the primary, never twice, never an edge
    grant (it has its own ticket kind), at most MAX_ALSO. Anything else is refused outright, not silently dropped."""
    if also is None or also == "" or also == []:
        return []
    items = [also] if isinstance(also, str) else also
    if not isinstance(items, list) or len(items) > MAX_ALSO + 1:
        raise OAuthError("invalid_client", "also must be a client id or a short list of client ids", 401)
    out: list[str] = []
    for it in items:
        if not isinstance(it, str) or it not in NATIVE_CLIENTS or it == cid:
            if isinstance(it, str) and it == cid:
                continue
            raise OAuthError("invalid_client", "unknown client in also", 401)
        if it == "iris-edge":
            raise OAuthError("invalid_client", "an edge grant cannot ride along with another pairing", 401)
        if it not in out:
            out.append(it)
    return out


def redeem(code: object, device_name: object, platform: object, client_id: object, ip: str,
           also: object = None) -> dict:
    """Consume a pending, dialog-bound ticket and mint a per-device grant. Raises OAuthError.

    Wrong codes are only delayed, never refused (the gate is routes.guess_slot: one guess at a time per peer, each wrong one slows that peer's next), so the right code always works. Order: client validation (so a typo never burns a code),
    then the constant-time match against the (at most a handful of) open tickets, then an atomic single-use consume.
    """
    cid = client_id if isinstance(client_id, str) and client_id else "iris-client"
    spec = service.CLIENTS.get(cid) if cid in NATIVE_CLIENTS else None
    if spec is None:
        raise OAuthError("invalid_client", "unknown client_id", 401)
    scope = spec["default"]
    extras = _also_list(also, cid)
    norm = service.normalize_user_code(code)
    t = store.now()
    name = service.clean_device_name(device_name)
    platform_clean = _platform(platform)
    with store.db() as conn:
        row = None
        if norm is not None:
            want = store.sha256(norm.replace("-", ""))
            open_rows = conn.execute(
                "SELECT * FROM oauth_pair_tickets WHERE status='pending' AND expires_at > ? AND dialog_seen > ?",
                (t, t - webpair.DIALOG_STALE)).fetchall()
            hit = None
            for cand in open_rows:  # compare every open ticket in constant time; do not stop at the first match
                if hmac.compare_digest(cand["code_hash"].encode(), want.encode()):
                    hit = cand
            if hit is not None and (hit["client"] == "iris-edge") != (cid == "iris-edge"):
                hit = None      # an edge ticket redeems only as an edge device, and no other ticket may mint an edge grant
            if hit is not None and hit["client"] and extras:
                hit = None
            if hit is not None:
                cur = conn.execute("UPDATE oauth_pair_tickets SET status='consumed' WHERE id=? AND status='pending'",
                                   (hit["id"],))
                if cur.rowcount == 1:
                    row = hit
        if row is None:
            webpair.note_wrong_guess(ip)
            raise OAuthError("invalid_grant", "unknown, expired or already-used pairing code", 400,
                             bad_credential=True)
        gid = store.new_id()
        group = store.new_id() if extras else None
        conn.execute(
            "INSERT INTO oauth_grants(id, user_id, name, kind, scope, created, last_seen, created_ip, platform, device_group, component) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (gid, row["created_by"], name, spec["kind"], scope, t, t, ip, platform_clean or None, group, COMPONENT[cid]))
        conn.execute("UPDATE oauth_pair_tickets SET grant_id=? WHERE id=?", (gid, row["id"]))
        out = service._issue(conn, gid, row["created_by"], scope)
        if extras:  # one code sets up this machine's app, device agent and voice pipeline: one group, one Remove
            out["also"] = {}
            for extra_cid in extras:
                xs = service.CLIENTS[extra_cid]
                xid = store.new_id()
                conn.execute(
                    "INSERT INTO oauth_grants(id, user_id, name, kind, scope, created, last_seen, created_ip, platform, device_group, component) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                    (xid, row["created_by"], name, xs["kind"], xs["default"], t, t, ip, platform_clean or None, group, COMPONENT[extra_cid]))
                out["also"][extra_cid] = service._issue(conn, xid, row["created_by"], xs["default"])
            out["device_group"] = group
    service.reset_peer(ip)
    service._event("oauth.pair_redeemed", grant=gid[:8], name=name, kind=spec["kind"], peer=ip)
    service._publish({"type": "pair_redeemed", "grant_id": gid, "ticket_id": row["id"], "device_name": name,
                      "platform": platform_clean, "ip": ip})
    service._publish({"type": "grants_changed"})
    out["hub_id"] = hub_id.get_hub_id()
    return out


def ticket_status(ticket_id: str) -> dict | None:
    """waiting | connected | cancelled | expired, plus who connected. Admin-only (the route enforces it)."""
    t = store.now()
    with store.db() as conn:
        row = conn.execute("SELECT * FROM oauth_pair_tickets WHERE id=?", (ticket_id,)).fetchone()
        if row is None:
            return None
        grant = conn.execute("SELECT id, name, platform, kind FROM oauth_grants WHERE id=?",
                             (row["grant_id"],)).fetchone() if row["grant_id"] else None
    if row["status"] == "consumed":
        state = "connected"
    elif row["status"] == "cancelled":
        state = "cancelled"
    elif row["expires_at"] <= t:
        state = "expired"
    else:
        state = "waiting"
    out = {"id": ticket_id, "status": state, "expires_at": row["expires_at"], "device_name": None,
           "platform": None, "grant_id": None}
    if grant is not None:
        out.update(device_name=grant["name"], platform=grant["platform"], grant_id=grant["id"])
    return out


LOCAL_NAME = "This computer (Command Center)"
LOCAL_GRANT_CAP = 3                  # distinct local apps/platforms; the oldest beyond this is revoked
LOCAL_STALE_SECONDS = 90 * 86400     # a local grant unused this long is pruned


def local_grant(device_name: object, platform: object, scope: object, ip: str) -> dict:
    """Give the desktop app on the hub machine its grant. The ROUTE guarantees the caller is the local owner (loopback +
    the owner-only secret); this rate-limits and mints.

    One grant per client identity (this hub's local owner + platform): a repeat call REUSES the grant and rotates its
    refresh token instead of creating another row, so restarting the app never sprawls Devices & access. Local grants
    unused for 90 days are pruned and at most ``LOCAL_GRANT_CAP`` are kept."""
    if not _local_attempts.hit(*LOCAL_GRANT_ATTEMPTS, store.now()):
        raise OAuthError("slow_down", "too many local grant requests", 429)
    wanted = {s for s in str(scope or "client admin").replace(",", " ").split() if s}
    if not wanted or not wanted <= {"client", "admin"}:
        raise OAuthError("invalid_scope", "allowed scopes: client admin")
    scope_str = " ".join(sorted(wanted))
    t = store.now()
    platform_clean = _platform(platform)
    revoked: list[str] = []
    with store.db() as conn:
        uid = store.ensure_owner(conn)
        for row in conn.execute("SELECT id FROM oauth_grants WHERE name=? AND revoked_at IS NULL AND last_seen < ?",
                                (LOCAL_NAME, t - LOCAL_STALE_SECONDS)).fetchall():
            if store.revoke_grant_row(conn, row["id"], "local_grant_stale"):
                revoked.append(row["id"])
        existing = conn.execute(
            "SELECT id FROM oauth_grants WHERE name=? AND kind='client' AND revoked_at IS NULL AND COALESCE(platform,'')=? "
            "ORDER BY created LIMIT 1", (LOCAL_NAME, platform_clean)).fetchone()
        if existing is not None:
            gid = existing["id"]
            conn.execute("DELETE FROM oauth_refresh_tokens WHERE grant_id=?", (gid,))  # rotate: the old token dies
            conn.execute("UPDATE oauth_grants SET scope=?, last_seen=?, created_ip=? WHERE id=?", (scope_str, t, ip, gid))
            reused = True
        else:
            gid = store.new_id()
            conn.execute(
                "INSERT INTO oauth_grants(id, user_id, name, kind, scope, created, last_seen, created_ip, platform) "
                "VALUES (?,?,?,?,?,?,?,?,?)", (gid, uid, LOCAL_NAME, "client", scope_str, t, t, ip, platform_clean or None))
            reused = False
            excess = conn.execute("SELECT id FROM oauth_grants WHERE name=? AND revoked_at IS NULL ORDER BY created DESC",
                                  (LOCAL_NAME,)).fetchall()[LOCAL_GRANT_CAP:]
            for row in excess:
                if store.revoke_grant_row(conn, row["id"], "local_grant_cap"):
                    revoked.append(row["id"])
        out = service._issue(conn, gid, uid, scope_str)
    if revoked:
        live.schedule_close(revoked)
    service._event("oauth.local_grant", grant=gid[:8], reused=reused, peer=ip)
    service._publish({"type": "grants_changed"})
    out["hub_id"] = hub_id.get_hub_id()
    return out
