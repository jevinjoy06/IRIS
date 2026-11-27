"""Ollama stall detection and (opt-in) recovery. See docs/OLLAMA-RELIABILITY.md.

Ollama can wedge: a request that needs a *model swap* accepts the connection and
then never sends a byte, while the already-resident model keeps answering. The
hub cannot fix that from the outside, but it can (1) notice quickly, (2) say so
honestly instead of hanging each turn for 75 s, and (3) keep working on the
model that still answers.

State kept here (process-global, read by /status and the doctor):

    status     "ok" | "degraded"      degraded = Ollama itself stopped answering
    stalled    {model: ts}            a swap TO this model hung; Ollama still answers
    canary     last canary result

A canary is a 1-token generate on the *resident* model with a short timeout. It
runs only after a timeout/cancel incident (never on a timer), only when no agent
call is in flight, single-flight and rate-limited.
"""
from __future__ import annotations

import asyncio
import logging
import os
import shutil
import subprocess
import sys
import time
from typing import Any, Callable

import httpx

log = logging.getLogger("iris.ollama_health")

CANARY_TIMEOUT_S = float(os.environ.get("IRIS_CANARY_TIMEOUT_S", "15"))
CANARY_MIN_GAP_S = float(os.environ.get("IRIS_CANARY_MIN_GAP_S", "10"))
PROBE_INTERVAL_S = float(os.environ.get("IRIS_DEGRADED_PROBE_S", "20"))  # re-test while degraded
STALL_TTL_S = float(os.environ.get("IRIS_MODEL_STALL_TTL_S", "180"))     # how long a swap-stall mark lives
IDLE_WAIT_S = float(os.environ.get("IRIS_CANARY_IDLE_WAIT_S", "20"))
RESTART_COOLDOWN_S = float(os.environ.get("IRIS_OLLAMA_RESTART_COOLDOWN_S", "600"))

RESTART_FIX = (
    "Restart Ollama: in PowerShell run  Stop-Process -Name 'ollama app','ollama' -Force ; "
    "Start-Process \"$env:LOCALAPPDATA\\Programs\\Ollama\\ollama app.exe\"  "
    "(if http://localhost:11434 still does not answer, run  ollama serve  in a terminal), "
    "then check with  ollama ps . Optional auto-recovery: set the hub setting ollama_auto_restart to true."
)


def enabled() -> bool:
    """Master switch (tests turn it off by default; the canary/notice machinery is inert)."""
    return os.environ.get("IRIS_OLLAMA_HEALTH", "1").strip().lower() not in ("0", "false", "no", "off")


class _State:
    def __init__(self) -> None:
        self.status = "ok"
        self.reason = ""
        self.since: float | None = None
        self.stalled: dict[str, float] = {}
        self.canary: dict[str, Any] | None = None
        self.last_canary_at = 0.0
        self.last_restart_at = 0.0
        self.restarts = 0
        self.last_restart_result = ""
        self.checking: asyncio.Task | None = None
        self.tasks: set[asyncio.Task] = set()


_s = _State()

# R14 hooks: the supervisor observes state changes and (optionally) takes over the restart decision.
_listeners: list[Callable[..., Any]] = []
_restart_policy: Callable[[str], Any] | None = None


def reset() -> None:
    """Forget everything (tests)."""
    global _s, _restart_policy
    _s = _State()
    _restart_policy = None
    _listeners.clear()


def add_state_listener(fn: Callable[..., Any]) -> None:
    """``fn(event, **info)`` for event in incident | stalled | degraded | ok. Must not block; errors are logged."""
    if fn not in _listeners:
        _listeners.append(fn)


def remove_state_listener(fn: Callable[..., Any]) -> None:
    if fn in _listeners:
        _listeners.remove(fn)


def set_restart_policy(fn: Callable[[str], Any] | None) -> None:
    """Inject the restart decision (R14 supervisor). While set, ``mark_degraded`` hands the reason to ``fn`` and
    never restarts Ollama itself. ``None`` restores the built-in opt-in behaviour."""
    global _restart_policy
    _restart_policy = fn


