"""Hub-side READER of the GPU lease (ENV-04b). The lease is written by ``scripts/gpu_lease.py``.

While a lease is held by another process (a live e2e/QA run that drives Ollama), this hub yields the GPU: it skips
model warming and refuses a vision swap that would evict the resident model, so it never fights the leaseholder for
VRAM. It never writes, deletes or reclaims the lease file. Chat on the already-resident model is untouched.

Composes with GPU courtesy (``hub.models.courtesy_light`` when that module is present): ``yield_reason()`` is the one
question callers ask. ``IRIS_GPU_YIELD=0`` turns this off. The lease file format and location mirror
scripts/gpu_lease.py (IRIS_GPU_LEASE_DIR, default %LOCALAPPDATA%/IRIS-gpu/lease.json). Standard library only.
"""
from __future__ import annotations

import json
import os
import time
from pathlib import Path

ENV_DIR = "IRIS_GPU_LEASE_DIR"
ENV_HOLDER = "IRIS_GPU_LEASE_HOLDER"   # set by the leaseholder for its own child processes: they never yield to themselves


def lease_path() -> Path:
    if os.environ.get(ENV_DIR):
        return Path(os.environ[ENV_DIR]) / "lease.json"
    base = os.environ.get("LOCALAPPDATA") or str(Path.home() / ".local" / "share")
    return Path(base) / "IRIS-gpu" / "lease.json"


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        import ctypes
        k32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
        h = k32.OpenProcess(0x1000, False, pid)
        if not h:
            return False
        code = ctypes.c_ulong()
        ok = k32.GetExitCodeProcess(h, ctypes.byref(code))
        k32.CloseHandle(h)
        return bool(ok) and code.value == 259
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def current(now: float | None = None) -> dict | None:
    """The live lease, or None when free, expired, its holder is dead, or the file is unreadable. Read-only."""
    try:
        data = json.loads(lease_path().read_text(encoding="utf-8"))
        now = time.time() if now is None else now
        if not isinstance(data, dict) or float(data.get("expires_at", 0)) <= now or not _pid_alive(int(data.get("pid", 0))):
            return None
        return data
    except (OSError, ValueError, TypeError):
        return None


def held_by_other(now: float | None = None) -> dict | None:
    if os.environ.get("IRIS_GPU_YIELD", "1").strip().lower() in ("0", "false", "off", "no"):
        return None
    lease = current(now)
    if lease is None:
        return None
    mine = os.environ.get(ENV_HOLDER, "").strip()
    if mine and mine == str(lease.get("holder", "")):
        return None
    return lease


def yield_reason(now: float | None = None) -> str | None:
    """Why this hub must not load or swap models right now, or None. Lease first, then GPU courtesy if installed."""
    lease = held_by_other(now)
    if lease is not None:
        return f"GPU lease held by {lease.get('holder', '?')} ({lease.get('purpose', '') or 'no purpose given'})"
    try:
        from hub import models
        if getattr(models, "courtesy_light", lambda: False)():
            return "GPU courtesy (light) mode is active"
    except Exception:  # noqa: BLE001 - courtesy is optional; absence means no extra reason to yield
        pass
    return None
