"""R4-01a: which addresses the hub listens on, and the owner-facing "let my other devices reach IRIS" switch.

The bind set is ALWAYS loopback (127.0.0.1, plus ::1 when the OS has it). When ``remote_access`` is ``tailscale``
the Tailscale address of THIS machine is added, and only when it is a real Tailscale address: IPv4 inside
100.64.0.0/10 or IPv6 inside fd7a:115c:a1e0::/48, taken from the ``tailscale`` CLI. Never ``0.0.0.0``, never ``::``,
never a LAN address. ``HUB_HOST`` set in the environment still wins and disables the switch (experts, staging, tests):
that is the pre-existing behaviour and stays exactly as it was.

The setting lives in ``<data dir>/network.json`` (read before the database opens, written atomically). Everything that
touches the machine (the CLI, IPv6 probing) is injectable so tests use the fake CLI in ``tests/fakes/tailscale_cli.py``.
"""
from __future__ import annotations

import ipaddress
import json
import os
import shutil
import socket
import subprocess
import tempfile
from pathlib import Path
from typing import Any, Callable

from hub import paths

MODES = ("off", "tailscale")
_TS4 = ipaddress.ip_network("100.64.0.0/10")
_TS6 = ipaddress.ip_network("fd7a:115c:a1e0::/48")
LOOPBACK4, LOOPBACK6 = "127.0.0.1", "::1"
FORBIDDEN = {"0.0.0.0", "::", ""}
BOUND_ENV = "IRIS_BOUND_HOSTS"  # comma list set by __main__ for the request handlers (loopback check, Host header)

# argv after the executable -> stdout; None = the call failed; FileNotFoundError = the CLI is not installed
Runner = Callable[[list[str]], "str | None"]


# ------------------------------------------------------------------ setting
def network_file(env: dict[str, str] | None = None) -> Path:
    return paths.data_dir(env) / "network.json"


