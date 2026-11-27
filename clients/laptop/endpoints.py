"""Endpoint ladder (R3-09a): ordered hub URLs, probed, identity-pinned, sticky.

Pure logic; the probe function is injected so tests need no network. The rule set is
mirrored in tests/fixtures/endpoints.json (shared with the JS port).

Security: every rung must pass a static policy (SE-03: no public hosts) and a
live check (auth + hub_id pin) before it can be chosen. Policy-refused rungs are
never probed, so the token is never sent there.
"""
from __future__ import annotations

import hashlib
import hmac
import ipaddress
import json
import secrets
from typing import Callable, Optional
from urllib.parse import urlparse

LEGACY_DEFAULT = "ws://localhost:7865/ws"
_TS_V4 = ipaddress.ip_network("100.64.0.0/10")
_TS_V6 = ipaddress.ip_network("fd7a:115c:a1e0::/48")
# The plaintext-LAN ranges: an explicit list (ipaddress.is_private also admits reserved and documentation
# ranges). Mirrored by PRIVATE in src/lib/endpoints.js; tests/fixtures/private_ranges.json pins both.
_PRIVATE = tuple(ipaddress.ip_network(n) for n in (
    "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "169.254.0.0/16", "fc00::/7", "fe80::/10"))


def urls_from_config(cfg: dict) -> list[str]:
    """`hub_urls` if present and non-empty, else the legacy single `hub_url`."""
    urls = cfg.get("hub_urls")
    if isinstance(urls, list) and urls:
        return [str(u) for u in urls]
    return [str(cfg.get("hub_url") or LEGACY_DEFAULT)]


def check_policy(url: str, *, allow_lan: bool = False, lan_subnets=(), is_hub: bool = False,
                 legacy: bool = False) -> Optional[str]:
    """None if the rung may be used, else a refusal reason code."""
    try:
        p = urlparse(url)
        host = (p.hostname or "").lower().rstrip(".")
    except ValueError:
        return "bad_scheme"
    if p.scheme not in ("ws", "wss") or not host:
        return "bad_scheme"
    if host == "localhost":
        return None if (is_hub or legacy) else "not_hub"
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        if host.endswith(".ts.net"):
            return None
        # legacy single hub_url only: a dotless name or *.local/.lan resolves on the local network, not the internet
        return None if legacy and ("." not in host or host.endswith((".local", ".lan", ".home.arpa"))) else "public_host"
    if ip.is_loopback:
        return None if (is_hub or legacy) else "not_hub"
    if ip in _TS_V4 or ip in _TS_V6:
        return None
    if any(ip.version == n.version and ip in n for n in _PRIVATE):  # RFC1918 / ULA: the plaintext LAN rung
        if legacy:
            return None  # a single owner-typed hub_url on a private network keeps working
        if not allow_lan:
            return "lan_disabled"
        for net in lan_subnets:
            try:
                n = ipaddress.ip_network(net, strict=False)
            except ValueError:
                continue  # a malformed subnet never matches (same as the JS port)
            if ip.version == n.version and ip in n:
                return None
        return "lan_subnet"
    return "public_host"


def choose(cfg: dict, probe: Callable[[str], Optional[dict]], sticky: Optional[str] = None):
    """Return (url_or_None, refused{url: reason}).

    probe(url) -> {ok, auth, hub_id, latency_ms} or None (unreachable). Only called
    for rungs that pass the static policy. A `hub_urls` ladder needs a `hub_id`
    pin (else every rung is refused as `no_hub_id`); only the legacy single `hub_url` may be unpinned.
    """
    legacy = not (isinstance(cfg.get("hub_urls"), list) and cfg.get("hub_urls"))
    pin = cfg.get("hub_id")
    refused: dict[str, str] = {}
    passing: list[str] = []
    for url in urls_from_config(cfg):
        why = check_policy(url, allow_lan=bool(cfg.get("allow_lan")), lan_subnets=cfg.get("lan_subnets") or (),
                           is_hub=bool(cfg.get("is_hub")), legacy=legacy)
        if why:
            refused[url] = why
            continue
        if not legacy and not pin:
            refused[url] = "no_hub_id"  # a hub_urls ladder without an identity pin is never probed
            continue
        r = probe(url)
        if not r or not r.get("ok") or not r.get("auth"):
            continue
        if pin and r.get("hub_id") != pin:
            refused[url] = "hub_id_mismatch"
            continue
        passing.append(url)
    if sticky in passing:
        return sticky, refused
    return (passing[0] if passing else None), refused


IDENTITY_PATH = "/api/hub-identity"


PROOF_CHAN = "probe"


def proof_host(url: str) -> str:
    """The host[:port] a client dialed, normalised exactly like hub.hub_id.normalize_host (default ports dropped)."""
    from urllib.parse import urlparse
    u = urlparse(url.replace("wss://", "https://").replace("ws://", "http://"))
    h = (u.hostname or "").lower()
    if ":" in h:
        h = f"[{h}]"
    if u.port and u.port not in (80, 443):
        h += f":{u.port}"
    return h


def identity_proof(token: str, nonce: str, hub_id: str, host: str = "", chan: str = "") -> str:
    """HMAC over the challenge, keyed by a one-way derivation of the shared token (the token itself is never
    sent). Mirrors hub.hub_id.identity_proof and identityProof in src/lib/endpoints.js."""
    key = hmac.new(token.encode("utf-8"), b"iris-hub-identity-v1", hashlib.sha256).digest()
    msg = f"{nonce}|{hub_id}|{host}|{chan}" if (host or chan) else f"{nonce}|{hub_id}"
    return hmac.new(key, msg.encode("utf-8"), hashlib.sha256).hexdigest()


def http_probe_factory(token: str, timeout: float = 0.2, proof_key: Optional[str] = None,
                       key_id: Optional[str] = None) -> Callable[[str], Optional[dict]]:
    """Real probe. Identity first: an unauthenticated challenge (/api/hub-identity) must return a proof only a
    holder of the token can compute. The bearer token goes out only after that verifies, and redirects are
    never followed (a 3xx is a failed rung), so the token reaches only the policy-approved host.

    A paired/OAuth device passes its own ``proof_key`` and ``key_id`` (grant id), issued by the hub at pairing; the
    challenge is then keyed on that revocable per-device key. Without them the shared token is the key (legacy)."""
    sign_key = proof_key or token
    import time
    import urllib.error
    import urllib.request

    class _NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *a, **k):
            return None

    opener = urllib.request.build_opener(_NoRedirect)

    def fetch(req, t):
        with opener.open(req, timeout=t) as r:
            if r.status != 200:
                raise urllib.error.URLError(f"status {r.status}")
            return json.loads(r.read().decode("utf-8"))

    def probe(url: str) -> Optional[dict]:
        base = url.replace("wss://", "https://").replace("ws://", "http://").removesuffix("/ws")
        t0 = time.monotonic()
        try:
            nonce = secrets.token_hex(16)
            ident = fetch(base + IDENTITY_PATH + "?chan=" + PROOF_CHAN + "&nonce=" + nonce + (f"&kid={key_id}" if proof_key and key_id else ""), timeout)
            hub_id = ident.get("hub_id") if isinstance(ident, dict) else None
            proof = ident.get("proof") if isinstance(ident, dict) else None
            if not isinstance(hub_id, str) or not isinstance(proof, str) or not hmac.compare_digest(
                    proof, identity_proof(sign_key, nonce, hub_id, proof_host(url), PROOF_CHAN)):
                return None  # unproven identity: the token is never sent here
            fetch(urllib.request.Request(base + "/api/devices", headers={"Authorization": f"Bearer {token}"}), timeout * 5)
            return {"ok": True, "auth": True, "hub_id": hub_id, "latency_ms": int((time.monotonic() - t0) * 1000)}
        except Exception:  # unreachable, redirected or auth failure: this rung simply does not pass
            return None
    return probe
