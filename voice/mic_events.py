"""Privacy P3 client stub: tell the hub that the mic woke, without sending any audio or text.

One ``POST /api/privacy/mic_event`` per wake with exactly ``{device, transcript_len, turn_ran, off_record}``.
The transcript LENGTH is the only content-derived value. Failures never break the voice loop.
``opener`` is the test seam (tests never touch the network).
"""
from __future__ import annotations

import json
import urllib.request
from typing import Callable
from urllib.parse import urlsplit, urlunsplit

FIELDS = ("device", "transcript_len", "turn_ran", "off_record")


def mic_event_url(hub_url: str) -> str:
    """ws://host:port/ws -> http://host:port/api/privacy/mic_event (wss -> https)."""
    parts = urlsplit(hub_url)
    scheme = {"ws": "http", "wss": "https"}.get(parts.scheme, parts.scheme or "http")
    return urlunsplit((scheme, parts.netloc, "/api/privacy/mic_event", "", ""))


def build_event(device: str, transcript_len: int, turn_ran: bool, off_record: bool) -> dict:
    return {"device": str(device)[:80], "transcript_len": max(0, min(int(transcript_len), 100000)),
            "turn_ran": bool(turn_ran), "off_record": bool(off_record)}


def post_mic_event(hub_url: str, token: str | None, event: dict, *, opener: Callable | None = None,
                   timeout: float = 3.0) -> bool:
    """Send one event; True on a 2xx answer. Only the four allowed fields are ever sent."""
    body = json.dumps({k: event[k] for k in FIELDS if k in event}).encode("utf-8")
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(mic_event_url(hub_url), data=body, headers=headers, method="POST")
    try:
        with (opener or urllib.request.urlopen)(req, timeout=timeout) as resp:
            return 200 <= int(getattr(resp, "status", 200)) < 300
    except Exception as exc:  # noqa: BLE001 - telemetry must never break listening
        print(f"[privacy] mic event not sent: {exc}")
        return False