def _emit(event: str, **info: Any) -> None:
    for fn in list(_listeners):
        try:
            fn(event, **info)
        except Exception:  # noqa: BLE001 - an observer must never break health tracking
            log.exception("ollama_health listener failed on %s", event)


# --------------------------------------------------------------------------- state

def is_degraded() -> bool:
    return _s.status == "degraded"


def reason() -> str:
    return _s.reason


def degraded_message(model: str | None = None) -> str:
    """The honest sentence a failed turn shows the user."""
    if model and not is_degraded():
        return (f"Ollama stopped responding while loading {model}, so I can't use it right now. "
                f"{RESTART_FIX}")
    return f"Ollama stopped responding ({_s.reason or 'no answer'}), so I can't think right now. {RESTART_FIX}"


def model_stalled(model: str) -> bool:
    ts = _s.stalled.get(model)
    if ts is None:
        return False
    if time.monotonic() - ts > STALL_TTL_S:
        _s.stalled.pop(model, None)
        return False
    return True


def stalled_models() -> list[str]:
    return [m for m in list(_s.stalled) if model_stalled(m)]


def mark_model_stalled(model: str) -> None:
    first = model not in _s.stalled
    _s.stalled[model] = time.monotonic()
    if first:
        _emit("stalled", model=model)
        log.warning("ollama: swap to %s stalled; routing to the resident model until it recovers", model)
        _notice(f"Ollama could not load {model} (no response)",
                f"Using the already-loaded model where possible. {RESTART_FIX}")


def clear_model(model: str) -> None:
    if _s.stalled.pop(model, None) is not None:
        log.info("ollama: %s is responding again", model)


def mark_degraded(why: str) -> None:
    if _s.status == "degraded":
        _s.reason = why
        return
    _s.status, _s.reason, _s.since = "degraded", why, time.time()
    print(f"[ollama] DEGRADED: {why}. {RESTART_FIX}", flush=True)
    _emit("degraded", why=why)
    if _restart_policy is not None:
        try:
            _restart_policy(why)  # the supervisor decides (and tells the owner); no built-in restart
        except Exception:  # noqa: BLE001
            log.exception("restart policy failed")
        return
    _notice("Ollama stopped responding — restart it", f"{why}. {RESTART_FIX}")
    _maybe_auto_restart()


def mark_ok(note: str = "") -> None:
    if _s.status != "degraded":
        return
    _s.status, _s.reason, _s.since = "ok", "", None
    _emit("ok", note=note)
    print(f"[ollama] recovered{': ' + note if note else ''}", flush=True)
    _notice("Ollama is responding again", note)


def snapshot() -> dict:
    """JSON-safe view for /status and the doctor."""
    return {
        "status": _s.status,
        "reason": _s.reason,
        "since": _s.since,
        "stalled_models": stalled_models(),
        "canary": dict(_s.canary) if _s.canary else None,
        "auto_restart": _auto_restart_enabled(),
        "restarts": _s.restarts,
        "fix": RESTART_FIX if _s.status == "degraded" or _s.stalled else "",
    }


SWAP_ETA_DEFAULT_S = 15  # one model swap costs 10-20 s on the 16 GB GPU (see hub/models.py residency notes)


async def eta(role_model: str | None, *, resident=None) -> dict:
    """R3-01b: how long the next turn is likely to take to start, as a voice_ack payload.

    ``{"eta_class": "instant"|"swap", "model_resident": bool|None, "eta_s": int}`` (``eta_s`` only for swap).
    ``swap`` means the role model is not in /api/ps, so the first token waits for a load. ``resident`` is an
    async callable returning ``{model: ctx}`` (default ``models.resident_models``); never raises.
    """
    if not role_model:
        return {"eta_class": "instant", "model_resident": None}
    try:
        if resident is None:
            from hub import models
            if not models.residency_routing_enabled():
                return {"eta_class": "instant", "model_resident": None}
            resident = models.resident_models
        loaded = await resident()
    except Exception as exc:  # noqa: BLE001 - a failed probe must never block the ack
        log.info("eta probe failed: %s", exc)
        return {"eta_class": "instant", "model_resident": None}
    if role_model in loaded:
        return {"eta_class": "instant", "model_resident": True}
    try:
        secs = int(os.environ.get("IRIS_SWAP_ETA_S", SWAP_ETA_DEFAULT_S))
    except ValueError:
        secs = SWAP_ETA_DEFAULT_S
    return {"eta_class": "swap", "model_resident": False, "eta_s": max(1, secs)}


