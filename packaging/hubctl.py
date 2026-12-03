"""IRIS-Hub control: start / stop / restart / status / autostart for the installed hub.

This is the one process manager. The Electron tray menu and the ``iris-hub`` command
both call it, so behaviour is identical from either place.

    iris-hub start | stop | restart | status [--json]
    iris-hub backup | doctor | logs
    iris-hub watch                         (supervisor: restart with backoff; crash loop -> safe mode)
    iris-hub rollback [--list|--snapshot] [--yes]   (last-known-good config)
    iris-hub autostart install|remove|status [--yes] [--dry-run]
    iris-hub models | pull MODEL --yes     (Ollama models: sizes shown, never auto-downloaded)
    iris-hub firewall                      (prints netsh commands; never runs them)

Why a background process + Task Scheduler "at logon" and not a Windows service: the hub
needs the interactive user's desktop session (clipboard, window control, audio, the
user's GPU/Ollama and per-user Google/MCP credentials). A service runs in session 0
with no desktop and a different profile, so those features silently break.

Standard library, plus ``psutil`` from the hub runtime. Never touches anything but the pid it recorded itself, and
stops it only when that process is verifiably the hub (see ``verify_hub_pid``); without psutil nothing is stopped.
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request

from pathlib import Path

_log = logging.getLogger(__name__)
BUNDLE_ROOT = Path(__file__).resolve().parent.parent  # contains hub/ and packaging/
if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))  # sibling modules (lkg)
if str(BUNDLE_ROOT) not in sys.path:
    sys.path.insert(0, str(BUNDLE_ROOT))

from hub import paths  # noqa: E402

TASK_NAME = "IRIS Hub"
DEFAULT_PORT = 7865
START_TOLERANCE_S = 10.0  # the process was created within this of the recorded start


# ----------------------------------------------------------------------- locations

def home() -> Path:
    return paths.data_dir({**os.environ, "IRIS_ENV": os.environ.get("IRIS_ENV") or "production"})


def runtime_python(data: Path | None = None) -> Path:
    """Interpreter for the hub: managed venv, else embeddable runtime, else this one."""
    data = data or home()
    win = sys.platform == "win32"
    for cand in (
        data / "runtime" / "venv" / ("Scripts/python.exe" if win else "bin/python"),
        data / "runtime" / "python" / ("python.exe" if win else "bin/python"),
    ):
        if cand.is_file():
            return cand
    return Path(sys.executable)


def pid_file(data: Path | None = None) -> Path:
    return (data or home()) / "hub.pid"


def log_dir(data: Path | None = None) -> Path:
    return (data or home()) / "logs"


def _load_env(data: Path) -> dict[str, str]:
    env: dict[str, str] = {}
    f = data / ".env"
    if f.is_file():
        for line in f.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                env[k.strip()] = v.strip().strip("\"'")
    return env


def hub_endpoint(data: Path | None = None) -> tuple[str, int]:
    env = _load_env(data or home())
    return env.get("HUB_HOST", "127.0.0.1"), int(env.get("HUB_PORT", DEFAULT_PORT))


# ----------------------------------------------------------------------- process state

def _alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        import psutil  # present in the hub runtime; optional for the bare CLI

        try:
            return psutil.pid_exists(pid) and psutil.Process(pid).status() != psutil.STATUS_ZOMBIE
        except psutil.Error:  # exited between the two calls
            return False
    except ImportError:
        pass
    if sys.platform == "win32":
        out = subprocess.run(["tasklist", "/FI", f"PID eq {pid}", "/NH"], capture_output=True, text=True)
        return str(pid) in out.stdout
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def read_pid(data: Path | None = None) -> dict | None:
    try:
        return json.loads(pid_file(data).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def probe(host: str, port: int, timeout: float = 2.0) -> dict | None:
    """GET /status (public, unauthenticated). Returns the JSON or None."""
    h = "127.0.0.1" if host in ("0.0.0.0", "::", "") else host
    url = f"http://[{h}]:{port}/status" if ":" in h else f"http://{h}:{port}/status"
    try:
        with urllib.request.urlopen(url, timeout=timeout) as r:  # noqa: S310 - fixed http scheme
            return json.loads(r.read().decode("utf-8"))
    except (OSError, ValueError, urllib.error.URLError):
        return None


def _record_pid(rec) -> int:
    pid = str(rec.get("pid", "")) if isinstance(rec, dict) else ""
    return int(pid) if pid.isdigit() else 0


def _identify(rec) -> str:
    """What the process named by a pid record is: ``hub`` | ``gone`` (dead, or another program now has the pid) |
    ``unknown`` (alive, but it cannot be checked)."""
    pid = _record_pid(rec)
    if not pid:
        return "gone"
    try:
        import psutil
    except ImportError:
        return "unknown" if _alive(pid) else "gone"
    try:
        proc = psutil.Process(pid)
        if proc.status() == psutil.STATUS_ZOMBIE:
            return "gone"
        started = rec.get("started")
        if not isinstance(started, (int, float)):
            return "unknown"
        if not abs(proc.create_time() - started) <= START_TOLERANCE_S:  # "not <=" so that NaN is not a match
            return "gone"
        argv = proc.cmdline()
    except psutil.NoSuchProcess:
        return "gone"
    except (psutil.Error, OSError):
        return "unknown"
    return "hub" if ("-m", "hub") in zip(argv, argv[1:]) else "gone"


def verify_hub_pid(rec: dict | None, data: Path | None = None) -> bool:
    """True only when the recorded pid is alive, runs ``-m hub`` and was created when the record says. ``data`` is the
    folder the record came from."""
    return _identify(rec) == "hub"


def _is_hub_part(proc, roots: list[str]) -> bool:
    """One of the hub's own helpers: a Python running ``-m hub[.x]`` or code from the hub's folder. A program the hub
    opened for the owner is neither."""
    if "python" not in proc.name().lower():
        return False
    argv = proc.cmdline()
    if any(a == "-m" and (b == "hub" or b.startswith("hub.")) for a, b in zip(argv, argv[1:])):
        return True
    named = [os.path.normcase(os.path.normpath(a)) for a in argv[1:] if os.path.isabs(a)]
    return any(a == r or a.startswith(r + os.sep) for a in named for r in roots)


def _family(pid: int) -> list:
    """The hub process ``pid`` and its helpers (psutil processes, the hub first). With a Windows venv the recorded
    process is a launcher and the hub itself is its ``-m hub`` child."""
    import psutil

    root = psutil.Process(pid)
    folders = [BUNDLE_ROOT / "hub", BUNDLE_ROOT / "packaging", BUNDLE_ROOT]
    try:
        folders.append(Path(root.cwd()))  # the hub runs from its own folder, which may be an older bundle
    except (psutil.Error, OSError):
        pass
    roots = [os.path.normcase(os.path.normpath(str(f))) for f in folders]
    found, queue = [root], [root]
    while queue:
        try:
            children = queue.pop().children()
        except psutil.Error:
            continue
        for child in children:
            try:
                if _is_hub_part(child, roots):
                    found.append(child)
                    queue.append(child)
            except psutil.Error:
                continue
    return found


def _serves(rec, host: str, port: int) -> bool:
    """True when whatever listens where the hub is dialed belongs to the recorded hub, not to another program that
    merely answers like one."""
    try:
        import psutil

        family = _family(_record_pid(rec))
        pids = {p.pid for p in family}
        try:
            listening = [(c.laddr.ip, c.laddr.port, c.pid) for c in psutil.net_connections("tcp")
                         if c.status == psutil.CONN_LISTEN]
        except (psutil.AccessDenied, OSError):  # some systems only show a process its own sockets
            listening = [(c.laddr.ip, c.laddr.port, p.pid) for p in family for c in p.net_connections("tcp")
                         if c.status == psutil.CONN_LISTEN]
    except Exception:  # noqa: BLE001 - what cannot be checked is not believed
        return False
    if host in ("0.0.0.0", "::", ""):
        dialed = ["127.0.0.1"]
    else:  # a name (localhost, a tailnet name) is compared by the addresses it stands for
        try:
            dialed = list(dict.fromkeys(a[4][0] for a in socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)))
        except OSError:
            return False
    owners: list = []
    for ip in dialed:
        on_port = [(a, who) for a, n, who in listening if n == port]
        exact = [who for a, who in on_port if a == ip]
        wild = [who for a, who in on_port if a == ("::" if ":" in ip else "0.0.0.0")]
        dual = [who for a, who in on_port if a == "::"]
        owners += exact or wild or dual
    return bool(owners) and all(who in pids for who in owners)


def status(data: Path | None = None) -> dict:
    data = data or home()
    rec = read_pid(data)
    host, port = hub_endpoint(data)
    who = _identify(rec)
    running = who == "hub"
    body = probe(host, port) if running else None
    if body is not None and not _serves(rec, host, port):
        body = None  # another program answers on the port
    return {
        "running": running,
        "unverified": who == "unknown",
        "healthy": body is not None,
        "pid": _record_pid(rec) if running else None,
        "host": host,
        "port": port,
        "version": (body or {}).get("version"),
        "data_dir": str(data),
        "python": str(runtime_python(data)),
    }


# ----------------------------------------------------------------------- start / stop

def start(data: Path | None = None, wait: float = 45.0, popen=subprocess.Popen) -> dict:
    data = data or home()
    st = status(data)
    if st["running"]:
        return {**st, "message": "already running"}
    if st["unverified"]:
        raise RuntimeError(f"cannot check whether process {_record_pid(read_pid(data))} is the IRIS hub; "
                           "not starting a second hub")
    host, port = hub_endpoint(data)
    if probe(host, port, timeout=1.0) is not None:
        raise RuntimeError(f"something already answers on {host}:{port} (not started by IRIS); refusing to start a second hub")
    paths.ensure_env_file({**os.environ, "IRIS_HOME": str(data)})
    ldir = log_dir(data)
    ldir.mkdir(parents=True, exist_ok=True)
    env = {**os.environ, "IRIS_ENV": "production", "IRIS_HOME": str(data),
           "PYTHONUNBUFFERED": "1", "PYTHONUTF8": "1"}
    flags = 0
    if sys.platform == "win32":
        flags = (subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
                 | subprocess.CREATE_NO_WINDOW)
    out = open(ldir / "hub.out.log", "ab")  # noqa: SIM115 - handed to the child, closed below
    try:
        proc = popen([str(runtime_python(data)), "-m", "hub"], cwd=str(BUNDLE_ROOT), env=env,
                     stdout=out, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, creationflags=flags)
    finally:
        out.close()
    pid_file(data).write_text(json.dumps({"pid": proc.pid, "started": time.time()}), encoding="utf-8")
    deadline = time.time() + wait
    while time.time() < deadline:
        if proc.poll() is not None:
            raise RuntimeError(f"hub exited immediately (code {proc.returncode}); see {ldir / 'hub.out.log'}")
        if probe(host, port, timeout=1.0) is not None:
            st = status(data)
            if st["healthy"]:  # our hub answers, not some other listener
                return {**st, "message": "started"}
        time.sleep(0.5)
    return {**status(data), "message": f"started but not healthy after {wait:.0f}s; see {ldir / 'hub.out.log'}"}


def _kill(pid: int) -> list:
    """End the hub and its helpers only. Not the process tree: that holds whatever the hub opened for the owner.
    Returns the processes it went for, so the caller can see that they are gone."""
    import psutil

    try:
        members = _family(pid)  # collected before anything exits
    except psutil.Error as exc:
        _log.warning("could not list the hub's processes (%s)", type(exc).__name__)
        return []
    for proc in members:
        try:
            proc.kill() if sys.platform == "win32" else proc.terminate()  # psutil refuses a reused pid
        except psutil.NoSuchProcess:
            continue  # already gone
        except psutil.Error as exc:
            _log.warning("could not end hub process %s (%s)", proc.pid, type(exc).__name__)
    return members


def stop(data: Path | None = None, wait: float = 10.0) -> dict:
    data = data or home()
    rec = read_pid(data)
    pid = _record_pid(rec)
    who = _identify(rec)
    if who == "unknown":
        return {"running": True, "message": f"process {pid} could not be verified as the IRIS hub, so it was not stopped"}
    if isinstance(rec, dict) and rec.get("watched"):  # tell the supervisor this exit is intentional
        _write_json(runtime_dir(data) / "watch.stop", {"at": time.time()})
    if who == "gone":
        pid_file(data).unlink(missing_ok=True)
        return {"running": False, "message": "not running"}
    members = _kill(pid) or []

    def left() -> bool:  # the recorded process, or any part of the hub it started
        return _alive(pid) or any(m.is_running() and _alive(m.pid) for m in members)

    deadline = time.time() + wait
    while time.time() < deadline and left():
        time.sleep(0.2)
    if left():  # keep the record: a hub that is forgotten could never be stopped or replaced again
        return {"running": True, "message": f"the hub (process {pid}) did not stop"}
    pid_file(data).unlink(missing_ok=True)
    return {"running": False, "message": "stopped"}


def restart(data: Path | None = None) -> dict:
    stop(data)
    return start(data)


# ----------------------------------------------------------------------- watch (supervisor)

BACKOFF_BASE_S = 2.0
BACKOFF_MAX_S = 60.0
CRASH_LIMIT = 3
CRASH_WINDOW_S = 600.0


def runtime_dir(data: Path) -> Path:
    return data / "runtime"


def _last_error_line(data: Path) -> str:
    """Last non-empty line of the hub's output log (the exception line), for the banner."""
    try:
        lines = (log_dir(data) / "hub.out.log").read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return ""
    for line in reversed(lines[-200:]):
        if line.strip():
            return line.strip()[:300]
    return ""