def read_mode(env: dict[str, str] | None = None) -> str:
    """The stored mode, defaulting to ``off`` for a missing, unreadable or unknown file (fail closed)."""
    try:
        data = json.loads(network_file(env).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return "off"
    mode = data.get("remote_access") if isinstance(data, dict) else None
    return mode if mode in MODES else "off"


def write_mode(mode: str, env: dict[str, str] | None = None) -> Path:
    if mode not in MODES:
        raise ValueError("mode must be 'off' or 'tailscale'")
    target = network_file(env)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(target.parent), prefix=".network-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump({"remote_access": mode}, f)
        os.replace(tmp, target)
    except OSError:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return target


# ---------------------------------------------------------------- tailscale
def is_tailscale_ip(text: str) -> bool:
    try:
        ip = ipaddress.ip_address(text.strip().split("%")[0])
    except ValueError:
        return False
    return ip in (_TS4 if ip.version == 4 else _TS6)


def tailscale_exe() -> str | None:
    if os.name == "nt":
        # the fixed install path first: on Windows shutil.which also searches the current directory, so a planted
        # tailscale.exe next to wherever the hub was started could otherwise choose the address the hub binds
        cand = Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Tailscale" / "tailscale.exe"
        if cand.is_file():
            return str(cand)
    return shutil.which("tailscale")


def default_runner(argv: list[str], timeout: float = 4.0) -> str | None:
    """Run the real CLI with a fixed argv and the minimal environment.

    Raises FileNotFoundError when the CLI is not installed; returns None when it fails or is too slow."""
    exe = tailscale_exe()
    if not exe:
        raise FileNotFoundError("tailscale")
    from hub.tools.safe_env import build_minimal_env
    try:
        p = subprocess.run([exe, *argv], capture_output=True, text=True, timeout=timeout, check=False,
                           env=build_minimal_env())
    except (OSError, subprocess.SubprocessError):
        return None
    return p.stdout if p.returncode == 0 else None


def tailscale_state(runner: Runner | None = None) -> dict[str, Any]:
    """``{state: missing|signed_out|connected, ip4, display_name, backend}``. Never raises.

    ``missing``: no CLI. ``signed_out``: CLI there but not Running (NeedsLogin/Stopped/starting) or no valid address.
    ``connected``: Running with a Tailscale IPv4 from ``tailscale ip -4`` that is inside 100.64.0.0/10.
    """
    run = runner or default_runner
    out: dict[str, Any] = {"state": "missing", "ip4": None, "display_name": None, "backend": None}
    try:
        raw = run(["status", "--json"])
    except FileNotFoundError:
        return out
    if raw is None:
        # the CLI exists but could not report: signed out for the owner's purposes, never "installed and fine"
        out["state"] = "signed_out"
        return out
    try:
        data = json.loads(raw)
    except ValueError:
        out["state"] = "signed_out"
        return out
    backend = data.get("BackendState") if isinstance(data, dict) else None
    out["backend"] = backend
    me = data.get("Self") if isinstance(data, dict) and isinstance(data.get("Self"), dict) else {}
    host = str(me.get("HostName") or "").strip()
    out["display_name"] = host[:63] or None
    if backend != "Running":
        out["state"] = "signed_out"
        return out
    try:
        ip_text = run(["ip", "-4"])
    except FileNotFoundError:
        ip_text = None
    ips = [i for i in (ip_text or "").split() if is_tailscale_ip(i)]
    if not ips:
        out["state"] = "signed_out"
        return out
    out["ip4"] = ips[0]
    out["state"] = "connected"
    return out


# ------------------------------------------------------------------ bind set
def _ipv6_loopback_ok() -> bool:
    if not socket.has_ipv6:
        return False
    try:
        with socket.socket(socket.AF_INET6, socket.SOCK_STREAM) as s:
            s.bind((LOOPBACK6, 0))
        return True
    except OSError:
        return False


def assert_safe(addr: str) -> str:
    """Every address the switch may bind: loopback or a Tailscale address. Anything else raises."""
    a = addr.strip()
    if a in FORBIDDEN:
        raise ValueError(f"refusing to bind {a or '(empty)'}")
    try:
        ip = ipaddress.ip_address(a)
    except ValueError as e:
        raise ValueError(f"not an IP address: {a!r}") from e
    if ip.is_unspecified:
        raise ValueError("refusing to bind an unspecified address")
    if ip.is_loopback or is_tailscale_ip(a):
        return a
    raise ValueError(f"{a} is neither loopback nor a Tailscale address")


def compute_bind_set(env: dict[str, str] | None = None, runner: Runner | None = None,
                     ipv6_ok: Callable[[], bool] | None = None) -> dict[str, Any]:
    """``{mode, addrs, host_override, tailscale, reason}``. ``addrs`` is what the hub must listen on, in order."""
    e = os.environ if env is None else env
    override = (e.get("HUB_HOST") or "").strip()
    if override:
        return {"mode": "off", "addrs": [override], "host_override": True, "tailscale": None,
                "reason": "HUB_HOST is set, so the switch is disabled"}
    mode = read_mode(env)
    addrs = [LOOPBACK4] + ([LOOPBACK6] if (ipv6_ok or _ipv6_loopback_ok)() else [])
    ts = tailscale_state(runner) if mode == "tailscale" else None
    reason = "this PC only"
    if mode == "tailscale":
        if ts and ts["state"] == "connected":
            try:
                addrs.append(assert_safe(ts["ip4"]))
                reason = "this PC and your Tailscale network"
            except ValueError as err:
                reason = f"Tailscale address refused: {err}"
        else:
            reason = "waiting for Tailscale; this PC only for now"
    return {"mode": mode, "addrs": addrs, "host_override": False, "tailscale": ts, "reason": reason}


def needs_rebind(current: list[str], wanted: list[str]) -> bool:
    return sorted(current) != sorted(wanted)


# -------------------------------------------------------- request-time helpers
def set_bound_hosts(addrs: list[str]) -> None:
    os.environ[BOUND_ENV] = ",".join(addrs)


def bound_hosts() -> set[str]:
    return {h.strip().lower() for h in os.environ.get(BOUND_ENV, "").split(",") if h.strip()}


# ----------------------------------------------------------------- serving
RESTART_EXIT = 75          # EX_TEMPFAIL: "restart me, my bind set changed" (a deliberate exit, not a crash)
REBIND_MIN_GAP_S = 600     # never ask for more than one rebind per 10 minutes, so it cannot trip the crash-loop guard
POLL_S = 10.0


def bind_sockets(addrs: list[str], port: int, backlog: int = 2048) -> list[socket.socket]:
    """One listening socket per address. Every address is re-checked: only loopback or a Tailscale address. (The
    expert HUB_HOST override never comes through here: it keeps the plain single-host uvicorn path.)"""
    socks: list[socket.socket] = []
    try:
        for a in addrs:
            assert_safe(a)
            try:
                socks.append(_listen(a, port, backlog))
            except OSError:
                # The Tailscale address is "Running" per the CLI but not assigned to the adapter yet (a Tailscale
                # down/up race), or the port is taken on it: stay reachable on loopback instead of not starting.
                # A loopback failure is still fatal, exactly as before.
                if ipaddress.ip_address(a).is_loopback:
                    raise
    except Exception:
        for s in socks:
            s.close()
        raise
    return socks


def _listen(addr: str, port: int, backlog: int) -> socket.socket:
    v6 = ":" in addr
    s = socket.socket(socket.AF_INET6 if v6 else socket.AF_INET, socket.SOCK_STREAM)
    try:
        if os.name != "nt":  # on Windows SO_REUSEADDR would let another process share the port
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        if v6:
            s.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
        s.bind((addr, port))
        s.listen(backlog)
        s.set_inheritable(True)
        s.setblocking(False)
    except OSError:
        s.close()
        raise
    return s


def rebind_stamp(env: dict[str, str] | None = None) -> Path:
    return paths.data_dir(env) / "runtime" / "net_rebind.json"


def rebind_allowed(env: dict[str, str] | None = None, now: float | None = None) -> bool:
    import time
    try:
        last = float(json.loads(rebind_stamp(env).read_text(encoding="utf-8")).get("at", 0))
    except (OSError, ValueError, AttributeError):
        last = 0.0
    return (time.time() if now is None else now) - last >= REBIND_MIN_GAP_S


def note_rebind(env: dict[str, str] | None = None, now: float | None = None) -> None:
    import time
    p = rebind_stamp(env)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps({"at": time.time() if now is None else now}), encoding="utf-8")


