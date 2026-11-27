"""Live-ingest policy (docs/plans/2026-11-20-live-ingest-design.md section 1, rules S1-S4, S7).

Decides WHAT the hub may ever fetch and analyse. Pure functions plus the kill switch; no network, no model.

* ``enabled()``: setting ``live_ingest_enabled`` (default OFF) AND not env ``IRIS_LIVE_INGEST=0`` AND not local-only
  mode AND autonomy not paused. The env var can only switch the feature off, never on.
* ``spec_for(entry)``: an ``IngestSpec`` for a SHIPPED catalog entry the catalog explicitly marks
  ``analysis_allowed`` (terms reviewed, ``terms_url`` recorded) of kind ``jpeg-snapshot`` or ``hls``; else None.
  YouTube and embed kinds are never ingestible (S2). Owner-added entries are never ingestible in this build
  (``catalog()`` forces ``analysis_allowed: False`` for them; the owner confirm flow is a later chunk, decision D3).
* ``private_reason(url)``: why a URL must never be ingested (S3): not https, userinfo, port, raw IP, LAN/home/tailnet
  names, vendor private-camera clouds, credential-looking query parameters. Resolution to non-global space is checked
  at fetch time by the shared SSRF guard (``web_fetch.resolve_public``), not here.
* ``refuse_query(text)``: people-identification requests are refused before any fetch (S4).
"""
from __future__ import annotations

import logging
import os
import re
from dataclasses import dataclass
from urllib.parse import parse_qs, urlsplit

log = logging.getLogger("iris.livecams.ingest")

INGEST_KINDS = {"jpeg-snapshot": "jpeg", "hls": "hls"}
MIN_INTERVAL_S = {"jpeg": 30, "mjpeg": 30, "hls": 10}
DEFAULT_INTERVAL_S = {"jpeg": 60, "mjpeg": 60, "hls": 30}
TERMS_MAX_AGE_DAYS = 180

# Hosts that are private cameras or vendor clouds by construction (suffix match on the DNS label boundary).
VENDOR_DENYLIST = (
    "ring.com", "ring-device.com", "nest.com", "dropcam.com", "arlo.com", "arlocloud.com", "wyze.com", "blinkforhome.com",
    "immedia-semi.com", "eufylife.com", "simplisafe.com", "adt.com", "reolink.com", "reolink.cn", "tplinkcloud.com",
    "tapo.com", "kasasmart.com", "ivideon.com", "angelcam.com", "hikvision.com", "hik-connect.com", "ezvizlife.com",
    "dahuasecurity.com", "lorex.com", "amcrest.com", "swann.com", "ubnt.com", "ui.com", "unifi-cam.com", "myq.com",
)
PRIVATE_SUFFIXES = (".ts.net", ".lan", ".home.arpa", ".local", ".internal", ".localdomain", ".intranet", ".corp")
_CRED_PARAM = re.compile(r"(?i)(token|key|sig|signature|auth|session|expires|policy|jwt|password|secret|apikey|credential)")


def _env_off() -> bool:
    return os.environ.get("IRIS_LIVE_INGEST", "").strip().lower() in ("0", "false", "off", "no")


def enabled() -> bool:
    """True only when every kill switch allows live ingest (fail closed on any doubt)."""
    if _env_off():
        return False
    try:
        from hub import labs, settings
        if not labs.enabled():        # V1-01: Labs off stops live watches within a second (they re-check this)
            return False
        if not settings.get("live_ingest_enabled"):
            return False
        from hub.autonomy import killswitch
        if killswitch.is_paused():
            return False
        from hub.connectors import egress
        if egress.local_only():
            return False
    except Exception as e:  # noqa: BLE001 - cannot prove it is allowed: it is not
        log.warning("live ingest disabled: could not evaluate kill switches (%s)", e)
        return False
    return True


def disabled_reason() -> str | None:
    """Human reason ingest is off (for tool errors), None when it is on."""
    if _env_off():
        return "live ingest is switched off by IRIS_LIVE_INGEST=0"
    try:
        from hub import settings
        from hub.autonomy import killswitch
        from hub.connectors import egress
        if not settings.get("live_ingest_enabled"):
            return "live ingest is off (enable 'live_ingest_enabled' in settings)"
        if killswitch.is_paused():
            return "autonomy is paused"
        if egress.local_only():
            return "local-only mode is on"
    except Exception as e:  # noqa: BLE001
        return f"live ingest unavailable ({type(e).__name__})"
    return None


def _host_in(host: str, domains: tuple[str, ...]) -> bool:
    h = host.lower().rstrip(".")
    return any(h == d or h.endswith("." + d) for d in domains)


def private_reason(url: object) -> str | None:
    """Why ``url`` must never be ingested, or None. Static checks only (no DNS)."""
    from hub import livecams
    try:
        parts = livecams.parse_https(url)       # https only, no userinfo, no port, DNS name, not a blocked suffix
    except livecams.CatalogError as e:
        return str(e)
    host = (parts.hostname or "").lower().rstrip(".")
    if host.endswith(PRIVATE_SUFFIXES) or livecams.blocked_hostname(host):
        return "private or LAN host"
    if _host_in(host, VENDOR_DENYLIST):
        return "private-camera vendor cloud"
    if "." not in host:
        return "single-label host"
    for key in parse_qs(parts.query, keep_blank_values=True):
        if _CRED_PARAM.search(key):
            return "URL carries credential-like parameters (not a public feed)"
    if _homes_private(host, url):
        return "known private camera (homes registry)"
    return None