def _write_json(path: Path, obj) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj), encoding="utf-8")


def _maybe_snapshot(data: Path) -> None:
    try:
        import lkg

        lkg.maybe_snapshot(data)
    except Exception as exc:  # noqa: BLE001 - a snapshot problem must never take the supervisor down
        print(f"lkg snapshot skipped: {exc}", file=sys.stderr)


def rollback(data: Path | None = None, yes: bool = False, ask=input) -> dict:
    """Restore the last-known-good config. The hub must be stopped first."""
    import lkg

    data = data or home()
    st = status(data)
    if st["running"] or st.get("unverified"):
        raise RuntimeError("the hub is running; run `iris-hub stop` first, then rollback")
    meta = lkg.info(data)
    if meta is None:
        raise RuntimeError("no last-known-good snapshot yet (one is taken after a day without a crash)")
    when = time.strftime("%Y-%m-%d %H:%M", time.localtime(float(meta.get("created", 0))))
    if not yes and ask(f"Restore config from the snapshot taken {when}? [y/N] ").strip().lower() not in ("y", "yes"):
        return {"changed": False, "message": "cancelled"}
    return {"changed": True, **lkg.restore(data)}


ROLLBACK_POLL_S = 5.0
SNAPSHOT_CHECK_S = 3600.0
ROLLBACK_REQUEST = "rollback.request.json"   # written by POST /api/version/rollback (hub/api_version.py)
ROLLBACK_RESULT = "rollback.result.json"
ROLLBACK_REQUEST_MAX_AGE_S = 600.0
RESTORE_REQUEST = "restore.request.json"     # written by POST /api/backups/restore (hub/api_backups.py)


