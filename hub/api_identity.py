"""Unauthenticated identity challenge (R4-D M2): proves this hub holds a client's key without sending it.

``GET /api/hub-identity?nonce=<hex>[&kid=<grant id>]`` -> ``{hub_id, proof}``. With no ``kid`` the proof is keyed
on the shared owner token (legacy clients). With a ``kid`` it is keyed on that paired device's own revocable key
(``tokens.proof_key``, issued at pairing). An unknown or revoked ``kid`` is answered with a decoy-keyed proof of
identical shape, so the endpoint is not an oracle for grants. With ``chan`` the proof also binds the Host header and that label (R4-F L4). Nonces are one-time; calls are rate limited per peer.
"""
from __future__ import annotations

import time
from collections import deque

from fastapi import APIRouter, Query, Request
from fastapi.responses import JSONResponse

import os

from hub import auth
from hub import hub_id as _hub_id
from hub import hub_key as _hub_key
from hub import paths as _paths

router = APIRouter()

NONCE_TTL = 300.0
MAX_NONCES = 4096
RATE_LIMIT, RATE_SPAN = 30, 10.0
_nonces: dict[str, float] = {}
_hits: dict[str, deque] = {}


def _env_name() -> str:
    """production | staging | dev: an unsigned LABEL so a client listing hubs can tell a staging hub from the live one."""
    try:
        return _paths.env_name()
    except Exception:  # noqa: BLE001 - a label only; never fail the identity answer for it
        return "dev"


DEFAULT_NAME = "IRIS hub"


def display_name() -> str:
    """How other devices list this hub: the owner's ``hub_display_name`` setting, else ``IRIS hub`` (SA2-07: this is served unauthenticated, so it never leaks the computer name unless the owner sets it).
    A label, not an identity: it is not covered by the signature (the key and the safety words are the identity)."""
    try:
        from hub import settings
        name = str(settings.get("hub_display_name") or "").strip()
    except Exception:  # noqa: BLE001 - settings unreadable: use the default
        name = ""
    if name:
        return name[:40]
    return DEFAULT_NAME


def reset() -> None:
    _nonces.clear()
    _hits.clear()


def _rate_limited(peer: str, now: float) -> bool:
    q = _hits.setdefault(peer, deque())
    while q and now - q[0] > RATE_SPAN:
        q.popleft()
    if len(q) >= RATE_LIMIT:
        return True
    q.append(now)
    if len(_hits) > 1024:  # bound memory: drop idle peers
        for k in [k for k, v in _hits.items() if not v or now - v[-1] > RATE_SPAN]:
            _hits.pop(k, None)
    return False


def _fresh(nonce: str, now: float) -> bool:
    """True once per nonce within the TTL."""
    for k in [k for k, exp in _nonces.items() if exp <= now]:
        _nonces.pop(k, None)
    if nonce in _nonces:
        return False
    if len(_nonces) >= MAX_NONCES:
        _nonces.pop(next(iter(_nonces)), None)
    _nonces[nonce] = now + NONCE_TTL
    return True


def _key_for(kid: str | None) -> str:
    from hub.oauth import service, tokens
    if not kid:
        token = auth.get_token()
        # SA-AUTH-03: the answer is public and the nonce is the caller's, so a proof keyed on a guessable secret verifies
        # dictionary guesses offline. A token that fails the strength check is never used as the key (decoy instead).
        return token if auth.token_is_strong(token) else tokens.decoy_proof_key("legacy-token")
    
    try:
        if service.grant_valid(kid) is not None:
            return tokens.proof_key(kid)
    except Exception:  # noqa: BLE001 - oauth unavailable: answer like an unknown grant
        pass
    return tokens.decoy_proof_key(kid)


@router.get("/api/hub-identity")
async def hub_identity(request: Request, nonce: str = Query(..., pattern=r"^[0-9a-f]{16,64}$"),
                       kid: str | None = Query(None, pattern=r"^[0-9a-f]{8,64}$"),
                       chan: str | None = Query(None, pattern=r"^[A-Za-z0-9_.-]{1,32}$")) -> JSONResponse:
    now = time.monotonic()
    peer = request.client.host if request.client else "?"
    if _rate_limited(peer, now):
        return JSONResponse({"error": "rate_limited"}, status_code=429, headers={"Retry-After": "10"})
    if not _fresh(nonce, now):
        return JSONResponse({"error": "nonce_used"}, status_code=409)
    hid = _hub_id.get_hub_id()
    # Bound to the Host this request arrived for and the caller's channel label (when given): a proof relayed for
    # one origin does not verify at a client that dialed another.
    host = request.headers.get("host", "") if chan else ""
    # Ed25519 signature (hub/hub_key.py) over nonce | the Host this request was dialed on | channel: a client that
    # pinned the public key (QR, or the fingerprint it confirmed) verifies it before sending a pairing code.
    dialed = request.headers.get("host", "")
    from hub import safety_words
    pub = _hub_key.public_b64()
    return JSONResponse({"hub_id": hid, "proof": _hub_id.identity_proof(_key_for(kid), nonce, hid, host, chan or ""),
                         "pubkey": pub, "sig": _hub_key.sign(nonce, dialed, chan or ""),
                         # sig2 covers the safety-word scheme too (sas=1), so a MITM that strips/flips `sas` to force the
                         # four public words is detected by clients that verify it (hub_key.verify_identity)
                         "sig2": _hub_key.sign_v2(nonce, dialed, chan or "", True),
                         "display_name": display_name(), "env": _env_name(), "words": list(safety_words.words_for(pub) or []), "sas": 1},
                        headers={"Cache-Control": "no-store"})