def _notice(title: str, detail: str = "") -> None:
    """User-visible activity event; observability must never raise."""
    try:
        from hub import events
        events.emit_activity("proactive", title, detail=detail or None, ok=False,
                             data={"source": "ollama_health"})
    except Exception as e:  # noqa: BLE001
        log.debug("ollama notice not emitted: %s", e)


# --------------------------------------------------------------------------- probes

async def canary(model: str | None = None, timeout: float | None = None) -> tuple[bool, str]:
    """1-token generate on ``model`` (default: a resident one). Returns (ok, detail).
    Never raises. With nothing resident it only checks the server answers."""
    from hub import models
    timeout = CANARY_TIMEOUT_S if timeout is None else timeout
    t0 = time.monotonic()
    try:
        ctxs: dict[str, int] = {}
        if model is None:
            try:
                async with models._client(min(5.0, timeout)) as c:
                    r = await c.get("/api/ps")
                    r.raise_for_status()
                    items = r.json().get("models") or []
                    names = [m.get("name") or m.get("model") for m in items]
                    ctxs = {(m.get("name") or m.get("model")): int(m.get("context_length") or 0) for m in items}
            except (httpx.HTTPError, ValueError) as e:
                return _record(False, None, t0, f"/api/ps did not answer ({type(e).__name__})")
            names = [n for n in names if n]
            if not names:
                return _record(True, None, t0, "server answers (nothing resident)")
            agent = models.models_for("agent")
            model = next((n for n in names if n in agent), names[0])
        # Same num_ctx the model is loaded with: a different one would make Ollama reload it.
        opts = {"num_predict": 1}
        if ctxs.get(model):
            opts["num_ctx"] = ctxs[model]
        body = {"model": model, "prompt": "hi", "stream": False, "keep_alive": models.keep_alive_for("agent"),
                "options": opts}
        async with models._client(timeout) as c:
            r = await asyncio.wait_for(c.post("/api/generate", json=body), timeout)
            r.raise_for_status()
        return _record(True, model, t0, "ok")
    except (httpx.HTTPError, asyncio.TimeoutError, ValueError) as e:
        return _record(False, model, t0, f"no answer within {timeout:.0f}s" if isinstance(
            e, (asyncio.TimeoutError, httpx.TimeoutException)) else f"{type(e).__name__}: {e}")


def _record(ok: bool, model: str | None, t0: float, detail: str) -> tuple[bool, str]:
    _s.last_canary_at = time.monotonic()
    _s.canary = {"ok": ok, "model": model, "detail": detail, "at": time.time(),
                 "ms": int((time.monotonic() - t0) * 1000)}
    return ok, detail


async def _wait_idle() -> None:
    from hub import models
    ev = models._idle_event()
    try:
        await asyncio.wait_for(ev.wait(), IDLE_WAIT_S)
    except asyncio.TimeoutError:
        pass


async def check(trigger: str = "") -> bool:
    """Post-incident verification: refresh /api/ps, canary the resident model, and
    update degraded status. Single-flight; returns True when Ollama answers."""
    if _s.checking is not None and not _s.checking.done() and _s.checking is not asyncio.current_task():
        try:
            await asyncio.shield(_s.checking)
        except Exception:  # noqa: BLE001
            pass
        return not is_degraded()
    await _wait_idle()
    from hub import models
    models._ps_cache = None  # the stalled/cancelled call changed what is resident
    ok, detail = await canary()
    if ok:
        mark_ok("canary answered")
    else:
        mark_degraded(f"canary failed after {trigger or 'incident'}: {detail}")
    return ok