def snapshot_before_update(data: Path | None = None) -> dict:
    """Always take a fresh last-known-good snapshot before an update is applied (not once-a-day)."""
    import lkg

    return lkg.snapshot(data or home())


def apply_verified_update(v, installer, data: Path | None = None) -> dict:
    """Supervisor apply step for an already verified update (``hub.update_verify.Verified``): stop the hub, run
    ``installer(v)`` (swap the files), start it again, and record the outcome via ``update_verify.apply_update``
    (``record_applied`` on success, ``record_failed`` otherwise). The hub is restarted even when the install fails."""
    from hub import update_verify

    def _do(verified) -> bool:
        install_err: Exception | None = None
        ok = False
        try:
            stop(data)
            ok = installer(verified) is not False
        except Exception as exc:  # noqa: BLE001 - kept; the hub is restarted below, then this is re-raised
            install_err = exc
        try:
            started = start(data)
        except Exception as start_err:  # noqa: BLE001
            if install_err is not None:
                _log.error("update install failed (%r) and the hub could not be restarted (%r)", install_err, start_err)
                raise RuntimeError(f"install failed ({type(install_err).__name__}: {install_err}) and the hub could "
                                   f"not be restarted ({start_err}); the hub is DOWN") from install_err
            _log.error("update installed but the hub failed to start: %r", start_err)
            raise RuntimeError(f"the update was installed but the hub failed to start ({start_err}); "
                               "the hub is DOWN") from start_err
        if install_err is not None:
            raise install_err
        if str((started or {}).get("message", "")).startswith("started but not healthy"):
            raise RuntimeError(f"hub restarted but is not healthy: {started['message']}")
        return ok

    return update_verify.apply_update(v, _do, data=data or home())


