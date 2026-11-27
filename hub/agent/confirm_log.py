"""Visibility for confirmation prompts: every ask and every answer is written to
the activity timeline (kinds ``confirmation_requested`` / ``confirmation_resolved``)
and to the ``iris.confirm`` logger, so we can see how often IRIS asks and why.

Event shapes are documented in docs/LOGGING-confirmations.md. Nothing here may
raise into the confirmation path: logging is observability, not control flow.
"""
from __future__ import annotations

import logging
import re
from typing import Any

log = logging.getLogger("iris.confirm")

PREVIEW_MAX = 200
DECISIONS = ("approved", "denied", "timeout", "auto_scope")

_REDACTIONS = [re.compile(p, re.IGNORECASE) for p in (
    r"(?<=bearer )[A-Za-z0-9._~+/=-]{8,}",
    r"(?<=basic )[A-Za-z0-9+/=]{8,}",
    r"\bsk-[A-Za-z0-9_-]{8,}",
    r"\b(?:ghp|gho|ghs|github_pat|xox[abprs]|AKIA|ASIA|AIza|tvly|irt_|idc_)[A-Za-z0-9_-]{8,}",
    r"\b(?:iat1|ios1)\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}",
)]
_KEYED = re.compile(
    r"((?:token|secret|password|passwd|pwd|api[_-]?key|apikey|auth|authorization|access[_-]?key)"
    r"[\"']?\s*[:=]\s*[\"']?)((?:bearer\s+|basic\s+)?[^\s&\"',;]+)", re.IGNORECASE)
_LONG_SECRET = re.compile(r"\b[A-Za-z0-9+/_-]{40,}\b")
_CTRL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")


def preview(text: Any, limit: int = PREVIEW_MAX) -> str:
    """Single-line, control-char-free, secret-redacted, length-capped preview."""
    out = _CTRL.sub(" ", str(text if text is not None else ""))
    out = _KEYED.sub(lambda m: m.group(1) + "[redacted]", out)
    for pat in _REDACTIONS:
        out = pat.sub("[redacted]", out)
    out = _LONG_SECRET.sub("[redacted]", out)
    out = " ".join(out.split())
    return out if len(out) <= limit else out[: limit - 1] + "…"


def requested(*, confirm_id: str, task_id: str | None, tool: str, risk: str,
              reasons: list[str], summary: str, device: str | None,
              scopes: list[str] | None = None) -> None:
    from hub import events
    prev = preview(summary)
    try:
        log.info("confirmation requested id=%s task=%s tool=%s risk=%s reasons=%s device=%s cmd=%s",
                 confirm_id, task_id, tool, risk, ",".join(reasons), device, prev)
    except Exception:  # pragma: no cover - logging must never break the gate
        pass
    try:
        events.emit_activity(
            "confirmation_requested", f"Asking to confirm {tool}", task_id=task_id,
            tool=tool, device=device, detail=prev,
            data={"confirm_id": confirm_id, "task_id": task_id, "tool": tool, "risk": risk,
                  "reasons": list(reasons), "command": prev, "device": device,
                  "scopes": list(scopes or ["once"])})
    except Exception as e:  # noqa: BLE001
        log.warning("could not record confirmation_requested: %s", e)


def resolved(*, confirm_id: str, task_id: str | None, tool: str, decision: str,
             scope: str, latency_s: float, device: str | None = None,
             note: str | None = None, via: str | None = None) -> None:
    from hub import events
    if decision not in DECISIONS:
        decision = "denied"
    latency = round(float(latency_s), 2)
    try:
        log.info("confirmation resolved id=%s task=%s tool=%s decision=%s scope=%s latency_s=%s%s",
                 confirm_id, task_id, tool, decision, scope, latency,
                 (f" note={note}" if note else "") + (f" via={via}" if via else ""))
    except Exception:  # pragma: no cover
        pass
    try:
        data = {"confirm_id": confirm_id, "task_id": task_id, "tool": tool,
                "decision": decision, "scope": scope, "latency_s": latency}
        if note:
            data["note"] = str(note)[:200]
        if via:
            data["via"] = str(via)[:32]
        events.emit_activity(
            "confirmation_resolved", f"Confirmation {decision}: {tool}", task_id=task_id,
            tool=tool, device=device, ok=decision in ("approved", "auto_scope"), data=data)
    except Exception as e:  # noqa: BLE001
        log.warning("could not record confirmation_resolved: %s", e)