def note_incident(model: str, *, stalled: bool, loading: bool) -> None:
    """A first-token/inactivity stall (``stalled``) or a cancellation hit ``model``.
    Schedules one background verification; a stalled *load* also marks the model."""
    if not enabled():
        return
    _emit("incident", model=model, stalled=stalled, loading=loading)
    if stalled and loading:
        mark_model_stalled(model)
    if time.monotonic() - _s.last_canary_at < CANARY_MIN_GAP_S:
        return
    if _s.checking is not None and not _s.checking.done():
        return
    try:
        task = asyncio.get_running_loop().create_task(check(f"{'stall' if stalled else 'cancel'} on {model}"))
    except RuntimeError:
        return
    _s.checking = task
    _s.tasks.add(task)
    task.add_done_callback(_s.tasks.discard)
    task.add_done_callback(lambda t: t.cancelled() or t.exception())  # retrieve, never raise


async def gate() -> str | None:
    """Called before every model request. None = go ahead; else the message to fail with.
    While degraded it re-tests at most every PROBE_INTERVAL_S so a recovered Ollama is
    noticed without any timer."""
    if not enabled() or not is_degraded():
        return None
    if time.monotonic() - _s.last_canary_at >= PROBE_INTERVAL_S:
        await check("recovery probe")
    return degraded_message() if is_degraded() else None


# --------------------------------------------------------------------------- opt-in restart

def _auto_restart_enabled() -> bool:
    try:
        from hub import settings
        return bool(settings.get("ollama_auto_restart"))
    except Exception:  # noqa: BLE001
        return False


_run_cmd: Callable[..., Any] = subprocess.run
_spawn: Callable[..., Any] = subprocess.Popen


def _ollama_app_path() -> str | None:
    local = os.environ.get("LOCALAPPDATA")
    if local:
        p = os.path.join(local, "Programs", "Ollama", "ollama app.exe")
        if os.path.exists(p):
            return p
    return None


def ollama_log_path() -> str:
    """Persistent Ollama server log (the app's own server.log was empty after a wedge)."""
    base = os.environ.get("IRIS_LOG_DIR")
    if not base:
        local = os.environ.get("LOCALAPPDATA")
        base = os.path.join(local, "IRIS", "logs") if local else os.path.join(os.path.expanduser("~"), ".iris", "logs")
    os.makedirs(base, exist_ok=True)
    return os.path.join(base, "ollama.log")


_hub_ollama: dict[str, Any] = {"proc": None}   # the Popen of the `ollama serve` THIS hub launched (R4-F L6)
_OLLAMA_NAMES = frozenset({"ollama", "ollama.exe"})


def _out(res: Any) -> str:
    out = getattr(res, "stdout", None)
    return out if isinstance(out, str) else ""


def _configured_port() -> int:
    from urllib.parse import urlparse
    try:
        from hub import models
        return urlparse(models._ollama_root()).port or 11434
    except Exception:  # noqa: BLE001 - unparseable config: the default port
        return 11434


def _listener_pid(port: int) -> int | None:
    """PID listening on loopback (or wildcard) ``port``; never a LAN-address listener, never a connected client."""
    try:
        if sys.platform == "win32":
            for line in _out(_run_cmd(["netstat", "-ano", "-p", "TCP"], capture_output=True, text=True, timeout=10)).splitlines():
                f = line.split()
                if len(f) >= 5 and f[0] == "TCP" and f[3] == "LISTENING":
                    host, _, p = f[1].rpartition(":")
                    if p == str(port) and host in ("127.0.0.1", "[::1]", "0.0.0.0", "[::]"):
                        return int(f[4])
            return None
        out = _out(_run_cmd(["lsof", "-nP", f"-iTCP:{port}", "-sTCP:LISTEN", "-t"], capture_output=True, text=True, timeout=10))
        return int(out.split()[0]) if out.split() else None
    except (ValueError, OSError, subprocess.SubprocessError) as e:
        print(f"[ollama] could not identify the listener on :{port}: {e}", flush=True)
        return None