def _stop_child(proc, wait: float = 10.0) -> None:
    proc.terminate()
    try:
        proc.wait(timeout=wait)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=wait)


def _apply_rollback_request(data: Path, proc, restore=None) -> bool:
    """Act on ``runtime/rollback.request.json``: stop the hub, restore the snapshot, record the result.

    The request is consumed either way (never retried in a loop); the hub is restarted by the caller.
    """
    req = runtime_dir(data) / ROLLBACK_REQUEST
    if not req.is_file():
        return False
    try:
        asked = float(json.loads(req.read_text(encoding="utf-8")).get("requested", 0))
    except (OSError, ValueError, AttributeError):
        asked = 0.0
    req.unlink(missing_ok=True)
    if time.time() - asked > ROLLBACK_REQUEST_MAX_AGE_S:  # left over from a time nobody was watching: never act on it
        return False
    try:
        _stop_child(proc)
        if restore is None:
            import lkg

            restore = lkg.restore
        result = {"ok": True, **restore(data)}
    except Exception as exc:  # noqa: BLE001 - report to the owner, then bring the hub back up as it was
        result = {"ok": False, "error": str(exc)[:300]}
    result["at"] = time.time()
    _write_json(runtime_dir(data) / ROLLBACK_RESULT, result)
    return True


