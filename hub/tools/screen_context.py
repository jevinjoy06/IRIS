"""R2-07 L2: ``screen_explain`` - "what am I looking at" for the window the owner just captured.

The device (L1: ``Ctrl+Shift+L``) sends ONE in-memory frame with the app and window title; ``submit_frame`` keeps it in
RAM for ``TTL_S`` seconds. ``screen_explain`` takes that frame (consuming it), routes it to the local vision role and
returns the explanation. Rules:

* Owner-initiated only: needs the device the capture came from as the origin and a fresh frame from that same device,
  so a scheduled/proactive/autonomous task (no origin device, no frame) can never use it.
* Denylisted apps (password managers, banks, ...) are refused at submit AND again at explain; the image is dropped.
* The image is never written to disk and never becomes a memory fact. It is dropped after use unless ``keep=true``,
  which only keeps it in RAM a few minutes for follow-up questions. Only metadata reaches the privacy inventory
  (``screen_events``: time, device, app name, outcome; nothing for a refused app).
* The explanation is text a model read off a screen (could include injected text): flagged untrusted.
Egress class: local (the vision model runs on the hub). Not available to taint-free automation: gated by design.
"""
from __future__ import annotations

import logging
import time

from hub import models
from hub.privacy import inventory

log = logging.getLogger("iris.screen")

TTL_S = 90.0
KEEP_TTL_S = 300.0
MAX_IMAGE_B64 = 6_000_000
MAX_DEVICES = 4
# Mirrors clients/laptop/context_sensor.py DEFAULT_PRIVACY_APPS (the device checks this list first; the hub re-checks).
PRIVATE_APPS = (
    "1password", "bitwarden", "keepass", "lastpass", "dashlane", "enpass", "nordpass", "roboform", "keeper",
    "proton pass", "bank", "paypal", "venmo", "wallet", "chase", "wells fargo", "schwab", "fidelity", "vanguard",
    "coinbase", "binance",
)
PRIVATE_MESSAGE = "that window looks private (password manager, banking, ...); IRIS will not look at it"
DEFAULT_QUESTION = ("Explain what the user is looking at in this window: what it is, what any error or prompt means, "
                    "and what they could do next. Be brief.")

TOOL_DEFINITIONS = [
    {"type": "function", "function": {
        "name": "screen_explain",
        "description": "Explain the window the user just captured with Ctrl+Shift+L ('what am I looking at', 'what does "
                       "this error mean'). Only works right after they captured it; the picture is discarded afterwards "
                       "unless keep is true (kept in memory for a few minutes, never saved to disk).",
        "parameters": {"type": "object", "properties": {
            "question": {"type": "string", "description": "What to explain (default: what this window is and what to do)"},
            "keep": {"type": "boolean", "description": "Keep the capture in memory a few minutes for follow-ups"}},
            "required": []}}},
]
SCREEN_TOOL_NAMES = frozenset(d["function"]["name"] for d in TOOL_DEFINITIONS)

_frames: dict[str, dict] = {}          # device id -> {"image", "app", "window", "ts", "expires"}
NOW = time.time
CHAT = models.chat                     # tests swap these for fakes
HAS_VISION = models.has


def is_private(app: str, window: str, extra: tuple[str, ...] = ()) -> bool:
    hay = f"{window} {app}".lower()
    return any(p and p in hay for p in PRIVATE_APPS + tuple(str(x).strip().lower() for x in extra))


def submit_frame(device: str, image_b64: str, app: str = "", window: str = "") -> dict:
    """Hold one captured frame in memory for the owner's next question. Refuses private apps; never persists."""
    from hub import livecams
    if livecams.active():        # a live tile is on screen: no capture is kept at all
        return {"ok": False, "error": livecams.LIVE_REFUSAL, "live_view_active": True}
    dev = str(device or "")[:80]
    app, window = str(app or "")[:80], str(window or "")[:200]
    if not dev:
        return {"ok": False, "error": "unknown device"}
    if is_private(app, window):
        inventory.record_screen_event(dev, "", "refused_private")
        _frames.pop(dev, None)
        return {"ok": False, "error": PRIVATE_MESSAGE, "private": True}
    if not isinstance(image_b64, str) or not image_b64 or len(image_b64) > MAX_IMAGE_B64:
        return {"ok": False, "error": "the capture is empty or too large"}
    if dev not in _frames and len(_frames) >= MAX_DEVICES:
        oldest = min(_frames, key=lambda k: _frames[k]["ts"])
        _frames.pop(oldest, None)
    now = NOW()
    _frames[dev] = {"image": image_b64, "app": app, "window": window, "ts": now, "expires": now + TTL_S}
    return {"ok": True, "expires_in_s": int(TTL_S)}


def clear(device: str | None = None) -> None:
    if device is None:
        _frames.clear()
    else:
        _frames.pop(device, None)


def _take(device: str, keep: bool) -> dict | None:
    f = _frames.get(device)
    if f is None or f["expires"] < NOW():
        _frames.pop(device, None)
        return None
    if keep:
        f["expires"] = NOW() + KEEP_TTL_S
    else:
        _frames.pop(device, None)
    return f


async def screen_explain(question: str | None, keep: bool, origin_device_id: str | None) -> dict:
    from hub import livecams
    refusal = livecams.refusal_if_active()
    if refusal:
        _frames.pop(origin_device_id or "", None)
        return refusal
    if not origin_device_id:
        return {"ok": False, "error": "screen_explain only works when the user asks from their own device"}
    if not HAS_VISION("vision"):
        return {"ok": False, "error": "vision role not configured (set roles.vision in hub/models.json)"}
    f = _take(origin_device_id, keep)
    if f is None:
        return {"ok": False, "error": "no recent capture from this device; press Ctrl+Shift+L on the window first"}
    if is_private(f["app"], f["window"]):
        _frames.pop(origin_device_id, None)
        inventory.record_screen_event(origin_device_id, "", "refused_private")
        return {"ok": False, "error": PRIVATE_MESSAGE, "private": True}
    prompt = " ".join(str(question or DEFAULT_QUESTION).split())[:500]
    try:
        res = await CHAT("vision", [{"role": "user", "content": prompt, "images": [f["image"]]}], timeout=120)
    except Exception as e:  # noqa: BLE001 - vision failure is a tool error, never a crash; the frame is not retried
        log.info("screen_explain vision failed: %s", type(e).__name__)
        _frames.pop(origin_device_id, None)
        inventory.record_screen_event(origin_device_id, f["app"], "error")
        return {"ok": False, "error": "the vision model could not read that capture"}
    if not keep:
        f["image"] = ""                                 # drop our reference; a kept frame stays in RAM only
    inventory.record_screen_event(origin_device_id, f["app"], "explained", kept=keep)
    return {"ok": True, "app": f["app"], "explanation": str(res.content or "").strip()[:4000], "kept": bool(keep),
            "untrusted": True, "untrusted_source": "private"}


async def run(name: str, args: dict, origin_device_id: str | None = None) -> dict:
    a = args if isinstance(args, dict) else {}
    if name != "screen_explain":
        return {"ok": False, "error": f"unknown tool: {name}"}
    return await screen_explain(a.get("question"), a.get("keep") is True, origin_device_id)
