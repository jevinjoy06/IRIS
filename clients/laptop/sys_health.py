"""R2-09 D1 device health collector for the IRIS device agent.

Read-only. Every external command comes from the fixed ``ARGV`` table (no shell, no model-supplied arguments) and is
run with an explicit minimal environment. Each collector is isolated: one failing probe becomes an entry in
``errors`` and never aborts the report. ``run``, ``reboot_pending`` and ``free`` are injectable so tests use
recorded outputs and never run real commands.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
from pathlib import Path

CMD_TIMEOUT_S = 15
MAX_OUT = 200_000

_PS_DISKS = ("Get-PhysicalDisk | Select-Object FriendlyName,HealthStatus,OperationalStatus,MediaType,Size "
             "| ConvertTo-Json -Compress")

ARGV: dict[str, tuple[str, ...]] = {
    "battery": ("powercfg", "/batteryreport", "/xml", "/output"),   # output path appended at run time
    "disks": ("powershell", "-NoProfile", "-NonInteractive", "-Command", _PS_DISKS),
    "tailscale": ("tailscale", "status", "--json"),
}

_REBOOT_KEYS = (
    r"SOFTWARE\Microsoft\Windows\CurrentVersion\WindowsUpdate\Auto Update\RebootRequired",
    r"SOFTWARE\Microsoft\Windows\CurrentVersion\Component Based Servicing\RebootPending",
)


def _env() -> dict:
    """Minimal explicit environment for child processes (no inherited secrets)."""
    keep = ("PATH", "SystemRoot", "SYSTEMROOT", "WINDIR", "TEMP", "TMP", "ProgramFiles", "ProgramData", "USERPROFILE")
    return {k: os.environ[k] for k in keep if k in os.environ}


def _default_run(argv, env, timeout):
    p = subprocess.run(list(argv), env=env, capture_output=True, text=True, timeout=timeout,
                       stdin=subprocess.DEVNULL, shell=False)
    return p.returncode, p.stdout[:MAX_OUT], p.stderr[:2000]


def parse_battery(xml_text: str) -> dict | None:
    if not isinstance(xml_text, str) or "<!DOCTYPE" in xml_text or "<!ENTITY" in xml_text:
        return None
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        return None

    def num(tag):
        for el in root.iter():
            if el.tag.rsplit("}", 1)[-1] == tag and el.text and el.text.strip().isdigit():
                return int(el.text.strip())
        return None
    design, full, cycles = num("DesignCapacity"), num("FullChargeCapacity"), num("CycleCount")
    if not design:
        return None
    return {"design_mwh": design, "full_mwh": full,
            "health_pct": round(100.0 * full / design, 1) if full is not None else None, "cycles": cycles}


def parse_disks(text: str) -> list[dict]:
    try:
        data = json.loads(text)
    except (TypeError, ValueError):
        return []
    items = data if isinstance(data, list) else [data] if isinstance(data, dict) else []
    out = []
    for d in items[:16]:
        if not isinstance(d, dict):
            continue
        size = d.get("Size")
        out.append({"name": str(d.get("FriendlyName", ""))[:80], "health": str(d.get("HealthStatus", ""))[:20],
                    "status": str(d.get("OperationalStatus", ""))[:20], "media": str(d.get("MediaType", ""))[:20],
                    "size_gb": round(size / 2**30, 1) if isinstance(size, (int, float)) else None})
    return out


def parse_tailscale(text: str) -> dict | None:
    try:
        data = json.loads(text)
    except (TypeError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    peers = data.get("Peer") if isinstance(data.get("Peer"), dict) else {}
    me = data.get("Self") if isinstance(data.get("Self"), dict) else {}
    return {"state": str(data.get("BackendState", ""))[:30], "self_online": bool(me.get("Online")),
            "peers_online": sum(1 for p in peers.values() if isinstance(p, dict) and p.get("Online")),
            "peers_total": len(peers)}


def _reboot_pending() -> bool | None:
    try:
        import winreg
    except ImportError:
        return None
    for sub in _REBOOT_KEYS:
        try:
            winreg.CloseKey(winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, sub))
            return True
        except FileNotFoundError:
            continue
        except OSError:
            return None
    return False


def _default_free(path: str):
    u = shutil.disk_usage(path)
    return u.free, u.total


def collect(*, run=None, reboot_pending=None, free=None, platform: str | None = None,
            tmp_dir: Path | None = None) -> dict:
    """Build the health report. Never raises; failed probes are listed under ``errors``."""
    run = run or _default_run
    reboot_pending = reboot_pending or _reboot_pending
    free = free or _default_free
    platform = platform or sys.platform
    win = platform == "win32"
    env = _env()
    rep: dict = {"ok": True, "platform": platform, "battery": None, "disks": [], "disk_free": None,
                 "reboot_pending": None, "tailscale": None, "errors": {}}
    err = rep["errors"]

    def call(name, argv):
        rc, out, se = run(argv, env, CMD_TIMEOUT_S)
        if rc != 0:
            raise RuntimeError((se or f"exit {rc}").strip()[:120])
        return out

    if win:
        try:
            with tempfile.TemporaryDirectory(dir=str(tmp_dir) if tmp_dir else None) as td:
                xml_path = Path(td) / "battery.xml"
                call("battery", list(ARGV["battery"]) + [str(xml_path)])
                rep["battery"] = parse_battery(xml_path.read_text(encoding="utf-8", errors="replace"))
                if rep["battery"] is None:
                    err["battery"] = "no battery data"
        except Exception as e:  # noqa: BLE001 - isolate each probe
            err["battery"] = str(e)[:120]
        try:
            rep["disks"] = parse_disks(call("disks", list(ARGV["disks"])))
        except Exception as e:  # noqa: BLE001
            err["disks"] = str(e)[:120]
        try:
            rep["reboot_pending"] = reboot_pending()
        except Exception as e:  # noqa: BLE001
            err["reboot_pending"] = str(e)[:120]
    try:
        fr, tot = free(os.path.abspath(os.sep) if not win else os.environ.get("SystemDrive", "C:") + "\\")
        rep["disk_free"] = {"free_gb": round(fr / 2**30, 1), "total_gb": round(tot / 2**30, 1),
                            "free_pct": round(100.0 * fr / tot, 1) if tot else None}
    except Exception as e:  # noqa: BLE001
        err["disk_free"] = str(e)[:120]
    try:
        rep["tailscale"] = parse_tailscale(call("tailscale", list(ARGV["tailscale"])))
        if rep["tailscale"] is None:
            err["tailscale"] = "no tailscale data"
    except Exception as e:  # noqa: BLE001
        err["tailscale"] = str(e)[:120]
    return rep