def _apply_restore_request(data: Path, proc, apply=None) -> bool:
    """Act on ``runtime/restore.request.json``: stop the hub, restore the backup through ``hub.restore`` (all-or-nothing;
    it records ``runtime/restore.result.json`` and never raises), and let the caller restart the hub."""
    req = runtime_dir(data) / RESTORE_REQUEST
    if not req.is_file():
        return False
    try:
        _stop_child(proc)
    except Exception:  # noqa: BLE001 - if the hub can not be stopped, hub.restore refuses (port still answering)
        pass
    if apply is None:
        from hub import restore as _restore

        apply = _restore.apply_request
    apply(data, paths.db_path({**os.environ, "IRIS_HOME": str(data), "IRIS_ENV": "production"}))
    return True


def watch(data: Path | None = None, popen=subprocess.Popen, sleep=time.sleep, now=time.time,
          max_spawns: int | None = None, restore=None, restore_apply=None) -> dict:
    """Run the hub and restart it when it exits, with backoff.

    3 exits inside 10 minutes = crash loop: restart with ``IRIS_SAFE_MODE=1`` and write
    ``runtime/safe_mode.json`` (reason + last log line). A safe-mode run that survives the
    window returns to normal mode. Exit code 0 or a ``runtime/watch.stop`` file ends the watch.
    """
    data = data or home()
    rt = runtime_dir(data)
    stop_file = rt / "watch.stop"
    loop_file, safe_file = rt / "crashloop.json", rt / "safe_mode.json"
    stop_file.unlink(missing_ok=True)
    try:
        exits = [float(x) for x in json.loads(loop_file.read_text(encoding="utf-8")).get("exits", [])]
    except (OSError, ValueError, AttributeError):
        exits = []
    ldir = log_dir(data)
    ldir.mkdir(parents=True, exist_ok=True)
    safe = safe_file.is_file()
    spawned = restarts = streak = 0
    while True:
        if max_spawns is not None and spawned >= max_spawns:
            return {"restarts": restarts, "spawned": spawned, "stopped": "max_spawns"}
        env = {**os.environ, "IRIS_ENV": "production", "IRIS_HOME": str(data),
               "PYTHONUNBUFFERED": "1", "PYTHONUTF8": "1"}
        env.pop("IRIS_SAFE_MODE", None)
        if safe:
            env["IRIS_SAFE_MODE"] = "1"
        out = open(ldir / "hub.out.log", "ab")  # noqa: SIM115 - handed to the child, closed below
        try:
            proc = popen([str(runtime_python(data)), "-m", "hub"], cwd=str(BUNDLE_ROOT), env=env,
                         stdout=out, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL)
        finally:
            out.close()
        spawned += 1
        pid_file(data).write_text(json.dumps({"pid": proc.pid, "started": now(), "watched": True}),
                                  encoding="utf-8")
        started = last_snap = now()
        rolled = False
        while True:
            try:
                code = proc.wait(timeout=ROLLBACK_POLL_S)
                break
            except subprocess.TimeoutExpired:  # still up
                if _apply_rollback_request(data, proc, restore) or _apply_restore_request(data, proc, restore_apply):
                    code, rolled = 0, True
                    break
                if now() - last_snap >= SNAPSHOT_CHECK_S:  # a quiet day earns a last-known-good snapshot
                    _maybe_snapshot(data)
                    last_snap = now()
        if rolled:  # an owner-requested rollback is not a crash: restart at once, no backoff, no crash count
            restarts += 1
            continue
        ended = now()
        if code == 0 or stop_file.exists():
            return {"restarts": restarts, "spawned": spawned, "stopped": "clean"}
        stable = ended - started >= CRASH_WINDOW_S
        if safe and stable:  # survived a full window in safe mode: back to normal
            safe, exits = False, []
            safe_file.unlink(missing_ok=True)
        exits = [t for t in exits if ended - t < CRASH_WINDOW_S] + [ended]
        _write_json(loop_file, {"exits": exits})
        streak = 0 if stable else streak + 1
        if not safe and len(exits) >= CRASH_LIMIT:
            safe = True
            _write_json(safe_file, {"reason": f"{len(exits)} crashes in {int(CRASH_WINDOW_S // 60)} minutes",
                                    "last_error": _last_error_line(data), "since": ended})
        restarts += 1
        sleep(min(BACKOFF_MAX_S, BACKOFF_BASE_S * (2 ** max(0, streak - 1))))
        if stop_file.exists():
            return {"restarts": restarts, "spawned": spawned, "stopped": "clean"}