def _is_ollama_process(pid: int) -> bool:
    """Port-owner verification: the process must really be an Ollama binary before it is ever killed."""
    try:
        if sys.platform == "win32":
            out = _out(_run_cmd(["tasklist", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"], capture_output=True, text=True, timeout=10))
            name = out.strip().split(",")[0].strip('"')
        else:
            name = _out(_run_cmd(["ps", "-p", str(pid), "-o", "comm="], capture_output=True, text=True, timeout=10)).strip()
        return os.path.basename(name).lower() in _OLLAMA_NAMES
    except (OSError, subprocess.SubprocessError):
        return False


def _kill_pid(pid: int) -> None:
    if sys.platform == "win32":
        _run_cmd(["taskkill", "/F", "/T", "/PID", str(pid)], capture_output=True, timeout=15)
    else:
        _run_cmd(["kill", "-TERM", str(pid)], capture_output=True, timeout=10)


def restart_ollama() -> str:
    """Restart the owner's Ollama. Kills ONLY the `ollama serve` this hub launched (while it is alive), else only the
    process listening on the configured loopback port after verifying that it is an Ollama binary; never every
    process called ollama (WSL/Docker/other-user instances stay untouched). Blocking; call via a thread."""
    proc = _hub_ollama.get("proc")
    pid = proc.pid if proc is not None and proc.poll() is None else None
    if pid is None:
        port = _configured_port()
        pid = _listener_pid(port)
        if pid is not None and not _is_ollama_process(pid):
            return f"refused: pid {pid} owns port {port} but is not ollama; nothing killed"
    if pid is not None:
        _kill_pid(pid)
        _hub_ollama["proc"] = None
        time.sleep(1.0)
        if _listener_pid(_configured_port()) is not None:
            return "ollama came back on its own (tray app); not launching a second server"
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(subprocess, "DETACHED_PROCESS", 0) if sys.platform == "win32" else 0
    exe = shutil.which("ollama")
    if exe:
        # `ollama serve` with output appended to a persistent log, so the next wedge leaves evidence.
        logf = open(ollama_log_path(), "ab")
        logf.write(f"\n--- IRIS restarted ollama serve at {time.strftime('%Y-%m-%d %H:%M:%S')} ---\n".encode())
        logf.flush()
        kw: dict[str, Any] = {"close_fds": True, "stdout": logf, "stderr": subprocess.STDOUT}
        if flags:
            kw["creationflags"] = flags
        _hub_ollama["proc"] = _spawn([exe, "serve"], **kw)
        return f"relaunched ollama serve (log: {ollama_log_path()})"
    app = _ollama_app_path() if sys.platform == "win32" else None
    if app:
        _spawn([app], creationflags=flags, close_fds=True)
        return f"relaunched {app} (no ollama on PATH, so no persistent log)"
    return "could not find ollama to relaunch"


def _maybe_auto_restart() -> None:
    if not _auto_restart_enabled():
        return
    now = time.monotonic()
    if _s.last_restart_at and now - _s.last_restart_at < RESTART_COOLDOWN_S:
        print(f"[ollama] auto-restart skipped: last restart {now - _s.last_restart_at:.0f}s ago "
              f"(cooldown {RESTART_COOLDOWN_S:.0f}s)", flush=True)
        return
    _s.last_restart_at = now
    _s.restarts += 1
    try:
        task = asyncio.get_running_loop().create_task(_auto_restart())
    except RuntimeError:
        return
    _s.tasks.add(task)
    task.add_done_callback(_s.tasks.discard)


async def _auto_restart() -> None:
    print("[ollama] !!! ollama_auto_restart is ON and Ollama is degraded: RESTARTING OLLAMA NOW "
          "(stopping ollama.exe / 'ollama app.exe') !!!", flush=True)
    _notice("Restarting Ollama automatically", "ollama_auto_restart is enabled")
    try:
        _s.last_restart_result = await asyncio.to_thread(restart_ollama)
    except Exception as e:  # noqa: BLE001 - a failed restart must not take the hub down
        _s.last_restart_result = f"restart failed: {e}"
        log.warning("ollama restart failed: %s", e)
        return
    print(f"[ollama] restart: {_s.last_restart_result}", flush=True)
    from hub import models
    for _ in range(30):
        await asyncio.sleep(1.0)
        models._ps_cache = None
        try:
            async with models._client(2.0) as c:
                (await c.get("/api/version")).raise_for_status()
            break
        except (httpx.HTTPError, ValueError):
            continue
    else:
        mark_degraded("Ollama did not come back after the automatic restart")
        return
    _s.stalled.clear()
    mark_ok("restarted automatically")
    try:
        await models.warm()
    except Exception as e:  # noqa: BLE001
        log.warning("re-warm after restart failed: %s", e)
