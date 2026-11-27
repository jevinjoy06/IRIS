"""R3-02b presence key: ONE physical keypress approves the single pending ordinary confirmation card.

Voice can never approve (unchanged). This is the delivery path for one approval on the device the owner is
sitting at. Every condition must hold, and the default for anything unknown is refusal:

* the device had physical input within ``PRESENT_WITHIN_S`` (the context sensor's idle time, injected here);
* exactly ONE confirmation is pending hub-wide (two or more: the keypress cannot say which one it meant);
* its risk class is an ordinary one (none/low/medium) and it is not flagged forever-gated (destructive, outbound,
  spend and home security always need the full card, so a destructive+outbound combination is refused too);
* the card has been pending at least ``MIN_CARD_AGE_S`` (a blind chord cannot approve a card that just appeared);
* at most one accepted-or-refused press per ``MIN_INTERVAL_S`` per device (a held-down or scripted chord is dropped);
* the answer goes through ``pending_confirmations.resolve`` with ``via='presence_key'``, so the routing rules
  (target/origin device only) and the session-owner binding still apply, and ``confirm_log`` records the channel.

Malware that can inject the chord has the same power as a mouse click on the card today; the rate limit and the
single-card rule bound what it can do. The press is a plain frame ``{"type": "presence_approve"}``: it carries no
request id, so it cannot name a card.
"""
from __future__ import annotations

import time
from typing import Callable

from hub import pending_confirmations as pc

VIA = "presence_key"
MIN_INTERVAL_S = 5.0
MIN_CARD_AGE_S = 1.5   # a card must have been on screen this long: a chord pressed for something else cannot approve a card that just appeared
MAX_DEVICES = 64
SAFE_RISKS = frozenset({"none", "low", "medium"})

_last_press: dict[str, float] = {}   # per device: one socket (or a device with a fake idle report) cannot burn another's window


def reset() -> None:
    _last_press.clear()


def press(device_id: str | None, idle_s: float | None, *, source: str | None, by: str | None = None,
          writer: bool | None = None, now: float | None = None,
          clock: Callable[[], float] = time.monotonic) -> dict:
    """Handle one press from ``device_id``. Returns ``{"ok": bool, "reason": str}``; never raises."""
    t = clock() if now is None else now
    if not device_id or not source:
        return {"ok": False, "reason": "unknown_device"}
    last = _last_press.get(device_id)
    if last is not None and 0 <= t - last < MIN_INTERVAL_S:
        return {"ok": False, "reason": "rate_limited"}
    if len(_last_press) >= MAX_DEVICES:
        _last_press.clear()
    _last_press[device_id] = t
    if isinstance(idle_s, bool) or not isinstance(idle_s, (int, float)) or idle_s < 0 or idle_s >= pc.PRESENT_WITHIN_S:
        return {"ok": False, "reason": "no_recent_input"}
    sole = pc.sole_pending()
    if sole is None:
        return {"ok": False, "reason": "not_exactly_one_pending"}
    request_id, meta = sole
    if not meta or meta.get("forever_gated") is not False or meta.get("risk") not in SAFE_RISKS:
        return {"ok": False, "reason": "needs_full_card"}
    if time.monotonic() - float(meta.get("at", 0.0)) < MIN_CARD_AGE_S:
        return {"ok": False, "reason": "card_too_new"}
    ok = pc.resolve(request_id, True, "once", None, source=source, via=VIA, by=by, writer=writer)
    return {"ok": ok, "reason": "approved" if ok else "not_your_card"}
