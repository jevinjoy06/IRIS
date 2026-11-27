"""HLS playlist parsing for live ingest (design section 2.1 / 2.5). Pure text handling; no network.

Refuses protected streams (EXT-X-KEY with METHOD != NONE, EXT-X-SESSION-KEY, SAMPLE-AES / FairPlay / Widevine
signalling) and any playlist whose variant, segment or init-map URL leaves the allow-list, is not http(s), or is a
literal private target. A refused playlist raises ``PlaylistError`` naming the reason (callers audit it).
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from urllib.parse import urljoin, urlsplit

MAX_PLAYLIST_BYTES = 256 * 1024
MAX_ENTRIES = 2000
MAX_LINE = 2048          # no legitimate tag or URI is longer; also bounds the attribute regex (quadratic on long lines)


class PlaylistError(ValueError):
    """The playlist is protected, malformed or points outside the allow-list."""


@dataclass
class Variant:
    url: str
    bandwidth: int = 0
    height: int = 0


@dataclass
class MediaPlaylist:
    segments: list[str] = field(default_factory=list)       # absolute, allow-listed, oldest first
    durations: list[float] = field(default_factory=list)
    init_map: str | None = None
    target_duration: float = 0.0


@dataclass
class MasterPlaylist:
    variants: list[Variant] = field(default_factory=list)


_ATTR = re.compile(r'([A-Z0-9-]+)=("[^"]*"|[^,]*)')


def _attrs(line: str) -> dict[str, str]:
    return {k: v.strip('"') for k, v in _ATTR.findall(line.split(":", 1)[1] if ":" in line else "")}


def _check_uri(raw: str, base: str, allowed_hosts: frozenset[str], relaxed: bool) -> str:
    uri = raw.strip()
    if not uri or any(ord(c) < 32 for c in uri):
        raise PlaylistError("empty or control-character URI in playlist")
    absolute = urljoin(base, uri)
    parts = urlsplit(absolute)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise PlaylistError(f"playlist URI has a non-http(s) scheme ({parts.scheme or 'none'})")
    if parts.scheme == "http" and not relaxed:
        raise PlaylistError("playlist URI is plain http")
    if parts.username or parts.password:
        raise PlaylistError("playlist URI carries credentials")
    if (parts.hostname or "").lower() not in allowed_hosts:
        raise PlaylistError(f"playlist URI host {parts.hostname!r} is not on the feed's allow-list")
    return absolute


def parse_playlist(text: str, base_url: str, allowed_hosts: frozenset[str], *, relaxed: bool = False
                   ) -> MasterPlaylist | MediaPlaylist:
    """Parse a master or media playlist. ``relaxed`` (tests only, with IRIS_FETCH_ALLOW_PRIVATE) allows plain http."""
    if len(text.encode("utf-8", "replace")) > MAX_PLAYLIST_BYTES:
        raise PlaylistError("playlist too large")
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    if any(len(ln) > MAX_LINE for ln in lines):
        raise PlaylistError("playlist line too long")
    if not lines or lines[0] != "#EXTM3U":
        raise PlaylistError("not an HLS playlist")
    if len(lines) > MAX_ENTRIES * 3:
        raise PlaylistError("playlist has too many entries")
    master = MasterPlaylist()
    media = MediaPlaylist()
    pending_variant: Variant | None = None
    pending_dur = 0.0
    for ln in lines[1:]:
        up = ln.upper()
        if up.startswith("#EXT-X-SESSION-KEY"):
            raise PlaylistError("protected stream (session key)")
        if "SAMPLE-AES" in up or "FAIRPLAY" in up or "WIDEVINE" in up or "PLAYREADY" in up or "ISO.23001-7" in up:
            raise PlaylistError("protected stream (DRM signalling)")
        if up.startswith("#EXT-X-KEY"):
            if _attrs(ln).get("METHOD", "").upper() != "NONE":
                raise PlaylistError("encrypted stream (EXT-X-KEY): not ours to decode")
            continue
        if up.startswith("#EXT-X-MAP"):
            uri = _attrs(ln).get("URI")
            if uri:
                media.init_map = _check_uri(uri, base_url, allowed_hosts, relaxed)
            continue
        if up.startswith("#EXT-X-STREAM-INF"):
            a = _attrs(ln)
            height = 0
            m = re.match(r"[0-9]{1,5}x([0-9]{1,5})$", a.get("RESOLUTION", ""))
            if m:
                height = int(m.group(1))
            bw = a.get("BANDWIDTH", "")
            pending_variant = Variant(url="", bandwidth=int(bw) if bw.isascii() and bw.isdigit() and len(bw) < 15 else 0,
                                      height=height)
            continue
        if up.startswith("#EXT-X-TARGETDURATION"):
            try:
                media.target_duration = float(ln.split(":", 1)[1])
            except (IndexError, ValueError):
                raise PlaylistError("bad target duration") from None
            continue
        if up.startswith("#EXTINF"):
            try:
                pending_dur = float(ln.split(":", 1)[1].split(",", 1)[0])
            except (IndexError, ValueError):
                pending_dur = 0.0
            continue
        if ln.startswith("#"):
            continue
        if pending_variant is not None:
            pending_variant.url = _check_uri(ln, base_url, allowed_hosts, relaxed)
            master.variants.append(pending_variant)
            pending_variant = None
        else:
            media.segments.append(_check_uri(ln, base_url, allowed_hosts, relaxed))
            media.durations.append(pending_dur)
            pending_dur = 0.0
    if master.variants:
        return master
    if not media.segments:
        raise PlaylistError("playlist has no segments")
    return media


def pick_variant(master: MasterPlaylist) -> Variant:
    """The lowest-bandwidth variant that is at least 360p tall; if none qualifies, the tallest available."""
    ok = [v for v in master.variants if v.height >= 360]
    if ok:
        return min(ok, key=lambda v: (v.bandwidth or 10**12, v.height))
    return max(master.variants, key=lambda v: (v.height, -(v.bandwidth or 0)))