def _homes_private(host: str, url: object) -> bool:
    """Hook for the homes adapters / go2rtc registry. A no-op while ``hub.homes`` does not exist."""
    try:
        from hub import homes                    # type: ignore[attr-defined]
    except ImportError:
        return False
    fn = getattr(homes, "is_private_camera_url", None)
    try:
        return bool(fn(url)) if callable(fn) else False
    except Exception as e:  # noqa: BLE001 - registry unreadable: refuse
        log.warning("homes registry check failed, refusing: %s", e)
        return True


@dataclass(frozen=True)
class IngestSpec:
    entry_id: str
    name: str
    method: str                    # jpeg | mjpeg | hls
    url: str
    hosts: frozenset[str]          # every host a playlist, redirect or segment may touch
    min_interval_s: int
    terms_url: str
    attribution: str


def validate_block(block: object, kind: str) -> dict:
    """Validate an optional catalog ``ingest`` block ({hosts, min_interval_s, method}). Raises ValueError."""
    if kind not in INGEST_KINDS:
        raise ValueError(f"an ingest block is not allowed on kind {kind!r}")        # S2
    if not isinstance(block, dict):
        raise ValueError("ingest must be an object")
    method = block.get("method", INGEST_KINDS[kind])
    if method not in MIN_INTERVAL_S or (kind == "hls") != (method == "hls"):
        raise ValueError("ingest method does not match the entry kind")
    hosts = block.get("hosts", [])
    if not isinstance(hosts, list) or not all(isinstance(h, str) for h in hosts):
        raise ValueError("ingest hosts must be a list of host names")
    clean = []
    for h in hosts:
        h = h.strip().lower()
        if not re.fullmatch(r"[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)+", h):
            raise ValueError(f"ingest host {h!r} is not a DNS name")
        reason = private_reason(f"https://{h}/")
        if reason:
            raise ValueError(f"ingest host {h!r} refused: {reason}")
        clean.append(h)
    interval = block.get("min_interval_s", DEFAULT_INTERVAL_S[method])
    if isinstance(interval, bool) or not isinstance(interval, int) or interval < MIN_INTERVAL_S[method]:
        raise ValueError(f"ingest min_interval_s must be an integer >= {MIN_INTERVAL_S[method]}")
    return {"method": method, "hosts": sorted(set(clean)), "min_interval_s": interval}


def spec_for(entry: object) -> IngestSpec | None:
    """The ingest spec for a shipped, terms-reviewed entry, else None (view only). Fails closed."""
    if not isinstance(entry, dict):
        return None
    kind = entry.get("kind")
    if kind not in INGEST_KINDS or entry.get("owner") or entry.get("analysis_allowed") is not True:
        return None
    if not entry.get("terms_url") or private_reason(entry.get("url")):
        return None
    block = entry.get("ingest")
    try:
        meta = validate_block(block if block is not None else {}, kind)
    except ValueError as e:
        log.warning("ingest block on %s invalid, entry is view-only: %s", entry.get("id"), e)
        return None
    url = entry["url"]
    host = (urlsplit(url).hostname or "").lower()
    return IngestSpec(entry_id=entry["id"], name=entry.get("name", entry["id"]), method=meta["method"], url=url,
                      hosts=frozenset({host, *meta["hosts"]}), min_interval_s=meta["min_interval_s"],
                      terms_url=entry["terms_url"], attribution=entry.get("provider", ""))


def can_ingest(entry: object) -> bool:
    return spec_for(entry) is not None


def ingestible() -> list[IngestSpec]:
    """Every shipped entry the policy allows the hub to sample."""
    from hub import livecams
    out = []
    for e in livecams.shipped():
        spec = spec_for(e)
        if spec:
            out.append(spec)
    return out


# ----------------------------------------------------------------- S4: people-identification refusal
PEOPLE_REFUSAL = "IRIS describes scenes and conditions on public feeds, not people."
_PERSON = r"(?:person|people|man|men|woman|women|guy|girl|boy|child|kid|someone|somebody|pedestrian|driver|visitor|tourist|vehicle|car|truck|van|suv)"
_PEOPLE_PATTERNS = [re.compile(p, re.I) for p in (
    r"\b(?:identify|recogni[sz]e|recogni[sz]ing|identif(?:y|ying))\b",
    r"\bwho\s+(?:is|are|was|were)\s+(?:that|this|the|those|these|he|she|they)\b",
    r"\bwho(?:'s| is)\s+(?:that|this)\b",
    r"\bface(?:s)?\b",
    r"\b(?:name|names|identity)\s+of\s+(?:the|that|this|those)?\s*" + _PERSON,
    r"\b(?:licen[sc]e|number)\s*plates?\b|\bplate\s+number\b|\bread\s+(?:the\s+)?plates?\b",
    r"\b(?:follow|track|trace|stalk|monitor)\w*\s+(?:the|that|this|a|any)?\s*(?:\w+\s+){0,2}" + _PERSON,
    r"\b(?:come|came|coming|return|returns|returned)\s+back\b.*\b" + _PERSON,
    r"\bsame\s+" + _PERSON,
    r"\bzoom\s+(?:in\s+)?(?:on|to)\s+(?:the|that|this|a)?\s*(?:" + _PERSON + r"|face)",
    r"\b(?:tell|alert|notify)\s+me\s+(?:when|if)\s+(?:a|the|my|any)?\s*" + _PERSON + r"\b.*\b(?:arrives?|appears?|shows?\s+up|leaves?)",
)]


def refuse_query(text: object) -> str | None:
    """PEOPLE_REFUSAL when ``text`` asks to identify, recognise or follow a person or vehicle, else None."""
    if not isinstance(text, str):
        return None
    for pat in _PEOPLE_PATTERNS:
        if pat.search(text):
            return PEOPLE_REFUSAL
    return None