# ----------------------------------------------------------------------- autostart

def autostart_command(data: Path | None = None) -> list[str]:
    """schtasks command that runs `iris-hub start` at the current user's logon (no admin)."""
    data = data or home()
    py = runtime_python(data)
    pyw = py.with_name("pythonw.exe") if py.with_name("pythonw.exe").is_file() else py
    tr = f'"{pyw}" "{Path(__file__).resolve()}" start'
    # No /RU: the task belongs to the current user and runs only in their interactive session.
    return ["schtasks", "/Create", "/TN", TASK_NAME, "/SC", "ONLOGON", "/TR", tr,
            "/RL", "LIMITED", "/DELAY", "0000:15", "/F"]


def autostart(action: str, yes: bool = False, dry_run: bool = False, run=subprocess.run,
              ask=input, data: Path | None = None) -> dict:
    """Register/remove the per-user logon task. REAL registration changes the user's
    account, so it prompts unless --yes, and --dry-run only prints the command."""
    if action == "status":
        r = run(["schtasks", "/Query", "/TN", TASK_NAME], capture_output=True, text=True)
        return {"registered": r.returncode == 0}
    cmd = autostart_command(data) if action == "install" else ["schtasks", "/Delete", "/TN", TASK_NAME, "/F"]
    if dry_run:
        return {"dry_run": True, "command": cmd}
    if not yes:
        answer = ask(f"This will run in your user account:\n  {' '.join(cmd)}\nProceed? [y/N] ")
        if answer.strip().lower() not in ("y", "yes"):
            return {"changed": False, "message": "cancelled"}
    r = run(cmd, capture_output=True, text=True)
    if r.returncode != 0:
        raise RuntimeError((r.stderr or r.stdout or "schtasks failed").strip())
    return {"changed": True, "message": f"autostart {action}ed"}


