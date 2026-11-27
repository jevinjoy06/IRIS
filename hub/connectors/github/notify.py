"""GitHub notifications -> proactive signals.

Polling only (the hub is not internet-reachable). Runs ONE fixed, read-only call through the same ``gh``
plumbing as ``hub.tools.github_read`` (``gh api notifications``); this argv is a constant, never model-supplied,
and is not reachable from any tool. Notification titles are third-party text: they are length-capped, stripped of
control characters, and every signal carries ``taint='private'`` (strict) so a rule fired by it runs tainted.

State (``{"seen": {...}, "baseline": bool}``) is owned by the caller (the poller persists it); the first poll
after connecting is a silent baseline.
"""
from __future__ import annotations

import json
import logging

from hub.tools import github_read
from hub.tools.web_fetch import clean_echo

log = logging.getLogger("iris.connectors.github")

FIXED_ARGV = ["api", "notifications?per_page=30"]      # constant; read-only GET
MAX_SEEN = 500
INTERVAL_S = 120
_REASONS = {
    "review_requested": ("medium", "Review requested"),
    "mention": ("medium", "You were mentioned"),
    "team_mention": ("info", "Your team was mentioned"),
    "assign": ("medium", "Assigned to you"),
    "ci_activity": ("info", "CI activity"),
    "security_alert": ("high", "Security alert"),
}


def _signal(n: dict) -> dict | None:
    try:
        nid = str(n["id"])
        subject = n.get("subject") or {}
        repo = (n.get("repository") or {}).get("full_name") or "?"
        reason = str(n.get("reason") or "other")
        updated = str(n.get("updated_at") or "")
    except (KeyError, TypeError, AttributeError):
        return None
    sev, label = _REASONS.get(reason, ("info", reason.replace("_", " ").capitalize()))
    title = clean_echo(subject.get("title") or "", 120)
    if reason == "ci_activity" and "fail" not in title.lower():
        sev = "info"
    elif reason == "ci_activity":
        sev = "medium"
    return {"kind": "github", "key": f"{nid}@{updated}", "severity": sev,
            "title": f"{label} in {clean_echo(repo, 80)}", "detail": title,
            "data": {"reason": reason, "repo": clean_echo(repo, 80), "type": clean_echo(subject.get("type"), 30),
                     "untrusted_fields": ["detail"]},
            "taint": "private"}


async def poll(state: dict | None = None) -> tuple[list[dict], dict]:
    """(signals, new_state). Never raises: a missing/unauthenticated ``gh`` yields no signals and a state flag."""
    st = dict(state or {})
    seen: dict = dict(st.get("seen") or {})
    baseline = not st.get("baseline")
    try:
        code, out, err = await github_read._run_gh(FIXED_ARGV)
    except FileNotFoundError:
        return [], {**st, "status": "gh_missing"}
    except Exception as e:  # noqa: BLE001 - polling must never crash the poller
        log.warning("github notifications poll failed: %s", type(e).__name__)
        return [], {**st, "status": "error"}
    if code != 0:
        low = err.lower()
        status = "needs_login" if ("auth login" in low or "not logged in" in low or "gh_token" in low) else "error"
        return [], {**st, "status": status}
    try:
        items = json.loads(out)
        if not isinstance(items, list):
            raise ValueError
    except ValueError:
        return [], {**st, "status": "error"}
    signals = []
    for n in items:
        if not isinstance(n, dict):
            continue
        sig = _signal(n)
        if sig is None or sig["key"] in seen:
            continue
        seen[sig["key"]] = 1
        if not baseline:
            signals.append(sig)
    while len(seen) > MAX_SEEN:
        seen.pop(next(iter(seen)))
    return signals, {"seen": seen, "baseline": True, "status": "ok"}
