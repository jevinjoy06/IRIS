"""Live view: a curated catalog of PUBLIC live streams that the IRIS client plays itself (view only).

Hard rules (docs/LIVE-VIEW.md; pinned by tests/test_livecams*.py and clients/laptop/test/liveview*.test.mjs):

* The hub never fetches, records, stores, samples or analyses a stream, EXCEPT an entry the shipped catalog marks
  ``analysis_allowed`` (terms reviewed) while the ``live_ingest_enabled`` setting is on (default OFF): see
  ``hub/livecams/ingest_policy.py`` and docs/plans/2026-11-20-live-ingest-design.md. Otherwise it only knows catalog
  METADATA and tells the client which entry to open. The viewer (the user's own client) contacts the provider.
* No model ever sees a frame (ingest entries excepted, as above: RAM only, summaries only). While a live tile is on screen the client reports ``live_view_active`` and the
  ``look`` / ``screen_explain`` / ``screenshot_save`` tools refuse (``refusal_if_active``).
* https only; no raw IP hosts, ports, userinfo, rtsp/rtmp/ftp. Kinds: ``hls`` (a public .m3u8 the provider publishes),
  ``youtube-live`` (YouTube's embedded player), ``embed`` (the provider's own official embed page).
* Nothing runs unless the user asks: no scheduled opens, no alerts from a feed, no background watching.
* The audit log gets entry id + time only (``record_open``).

Owner entries live in ``<data dir>/livecams_owner.json``: ``{"entries": [...], "confirmed_hosts": [...]}``. An owner
entry is used only after its origin host is confirmed (``confirm_host``, called from the UI confirmation card).
"""
from __future__ import annotations

import ipaddress
import json
import logging
import re
import threading
import time
from pathlib import Path
from typing import Any, Callable
from urllib.parse import parse_qs, urlsplit

log = logging.getLogger("iris.livecams")

CATALOG_PATH = Path(__file__).with_name("catalog.json")
KINDS = ("hls", "youtube-live", "embed", "jpeg-snapshot")
VIEW_KINDS = ("hls", "youtube-live", "embed")   # what the in-app player can show; snapshots are source records only (L0)
YOUTUBE_EMBED_ORIGIN = "https://www.youtube-nocookie.com"
_YT_HOSTS = frozenset({"www.youtube.com", "youtube.com"})
_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{1,59}$")
_VID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_REQUIRED = ("id", "name", "place", "region", "tags", "url", "kind", "provider", "terms_note", "verified_on")
_FORBIDDEN_SCHEMES = ("rtsp", "rtsps", "rtmp", "rtmps", "ftp", "ftps", "file", "javascript", "data", "http")
LIVE_REFUSAL = ("A live view is on screen, so IRIS will not look at the screen or take a screenshot. "
                "Close the live view first if you want that.")

NOW: Callable[[], float] = time.time
AUDIT: Callable[..., Any] | None = None            # tests inject a collector; default lazily uses hub.autonomy.audit


class CatalogError(ValueError):
    """An entry breaks the catalog rules."""


def _owner_path() -> Path:
    from hub import paths
    return paths.data_dir() / "livecams_owner.json"


# ------------------------------------------------------------------ validation
def is_ip(host: str) -> bool:
    try:
        ipaddress.ip_address(host.strip("[]"))
    except ValueError:
        return False
    return True


# Names that resolve to private/loopback space by design (wildcard-IP DNS, LAN/home suffixes). Mirrored in
# clients/laptop/electron/lib/liveGuard.js; the client additionally checks what the name RESOLVES to at connect time.
BLOCKED_SUFFIXES = (
    ".local", ".internal", ".localhost", ".lan", ".home", ".home.arpa", ".corp", ".intranet", ".private", ".test",
    ".invalid", ".example", ".nip.io", ".sslip.io", ".xip.io", ".localtest.me", ".lvh.me", ".traefik.me",
    ".nip.direct", ".local.gd", ".vcap.me", ".lacolhost.com",
)


def blocked_hostname(host: str) -> bool:
    h = (host or "").lower().rstrip(".")
    return any(h == s[1:] or h.endswith(s) for s in BLOCKED_SUFFIXES)


