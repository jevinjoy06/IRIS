"""Direct, model-free dispatch of a FIXED set of read-only probes to a device.

Used by ``scripts/live_devices_check.py`` over the client WebSocket
(``{"type":"diag_exec","probe":...}``). It is NOT a general remote-exec path: the client picks a probe
name (and a short nonce for ``echo``), the hub builds the command from a fixed template, so a stolen
client token gains nothing beyond what the chat model could already be asked to do.

The result says which device really answered (registry id/name, hub or agent), so the checker can prove
the reply came from the targeted machine.
"""
from __future__ import annotations

import re
import time

from hub import devices
from hub.tools import remote_exec

NONCE = re.compile(r"[A-Za-z0-9]{4,24}")
MAX_OUT = 2000

# PowerShell on Windows (the shell every IRIS agent uses there). Read-only, no redirects.
# The probe runs through the agent's command shell (cmd on Windows), so the PowerShell body is wrapped in an
# explicit ``powershell -NoProfile -Command "..."``; it uses single quotes only so the double-quote wrap is safe.
_SYSINFO_PS = ("'cpu=' + (Get-CimInstance Win32_Processor | Measure-Object -Property LoadPercentage -Average)"
               ".Average + ' battery=' + (Get-CimInstance Win32_Battery | Select-Object -First 1)"
               ".EstimatedChargeRemaining")
_SYSINFO = f'powershell -NoProfile -NonInteractive -Command "{_SYSINFO_PS}"'
PROBES = ("hostname", "echo", "sysinfo")


def build_command(probe: str, nonce: str | None) -> tuple[str | None, str | None]:
    if probe == "hostname":
        return "hostname", None
    if probe == "echo":
        if not isinstance(nonce, str) or not NONCE.fullmatch(nonce):
            return None, "echo needs a nonce of 4-24 letters/digits"
        return f"echo iris-{nonce}", None
    if probe == "sysinfo":
        return _SYSINFO, None
    return None, f"unknown probe {probe!r}; choose one of {', '.join(PROBES)}"


async def run(msg: dict, origin_device_id: str | None, ws) -> dict:
    """Run one probe; always returns a ``diag_result`` frame (never raises)."""
    probe = msg.get("probe")
    request_id = msg.get("request_id") if isinstance(msg.get("request_id"), str) else None
    out: dict = {"type": "diag_result", "request_id": request_id, "probe": probe, "ok": False,
                 "origin_device_id": origin_device_id}
    started = time.monotonic()
    try:
        command, err = build_command(str(probe), msg.get("nonce"))
        if command is None:
            out["error"] = err
            return out
        target = msg.get("target_device")
        if target is not None and not isinstance(target, str):
            out["error"] = "target_device must be a string"
            return out
        try:
            req_timeout = int(msg.get("timeout", 30))
        except (TypeError, ValueError):
            req_timeout = 30
        out["timeout_s"] = max(1, min(req_timeout, 30))  # the cap execute_remote applies
        ref = target or origin_device_id
        if ref is None:
            out["error"] = "no target device specified and no origin device known"
            return out
        resolved, rerr = devices.resolve_device(ref)
        if resolved is None:
            out["error"] = rerr or f"device '{ref}' is not currently connected"
            return out
        entry = devices._devices.get(resolved)
        out.update(target_device_id=resolved, device_name=entry.device_name if entry else None,
                   is_hub=devices.is_hub_device(resolved))
        res = await remote_exec.execute_remote(command, False, resolved, origin_device_id, ws,
                                               out["timeout_s"], risk="none")
        out["ok"] = bool(res.get("ok", res.get("returncode") == 0))
        out["stdout"] = str(res.get("stdout") or "")[:MAX_OUT]
        out["stderr"] = str(res.get("stderr") or "")[:MAX_OUT]
        out["returncode"] = res.get("returncode")
        if res.get("error"):
            out["error"] = str(res["error"])[:MAX_OUT]
        return out
    except Exception as e:  # noqa: BLE001 - the checker must get a frame, not a dead socket
        out["error"] = f"diag failed: {type(e).__name__}: {e}"
        return out
    finally:
        out["elapsed_ms"] = int((time.monotonic() - started) * 1000)