def supervised(env: dict[str, str] | None = None) -> bool:
    """True when this process was started by ``iris-hub watch`` (hub.pid names us and says ``watched``): only then is
    exiting to rebind safe, because someone will start us again."""
    try:
        rec = json.loads((paths.data_dir(env) / "hub.pid").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return bool(isinstance(rec, dict) and rec.get("watched") and rec.get("pid") == os.getpid())


class RebindWatcher:
    """Polls the wanted bind set (every 10 s) and asks the server to stop when it differs from what is bound, so the
    supervisor restarts it with the new address. Rate limited by ``rebind_allowed``. Started only in production."""

    def __init__(self, current: list[str], on_change: Callable[[list[str]], None], env: dict[str, str] | None = None,
                 runner: Runner | None = None, poll_s: float = POLL_S):
        import threading
        self.current, self.on_change, self.env, self.runner, self.poll_s = list(current), on_change, env, runner, poll_s
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="net-rebind", daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def check_once(self) -> bool:
        """One poll. True when a rebind was requested."""
        if not supervised(self.env):
            return False
        wanted = compute_bind_set(self.env, self.runner)
        if wanted["host_override"] or not needs_rebind(self.current, wanted["addrs"]):
            return False
        if not rebind_allowed(self.env):
            return False
        note_rebind(self.env)
        self.on_change(wanted["addrs"])
        return True

    def _run(self) -> None:
        while not self._stop.wait(self.poll_s):
            try:
                if self.check_once():
                    return
            except Exception:  # noqa: BLE001 - a probe failure must never take the hub down; try again next tick
                continue