def parse_https(url: Any) -> Any:
    """urlsplit of a plain https URL on a DNS name; raises CatalogError otherwise."""
    if not isinstance(url, str) or not url.strip() or len(url) > 600:
        raise CatalogError("url must be a non-empty string")
    if any(c.isspace() or ord(c) < 32 for c in url):
        raise CatalogError("url has whitespace or control characters")
    parts = urlsplit(url)
    if parts.scheme != "https":
        raise CatalogError(f"url must be https (got {parts.scheme or 'no'} scheme)" if parts.scheme not in _FORBIDDEN_SCHEMES
                           else f"scheme {parts.scheme!r} is not allowed (https only)")
    if parts.username is not None or parts.password is not None or "@" in parts.netloc:
        raise CatalogError("url must not contain credentials")
    host = parts.hostname or ""
    try:
        port = parts.port
    except ValueError as e:
        raise CatalogError("bad port") from e
    if port is not None:
        raise CatalogError("url must not carry an explicit port")
    if is_ip(host):
        raise CatalogError("url must use a DNS name, not a raw IP address")
    if "." not in host or host == "localhost" or blocked_hostname(host):
        raise CatalogError("url host must be a public DNS name")
    return parts


def validate_entry(entry: Any) -> dict:
    """Return a clean copy of ``entry`` or raise CatalogError. Unknown fields are dropped."""
    if not isinstance(entry, dict):
        raise CatalogError("entry must be an object")
    miss = [k for k in _REQUIRED if k not in entry]
    if miss:
        raise CatalogError(f"missing fields: {', '.join(miss)}")
    out: dict = {}
    for k in ("id", "name", "place", "region", "provider", "terms_note", "verified_on", "kind", "url"):
        if not isinstance(entry[k], str) or not entry[k].strip():
            raise CatalogError(f"{k} must be a non-empty string")
        out[k] = entry[k].strip()
    if not _ID_RE.match(out["id"]):
        raise CatalogError("id must be lowercase letters, digits and dashes")
    if not _DATE_RE.match(out["verified_on"]):
        raise CatalogError("verified_on must be YYYY-MM-DD")
    tags = entry["tags"]
    if not isinstance(tags, list) or not all(isinstance(t, str) and t.strip() for t in tags):
        raise CatalogError("tags must be a list of strings")
    out["tags"] = [t.strip().lower() for t in tags][:20]
    if out["kind"] not in KINDS:
        raise CatalogError(f"kind must be one of {', '.join(KINDS)}")
    parts = parse_https(out["url"])
    host = (parts.hostname or "").lower()
    if out["kind"] == "youtube-live":
        if host not in _YT_HOSTS or parts.path != "/watch":
            raise CatalogError("youtube-live needs a https://www.youtube.com/watch?v=<id> url")
        vid = (parse_qs(parts.query).get("v") or [""])[0]
        if not _VID_RE.match(vid):
            raise CatalogError("youtube-live url has no valid video id")
    elif out["kind"] == "jpeg-snapshot":
        if not parts.path.lower().endswith((".jpg", ".jpeg")):
            raise CatalogError("jpeg-snapshot url must be a .jpg image")
    elif out["kind"] == "hls":
        if not parts.path.lower().endswith(".m3u8"):
            raise CatalogError("hls url must be a .m3u8 manifest")
        if "proxy" in entry:
            out["proxy"] = bool(entry["proxy"])
    elif parts.path in ("", "/") and not parts.query:
        raise CatalogError("embed url must point at the provider's embed page")
    if "analysis_allowed" in entry:
        if not isinstance(entry["analysis_allowed"], bool):
            raise CatalogError("analysis_allowed must be true or false")
        out["analysis_allowed"] = entry["analysis_allowed"]
    if entry.get("terms_url") is not None:
        parse_https(entry["terms_url"])
        out["terms_url"] = entry["terms_url"].strip()
    if out.get("analysis_allowed") and not out.get("terms_url"):
        raise CatalogError("analysis_allowed needs a terms_url")
    if out["kind"] == "youtube-live" and out.get("analysis_allowed"):
        raise CatalogError("youtube-live can never be analysis_allowed")
    if "ingest" in entry:                                   # live-ingest block (hub/livecams/ingest_policy.py)
        if out["kind"] in ("youtube-live", "embed"):
            raise CatalogError(f"{out['kind']} can never carry an ingest block")
        from hub.livecams import ingest_policy
        try:
            out["ingest"] = ingest_policy.validate_block(entry["ingest"], out["kind"])
        except ValueError as e:                             # fail closed: the entry stays view-only, never a load error
            log.warning("live entry %s: ingest block ignored (%s)", out["id"], e)
    return out


def video_id(entry: dict) -> str | None:
    if entry.get("kind") != "youtube-live":
        return None
    return (parse_qs(urlsplit(entry["url"]).query).get("v") or [None])[0]


def play_url(entry: dict) -> str:
    """The URL the in-app player loads: YouTube's chromeless embed, the manifest, or the provider embed page."""
    if entry["kind"] == "youtube-live":
        return (f"{YOUTUBE_EMBED_ORIGIN}/embed/{video_id(entry)}?controls=0&modestbranding=1&rel=0&iv_load_policy=3"
                "&disablekb=1&fs=0&playsinline=1&enablejsapi=1")
    return entry["url"]


