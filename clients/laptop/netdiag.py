"""R4-04a: connection diagnosis for the CLI client (python port of electron/lib/netdiag.js).

``diagnose(facts)`` follows the ladder of docs/plans/2026-11-20-design-review-r4.md section 1.3, first match wins, and
is tested against the same fixture as the JS (tests/fixtures/netdiag_cases.json). ``describe(result)`` returns the
owner-facing title/body/button from the fixture's copy table (one sentence, one button, no file paths).
Standard library only; read-only checks (one `tailscale status --json`, one TCP connect).
"""
from __future__ import annotations

import json
import shutil
import socket
import subprocess
from typing import Any
from urllib.parse import urlparse

STATE_IDS = {1: "ts-missing", 2: "ts-off", 3: "ts-other-account", 4: "hub-offline", 5: "hub-not-running",
             6: "hub-changed", 7: "device-removed", 8: "ollama-degraded", 9: "safe-mode", 10: "relay"}


COPY: dict[str, dict[str, Any]] = {
    "ts-missing": {"title": "Tailscale isn’t installed on this laptop", "body": "IRIS uses it to reach your desktop privately.", "button": "Get Tailscale"},
    "ts-off": {"title": "Tailscale is off on this laptop", "body": "Turn it on from the icon near the clock. IRIS reconnects by itself.", "button": "Open Tailscale"},
    "ts-other-account": {"title": "This laptop is on a different Tailscale account", "body": "Sign in with the account you use on your desktop.", "button": "Details"},
    "hub-offline": {"title": "Your desktop is offline", "body": "Last seen {last_seen}. It may be asleep or turned off.", "button": "Retry"},
    "hub-not-running": {"title": "Your desktop is on, but IRIS isn’t running there", "body": "Start IRIS on the desktop. If it keeps happening, it may be crashing: we’ll show why once it’s back.", "button": "Retry"},
    "hub-changed": {"title": "This isn’t the hub you paired with", "body": "Someone else’s computer, or your desktop was reinstalled. Nothing was sent.", "button": "Re-pair"},
    "device-removed": {"title": "This laptop was removed from IRIS", "body": "Pair it again from your desktop’s Devices page.", "button": "Pair again"},
    "ollama-degraded": {"title": "IRIS is connected but can’t think right now", "body": "The model runner on your desktop stopped answering. IRIS is restarting it.", "button": ""},
    "safe-mode": {"title": "IRIS restarted in safe mode", "body": "Because: {reason}. Proactive features are off until you restart normally.", "button": "Restart normally"},
    "relay": {"title": "", "body": "Connected over Tailscale relay: a bit slower", "button": ""},
}


def diagnose(facts: dict[str, Any]) -> dict[str, Any]:
    f = facts or {}
    ts = f.get("tailscale") or {}

    def out(state: int) -> dict[str, Any]:
        sm = f.get("safe_mode") or {}
        return {"state": state, "id": STATE_IDS.get(state),
                "facts": {"last_seen": ts.get("last_seen"), "peer_name": ts.get("peer_name"),
                          "backend_state": ts.get("backend"), "reason": sm.get("reason") if isinstance(sm, dict) else None}}

    if not f.get("local_hub"):
        if ts.get("cli") is False:
            return out(1)
        if ts.get("backend") and ts["backend"] != "Running":
            return out(2)
        if ts.get("hub_peer") == "missing":
            return out(3)
        if ts.get("peer_online") is False:
            return out(4)
    if f.get("tcp") in ("refused", "timeout"):
        return out(5)
    if f.get("identity") == "mismatch":
        return out(6)
    if f.get("close_code") == 4401 and f.get("refresh_error") == "invalid_grant" and f.get("oauth_device"):
        return out(7)
    if f.get("connected") and f.get("ollama") == "degraded":
        return out(8)
    if f.get("connected") and isinstance(f.get("safe_mode"), dict) and f["safe_mode"].get("active"):
        return out(9)
    if f.get("connected") and f.get("route") == "relay":
        return out(10)
    return out(0)


def describe(result: dict[str, Any]) -> dict[str, str] | None:
    """Title, body and button for a diagnosis, or None when nothing is wrong."""
    rid = result.get("id")
    if not rid:
        return None
    c = COPY[rid]
    facts = result.get("facts") or {}
    body = c["body"].format(last_seen=facts.get("last_seen") or "a while ago", reason=facts.get("reason") or "an unknown reason")
    return {"title": c["title"], "body": body, "button": c["button"]}


def _tailscale_status() -> dict[str, Any]:
    exe = shutil.which("tailscale")
    if not exe:
        return {"missing": True}
    try:
        p = subprocess.run([exe, "status", "--json"], capture_output=True, text=True, timeout=3, check=False)
        return json.loads(p.stdout) if p.returncode == 0 else {"error": True}
    except (OSError, subprocess.SubprocessError, ValueError):
        return {"error": True}


def _tcp(host: str, port: int, timeout: float = 2.0) -> str:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return "open"
    except ConnectionRefusedError:
        return "refused"
    except OSError:
        return "timeout"


def gather_facts(hub_url: str, connected: bool = False, close_code: int | None = None, refresh_error: str | None = None,
                 oauth_device: bool = True, hub_status: dict | None = None) -> dict[str, Any]:
    u = urlparse(hub_url.replace("ws://", "http://", 1).replace("wss://", "https://", 1))
    host, port = (u.hostname or ""), (u.port or 7865)
    local = host in ("localhost", "127.0.0.1", "::1")
    facts: dict[str, Any] = {
        "local_hub": local, "tailscale": {"cli": True, "backend": None, "hub_peer": "unknown", "peer_online": None, "last_seen": None, "peer_name": None},
        "tcp": "unknown", "identity": "unknown", "close_code": close_code, "refresh_error": refresh_error, "oauth_device": oauth_device,
        "ollama": ((hub_status or {}).get("ollama") or {}).get("status"), "safe_mode": (hub_status or {}).get("safe_mode"),
        "route": "unknown", "connected": connected}
    if not host:
        return facts
    if not local:
        st = _tailscale_status()
        if st.get("missing"):
            facts["tailscale"]["cli"] = False
        elif not st.get("error"):
            facts["tailscale"]["backend"] = st.get("BackendState")
            if st.get("BackendState") == "Running":
                peer = next((p for p in (st.get("Peer") or {}).values() if host in (p.get("TailscaleIPs") or []) or str(p.get("HostName", "")).lower() == host.lower()), None)
                if host.startswith("100.") or peer:
                    facts["tailscale"]["hub_peer"] = "found" if peer else "missing"
                    if peer:
                        facts["tailscale"]["peer_online"] = peer.get("Online") is True
                        facts["tailscale"]["peer_name"] = str(peer.get("HostName") or "")[:63] or None
                        facts["route"] = "relay" if peer.get("Relay") and not peer.get("CurAddr") else "direct"
    ts = facts["tailscale"]
    if local or (ts["cli"] and (ts["backend"] in (None, "Running")) and ts["hub_peer"] != "missing" and ts["peer_online"] is not False):
        facts["tcp"] = _tcp(host, port)
    return facts