# ----------------------------------------------------------------------- firewall help

def firewall_guidance(tailscale: bool = True, data: Path | None = None) -> str:
    _host, port = hub_endpoint(data)
    lines = [
        "IRIS binds to 127.0.0.1 by default. To reach it from other devices, bind to your",
        "Tailscale IP only (never 0.0.0.0):",
        "  1. tailscale ip -4            -> e.g. 100.101.102.103",
        f"  2. set HUB_HOST=<that ip> in {home() / '.env'} and restart: iris-hub restart",
        "  3. (optional, admin PowerShell) allow only the Tailscale range:",
        f'     netsh advfirewall firewall add rule name="IRIS Hub (Tailscale)" dir=in action=allow '
        f"protocol=TCP localport={port} remoteip=100.64.0.0/10 profile=any",
        "  Do NOT add a rule for 'Any' remote address.",
    ]
    return "\n".join(lines)


# ----------------------------------------------------------------------- Ollama / models

OLLAMA_DOWNLOAD_URL = "https://ollama.com/download"


def _role_models(data: Path) -> list[str]:
    cfg = paths.models_json({**os.environ, "IRIS_HOME": str(data)})
    try:
        roles = json.loads(Path(cfg).read_text(encoding="utf-8")).get("roles") or {}
    except (OSError, ValueError):
        return []
    seen: list[str] = []
    for models in roles.values():
        for m in models if isinstance(models, list) else []:
            if isinstance(m, str) and m not in seen:
                seen.append(m)
    return seen


def models_report(data: Path | None = None, run=subprocess.run) -> dict:
    """Which configured models are missing from Ollama, with approximate download sizes.
    Nothing is downloaded here; the UI must show this and get a confirm first."""
    from hub.doctor import APPROX_GB

    data = data or home()
    installed: set[str] = set()
    have_ollama = True
    try:
        r = run(["ollama", "list"], capture_output=True, text=True, timeout=20)
        if r.returncode == 0:
            for line in r.stdout.splitlines()[1:]:
                if line.split():
                    installed.add(line.split()[0])
        else:
            have_ollama = False
    except (OSError, subprocess.SubprocessError):
        have_ollama = False
    items = []
    for m in _role_models(data):
        names = {m, m if ":" in m else m + ":latest"}
        items.append({"name": m, "installed": bool(names & installed), "approx_gb": APPROX_GB.get(m)})
    missing = [i for i in items if not i["installed"]]
    return {"ollama_installed": have_ollama, "download_url": OLLAMA_DOWNLOAD_URL, "models": items,
            "missing_gb": round(sum(i["approx_gb"] or 0 for i in missing), 1),
            "unknown_size": [i["name"] for i in missing if i["approx_gb"] is None]}