def origin_of(entry: dict) -> str:
    """The one origin the player may contact for this entry (what the CSP and the navigation guard allow)."""
    if entry["kind"] == "youtube-live":
        return YOUTUBE_EMBED_ORIGIN
    parts = urlsplit(entry["url"])
    return f"https://{parts.hostname}"


# ------------------------------------------------------------------ catalog + owner file
def _read_json(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as e:
        log.warning("live view file %s unreadable: %s", path.name, e)
        return {}
    return data if isinstance(data, dict) else {}


def shipped() -> list[dict]:
    """The shipped catalog; a bad shipped entry is a bug, so it raises."""
    data = _read_json(CATALOG_PATH)
    seen: set[str] = set()
    out = []
    for raw in data.get("entries", []):
        e = validate_entry(raw)
        if e["id"] in seen:
            raise CatalogError(f"duplicate id {e['id']}")
        seen.add(e["id"])
        out.append(e)
    return out


def owner_state(path: Path | None = None) -> dict:
    data = _read_json(path or _owner_path())
    hosts = data.get("confirmed_hosts")
    return {"entries": data.get("entries") if isinstance(data.get("entries"), list) else [],
            "confirmed_hosts": [h for h in hosts if isinstance(h, str)] if isinstance(hosts, list) else []}


def catalog(owner_path: Path | None = None) -> list[dict]:
    """Shipped entries plus the owner's entries whose host is confirmed. Invalid owner entries are skipped."""
    base = [e for e in shipped() if e["kind"] in VIEW_KINDS]
    ids = {e["id"] for e in base}
    known_hosts = {urlsplit(origin_of(e)).hostname for e in base}
    st = owner_state(owner_path)
    confirmed = {h.lower() for h in st["confirmed_hosts"]}
    out = list(base)
    for raw in st["entries"]:
        try:
            e = validate_entry(raw)
        except CatalogError as err:
            log.warning("owner live entry skipped: %s", err)
            continue
        host = urlsplit(origin_of(e)).hostname
        if e["id"] in ids or e["kind"] not in VIEW_KINDS or (host not in known_hosts and host not in confirmed):
            continue
        ids.add(e["id"])
        out.append({**e, "owner": True, "analysis_allowed": False})   # owners cannot self-grant analysis
    return out


def public_fields(e: dict) -> dict:
    """What leaves the hub for a client: no terms text needed, but the origin and play URL are explicit."""
    return {"id": e["id"], "name": e["name"], "place": e["place"], "region": e["region"], "kind": e["kind"],
            "provider": e["provider"], "url": e["url"], "play_url": play_url(e), "origin": origin_of(e),
            "tags": e["tags"], "proxy": bool(e.get("proxy")), "owner": bool(e.get("owner"))}


def origins(entries: list[dict] | None = None) -> dict[str, list[str]]:
    """Origins the player frames and media may load, by directive; generated for the CSP."""
    ents = catalog() if entries is None else entries
    frame = sorted({origin_of(e) for e in ents if e["kind"] in ("youtube-live", "embed")})
    media = sorted({origin_of(e) for e in ents if e["kind"] == "hls"})
    return {"frame-src": frame, "media-src": media, "connect-src": media}


def add_owner_entry(entry: dict, path: Path | None = None) -> dict:
    """Validate + store an owner entry. It stays inactive until its host is confirmed (``confirm_host``)."""
    e = validate_entry(entry)
    p = path or _owner_path()
    st = owner_state(p)
    if any(isinstance(x, dict) and x.get("id") == e["id"] for x in st["entries"]) or e["id"] in {x["id"] for x in shipped()}:
        raise CatalogError(f"id {e['id']!r} already exists")
    st["entries"].append(e)
    _write_owner(p, st)
    host = urlsplit(origin_of(e)).hostname
    known = host in {urlsplit(origin_of(x)).hostname for x in shipped()}
    return {"id": e["id"], "host": host, "needs_confirmation": not known and host not in st["confirmed_hosts"]}


def confirm_host(host: str, path: Path | None = None) -> None:
    """The owner confirmed this provider host in the confirmation card (UI call only; never a model tool)."""
    if not isinstance(host, str) or not re.fullmatch(r"[a-z0-9.-]{3,200}", host.lower()) or "." not in host:
        raise CatalogError("bad host")
    p = path or _owner_path()
    st = owner_state(p)
    if host.lower() not in st["confirmed_hosts"]:
        st["confirmed_hosts"].append(host.lower())
    _write_owner(p, st)


def _write_owner(path: Path, st: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(st, indent=1), encoding="utf-8")
    tmp.replace(path)


# ------------------------------------------------------------------ search
_STOP = frozenset("show me pull up the live feed feeds cam cams camera cameras view stream of in a an to wall open "
                  "from at on watch see put add some video webcam webcams please for my".split())
_SYN = {"nyc": "new york", "ny": "new york", "iss": "international space station", "dc": "washington",
        "philly": "philadelphia", "nola": "new orleans", "tokyo": "tokyo japan"}


def _norm(text: str) -> str:
    return re.sub(r"[^a-z0-9 ]+", " ", str(text).lower())


def _tokens(query: str) -> list[str]:
    q = _norm(query)
    for k, v in _SYN.items():
        q = re.sub(rf"\b{k}\b", v, q)
    return [t for t in q.split() if t not in _STOP]


def match(query: str, entries: list[dict] | None = None, limit: int = 5) -> list[dict]:
    """Entries ranked best first for a fuzzy query (place, name, tag, region, provider). Empty list = no match."""
    ents = catalog() if entries is None else entries
    toks = _tokens(query or "")
    if not toks:
        return []
    scored = []
    for e in ents:
        fields = ((_norm(e["name"]), 3), (_norm(e["place"]), 3), (" ".join(_norm(t) for t in e["tags"]), 2),
                  (_norm(e["region"]), 1), (_norm(e["provider"]), 1), (_norm(e["id"].replace("-", " ")), 1))
        score = 0
        hit = 0
        for t in toks:
            got = max((w for text, w in fields if re.search(rf"\b{re.escape(t)}", text)), default=0)
            if got:
                hit += 1
                score += got
        if hit:
            scored.append((hit == len(toks), score, e))
    scored.sort(key=lambda s: (not s[0], -s[1], s[2]["id"]))
    return [e for _all, _s, e in scored[:limit]]


def list_entries(filter_text: str = "", entries: list[dict] | None = None) -> list[dict]:
    ents = catalog() if entries is None else entries
    if filter_text and filter_text.strip():
        return match(filter_text, ents, limit=50)
    return sorted(ents, key=lambda e: (e["region"], e["name"]))


# ------------------------------------------------------------------ viewing state + audit
_lock = threading.Lock()
_state: dict[str, list[str]] = {}   # device id -> live tile ids that device reports on screen
_requested: dict[str, float] = {}


def note_state(active: bool, ids: list[str] | None = None, device: str = "default") -> None:
    """A device reports what it shows (``live_view_state`` frame). State is kept PER DEVICE and a device can only
    set or clear its own: another socket asserting ``active: false`` cannot lift the refusal, and there is no
    timeout (a stalled heartbeat does not lapse it). It ends on that device's explicit close or its disconnect
    (``device_gone``). Ids it newly shows that the hub did not itself request are audited (id + time only)."""
    clean = [i for i in (ids or []) if isinstance(i, str) and _ID_RE.match(i)][:8]
    with _lock:
        prev = set(_state.get(device, []))
        if active and clean:
            _state[device] = clean
        else:
            _state.pop(device, None)
        fresh = [i for i in clean if active and i not in prev and NOW() - _requested.get(i, 0) > 30]
    for i in fresh:
        record_open(i)


def device_gone(device: str) -> None:
    """The owning device disconnected: its tiles are gone with it."""
    with _lock:
        _state.pop(device, None)


def active() -> bool:
    """True while any device has reported a live tile on screen and has not closed it or disconnected."""
    with _lock:
        return any(_state.values())


def active_ids() -> list[str]:
    with _lock:
        return sorted({i for ids in _state.values() for i in ids})


def refusal_if_active() -> dict | None:
    """The refusal result ``look`` / ``screen_explain`` / ``screenshot_save`` return while a live tile shows."""
    if not active():
        return None
    msg = LIVE_REFUSAL
    try:      # live ingest: when the shown feed is analysable, point at describe_feed instead
        from hub.livecams import ingest_policy
        shown = set(active_ids())
        if ingest_policy.enabled() and any(ingest_policy.can_ingest(e) for e in catalog() if e["id"] in shown):
            msg += " Or ask about the feed itself (describe_feed): that works while it is showing."
    except Exception as e:  # noqa: BLE001 - the hint is optional; the refusal stands
        log.debug("live ingest hint unavailable: %s", type(e).__name__)
    return {"ok": False, "error": msg, "live_view_active": True}


def reset() -> None:
    with _lock:
        _state.clear()
        _requested.clear()


def record_open(entry_id: str) -> None:
    """Audit one open: entry id + time only (the audit row carries its own timestamp)."""
    with _lock:
        _requested[entry_id] = NOW()
    try:
        fn = AUDIT
        if fn is None:
            from hub.autonomy import audit
            fn = audit.record
        fn("user", "live_view_open", "livecam", entry_id, initiator="user", source="live_view")
    except Exception as e:  # noqa: BLE001 - never block viewing on audit trouble, but say so
        log.warning("live view audit failed: %s", e)