def pull_model(model: str, yes: bool = False, run=subprocess.call) -> int:
    """`ollama pull`, refusing without explicit confirmation (multi-GB download)."""
    if not yes:
        raise RuntimeError("refusing to download a model without --yes (it can be several GB)")
    if model not in _role_models(home()):
        raise RuntimeError(f"{model!r} is not one of the configured models")
    return run(["ollama", "pull", model])


# ----------------------------------------------------------------------- CLI

def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if argv and argv[0] in ("backup", "doctor"):  # pass options straight through to `python -m hub`
        env = {**os.environ, "IRIS_ENV": "production", "IRIS_HOME": str(home())}
        return subprocess.call([str(runtime_python()), "-m", "hub", *argv], cwd=str(BUNDLE_ROOT), env=env)
    ap = argparse.ArgumentParser(prog="iris-hub")
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("start", "stop", "restart", "status"):
        p = sub.add_parser(name)
        p.add_argument("--json", action="store_true")
    for name in ("backup", "doctor"):
        p = sub.add_parser(name)
        p.add_argument("rest", nargs=argparse.REMAINDER)
    sub.add_parser("logs")
    sub.add_parser("watch")
    sub.add_parser("prepare-update")
    rb = sub.add_parser("rollback")
    rb.add_argument("--yes", action="store_true")
    rb.add_argument("--list", action="store_true")
    rb.add_argument("--snapshot", action="store_true", help="take a snapshot now")
    a =sub.add_parser("autostart")
    a.add_argument("action", choices=("install", "remove", "status"))
    a.add_argument("--yes", action="store_true")
    a.add_argument("--dry-run", action="store_true")
    sub.add_parser("firewall")
    sub.add_parser("models")
    pm = sub.add_parser("pull")
    pm.add_argument("model")
    pm.add_argument("--yes", action="store_true")
    args = ap.parse_args(argv)
    try:
        if args.cmd in ("backup", "doctor"):
            env = {**os.environ, "IRIS_ENV": "production", "IRIS_HOME": str(home())}
            return subprocess.call([str(runtime_python()), "-m", "hub", args.cmd, *args.rest],
                                   cwd=str(BUNDLE_ROOT), env=env)
        if args.cmd == "rollback":
            import lkg

            if args.snapshot:
                result = lkg.snapshot(home())
            elif args.list:
                result = lkg.info(home()) or {"message": "no snapshot yet"}
            else:
                result = rollback(yes=args.yes)
            print(json.dumps(result, indent=2))
            return 0
        if args.cmd == "prepare-update":
            print(json.dumps(snapshot_before_update(), indent=2))
            return 0
        if args.cmd == "watch":
            print(json.dumps(watch()))
            return 0
        if args.cmd == "logs":
            print(log_dir())
            return 0
        if args.cmd == "firewall":
            print(firewall_guidance())
            return 0
        if args.cmd == "models":
            result = models_report()
        elif args.cmd == "pull":
            return pull_model(args.model, yes=args.yes)
        elif args.cmd == "autostart":
            result = autostart(args.action, yes=args.yes, dry_run=args.dry_run)
        else:
            result = {"start": start, "stop": stop, "restart": restart, "status": status}[args.cmd]()
    except (OSError, RuntimeError, ValueError) as exc:
        print(json.dumps({"error": str(exc)}) if getattr(args, "json", False) else f"error: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(result, indent=None if getattr(args, "json", False) else 2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
