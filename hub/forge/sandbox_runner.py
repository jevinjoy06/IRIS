"""Tool Forge sandbox runner (chunk F2-a): runs forged tool code in a separate, locked-down child interpreter.

Design: docs/plans/2026-11-21-tool-catalog-and-forge.md sections 6.5, 6.6, 6.13 (FG-I9, FG-I11). Findings, platform
differences and known gaps for the SA-F2 reviewer: docs/plans/2026-11-21-forge-sandbox-notes.md.

Public API (what F2-b ``testing.py`` and F3-a ``broker.py`` / ``bridge.py`` call)::

    run_forged(code, entry_args, *, limits=None, bridge=None) -> SandboxResult      # blocking
    await arun_forged(code, entry_args, *, limits=None, bridge=None) -> SandboxResult  # off the event loop
    SandboxRequest / SandboxLimits / SandboxResult                                   # dataclasses
    Bridge (Protocol): ``call(tool, args) -> Mapping`` the broker implements; ``BridgeViolation`` aborts the run.

``run_forged`` NEVER raises into the hub: every failure is a structured ``SandboxResult`` (``ok=False`` plus a
``status``). It never executes forged code in the hub process.

What the boundary is
--------------------
A child ``python -I -S -B`` started with a minimal environment (see ``FORGE_ENV_ALLOW``), cwd = a fresh private temp
directory (deleted afterwards), stdin/stdout reserved for the framed JSON bridge (length prefix, nonce, size caps).
Before the forged code is read the child applies hard OS limits (Windows: Job Object with memory cap, ONE active
process, CPU time, UI restrictions incl. USER handles, kill-on-close; POSIX: RLIMIT_AS/CPU/NPROC/FSIZE/NOFILE/CORE and
a new session) and exits with code 97 if they cannot be applied (the code is then never read). It then arms a strict
PEP 578 audit hook (see ``hub/sandbox/audit.py``: ``make_forge_hook``), an import allowlist (the SAME
``staticcheck.ALLOWED_IMPORTS``), a ``sys.meta_path`` finder, a private ``__builtins__`` without the names the static
checker forbids, and capped in-memory stdout/stderr. Any audit violation kills the child at once (exit code 98).
The parent enforces a wall clock (excluding time spent inside ``bridge.call``), a bridge call budget, frame and
result size caps, a scratch-directory quota, and kills the child by its exact PID.

What it does NOT protect against (say it plainly)
-------------------------------------------------
* It is NOT a hard security boundary. The audit hook lives in the same interpreter as the forged code. Native code
  that fires no audit event, a CPython/kernel exploit, or a bug in the interpreter defeats it. ``ctypes`` and every
  other native-loading module are blocked by the import allowlist and ``ctypes.*`` events, but an escape that
  reaches native memory by another route is not covered. Only an OS boundary (AppContainer / low-integrity token /
  seccomp+namespaces) closes that; that is UD-F2 / followup-sandbox-process-isolation.md and it stays open.
* No OS-level network block: network is denied by the audit hook (``socket.*`` events) only. A hook bypass would
  have the hub user's network rights. Same for files: the hook, not an OS ACL, confines opens to the scratch dir.
* CPU side channels, timing and cache attacks, resource exhaustion of the machine below the configured limits,
  and anything the broker (F3-a) lets through are out of scope here.
* ``__globals__`` / ``__closure__`` / ``cell_contents`` / ``__self__`` reads fire no audit event; module attribute
  assignment fires none either, and ``os.read/write/dup/close`` fire none. The harness channel is NOT reachable from
  ``iris.*`` (generator-held, frames HMAC-authenticated with a key sent over stdin), but a determined escape from the
  static checker can reach the real ``os``/``nt`` through the object graph and read or write the two pipe
  descriptors: that can only kill or desynchronise its own run (``protocol``). See the child harness docstring and
  the notes ("SA-F2 fix pass", residual gaps) for the exact list.
* ``@dataclass`` and ``collections.namedtuple`` generate code with ``exec``/``eval``; the strict
  "no new code objects" rule refuses that at run time (a documented functional gap, the static checker allows them).

The forge stays OFF: nothing in the product calls this module yet (UD-F2).
"""
from __future__ import annotations

import asyncio
import hmac
import json
import os
import queue
import secrets
import shutil
import signal
import struct
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Mapping, Optional, Protocol, runtime_checkable

from hub.forge import staticcheck
from hub.sandbox import audit as _audit
from hub.sandbox import boot as _boot
from hub.tools.safe_env import build_minimal_env

EXIT_LIMITS_FAILED = _boot.EXIT_SANDBOX_FAILED   # 97
EXIT_VIOLATION = 98                              # audit hook / import guard / scratch quota
EXIT_PROTOCOL = 99                               # malformed or unexpected frame
MAX_FRAME_BYTES = 512 * 1024
KEY_BYTES = 32                                   # per-run frame secret (first bytes of the child's stdin)
MAC_CHARS = 64                                   # hex HMAC-SHA256 tag = first 64 bytes of every frame body
MAX_CODE_BYTES = 64 * 1024
MAX_ARGS_BYTES = 128 * 1024
BRIDGE_RESULT_MAX = 16 * 1024
MAX_LOG_LINES = 200
STDERR_CAP = 8 * 1024
BUDGET_GRACE = 3          # calls over the budget answered with a budget error before the child is killed
SCRATCH_MAX_ENTRIES = 256

_ROOT = Path(__file__).resolve().parents[2]
_HARNESS_PATH = Path(__file__).resolve().parent / "child" / "harness.py"

# Exact names the child environment may contain (everything is copied BY NAME from the minimal env, never wholesale).
FORGE_ENV_ALLOW_WIN = frozenset({"SYSTEMROOT", "TEMP", "TMP"})
FORGE_ENV_ALLOW_POSIX = frozenset({"TMPDIR", "LANG"})
FORGE_ENV_ALLOW = FORGE_ENV_ALLOW_WIN if sys.platform == "win32" else FORGE_ENV_ALLOW_POSIX

# Status values of SandboxResult
OK, ERROR, TIMEOUT, VIOLATION, LIMIT, OVERSIZE, BUDGET = "ok", "error", "timeout", "violation", "limit", "oversize", "budget"
SANDBOX_FAILED, PROTOCOL, BAD_REQUEST, SPAWN_FAILED = "sandbox_failed", "protocol", "bad_request", "spawn_failed"


# ------------------------------------------------------------------------------------------------ public datatypes
class BridgeViolation(Exception):
    """Raised by a Bridge to say the child asked for something that is a guard violation (broker deny list, FG-I5):
    the run is aborted, the child killed and the result is ``status='violation'``."""


@runtime_checkable
class Bridge(Protocol):
    """What the parent-side broker implements. ``call`` receives the tool name and a JSON-able args dict and returns a
    JSON-able mapping (the broker truncates to 16 KB; the runner enforces ``BRIDGE_RESULT_MAX``). Raise
    ``BridgeViolation`` for a guard violation; any other exception becomes an error reply to the child. Time spent in
    ``call`` (a human approval card) is NOT counted against the wall clock."""

    def call(self, tool: str, args: dict[str, Any]) -> Mapping[str, Any]: ...


class NullBridge:
    """Default bridge: every call is answered with an error (no broker attached)."""

    def call(self, tool: str, args: dict[str, Any]) -> Mapping[str, Any]:
        return {"ok": False, "error": "no_bridge: this run has no broker attached"}


@dataclass(frozen=True)
class SandboxLimits:
    """Mirrors manifest ``limits`` (cpu_s, wall_s, memory_mb, broker_calls, output_kb) plus sandbox-only caps."""
    cpu_s: int = 5
    wall_s: float = 20.0
    memory_mb: int = 256
    broker_calls: int = 10
    output_kb: int = 32
    scratch_kb: int = 256
    stdio_kb: int = 8
    log_kb: int = 8
    max_opens: int = 16
    total_cap_s: float = 900.0     # absolute cap including bridge time

    MAXIMA = {"cpu_s": 10, "wall_s": 60, "memory_mb": 512, "broker_calls": 25, "output_kb": 64, "scratch_kb": 4096,
              "stdio_kb": 32, "log_kb": 32, "max_opens": 64}

    def __post_init__(self) -> None:
        for k, hi in self.MAXIMA.items():
            v = getattr(self, k)
            if isinstance(v, bool) or not isinstance(v, (int, float)) or v < 1 or v > hi:
                raise ValueError(f"limits.{k} must be between 1 and {hi}")
        if self.memory_mb < 64:
            raise ValueError("limits.memory_mb must be at least 64 (the interpreter needs it)")
        if not (0 < self.total_cap_s <= 3600):
            raise ValueError("limits.total_cap_s out of range")

    @classmethod
    def from_manifest(cls, limits: Any) -> "SandboxLimits":
        """Build from a manifest ``Limits`` object (or a dict) without importing the manifest module."""
        def g(k: str, default: Any) -> Any:
            return limits.get(k, default) if isinstance(limits, Mapping) else getattr(limits, k, default)
        return cls(cpu_s=g("cpu_s", 5), wall_s=g("wall_s", 20), memory_mb=g("memory_mb", 256),
                   broker_calls=g("broker_calls", 10), output_kb=g("output_kb", 32))


@dataclass(frozen=True)
class SandboxRequest:
    code: str
    entry_args: Mapping[str, Any]
    limits: SandboxLimits = field(default_factory=SandboxLimits)
    bridge: Optional[Bridge] = None
    seed: int = 0               # seeds iris.random()
    now: str = ""               # what iris.now() returns (fixed per run; the caller decides)


@dataclass
class SandboxResult:
    ok: bool
    status: str                  # ok|error|timeout|violation|limit|oversize|budget|sandbox_failed|protocol|bad_request|spawn_failed
    value: Any = None            # the tool's JSON result (only when ok)
    error: str = ""              # short, safe, human-readable reason
    error_type: str = ""         # exception class name raised by the tool (status error)
    violation: Optional[str] = None
    output: str = ""             # what the forged code printed (capped, untrusted data)
    forged_stderr: str = ""      # what the forged code wrote to stderr (capped, untrusted data)
    stderr: str = ""             # interpreter stderr ("technical details", capped)
    logs: list[str] = field(default_factory=list)   # iris.log lines (capped)
    calls: int = 0               # bridge calls made
    exit_code: Optional[int] = None
    wall_s: float = 0.0
    truncated: bool = False
    killed: bool = False         # the parent killed the child (timeout / violation / budget / protocol)
    pid: Optional[int] = None
    scratch_cleaned: bool = True


# ------------------------------------------------------------------------------------------------ helpers
def forge_env(scratch: str) -> dict[str, str]:
    """The child's complete environment: names from ``FORGE_ENV_ALLOW`` only, values from the minimal env."""
    env = build_minimal_env({"TEMP": scratch, "TMP": scratch, "TMPDIR": scratch})
    return {k: v for k, v in env.items() if k in FORGE_ENV_ALLOW}


def child_argv(scratch: str, nonce: str, limits: SandboxLimits, *, debug: Optional["_Debug"] = None) -> list[str]:
    argv = [sys.executable, "-I", "-S", "-B", "-X", "frozen_modules=on", "-X", "utf8", "-c", _boot.BOOTSTRAP,
            str(_ROOT), str(_HARNESS_PATH), scratch, "--forge", "--nonce", nonce,
            "--cpu-seconds", str(limits.cpu_s), "--memory-mb", str(limits.memory_mb),
            "--fsize-kb", str(limits.scratch_kb), "--max-opens", str(limits.max_opens),
            "--out-bytes", str(limits.output_kb * 1024), "--stdio-bytes", str(limits.stdio_kb * 1024),
            "--log-bytes", str(limits.log_kb * 1024)]
    if debug is not None:
        if debug.unblock:
            argv += ["--debug-unblock", ",".join(debug.unblock)]
        if debug.off:
            argv += ["--debug-off", ",".join(debug.off)]
        if debug.imports:
            argv += ["--debug-imports", ",".join(debug.imports)]
        if debug.no_audit:
            argv.append("--debug-no-audit")
        if debug.fail_limits:
            argv.append("--debug-fail-limits")
    return argv


@dataclass(frozen=True)
class _Debug:
    """Test seams. Reachable only through ``_run_forged_debug`` (never from ``run_forged`` / ``SandboxRequest``)."""
    imports: tuple[str, ...] = ()
    unblock: tuple[str, ...] = ()
    off: tuple[str, ...] = ()
    no_audit: bool = False
    fail_limits: bool = False
    on_spawn: Optional[Callable[[subprocess.Popen, str], None]] = None


def _read_exact(stream, n: int) -> Optional[bytes]:
    data = stream.read(n)
    return data if data is not None and len(data) == n else None


def _mac(key: bytes, direction: bytes, seq: int, body: bytes) -> bytes:
    return hmac.new(key, direction + seq.to_bytes(8, "big") + body, "sha256").hexdigest().encode("ascii")


_ZERO_TAG = b"0" * MAC_CHARS


def _reader(stream, q: "queue.Queue", key: bytes) -> None:
    """Parse authenticated frames (4-byte length, 64 hex chars of HMAC tag, JSON body) from the child's stdout into the queue.
    Never trusts a length or a body. A frame with a wrong tag, a replayed/skipped sequence number is ``bad``; the only
    unauthenticated frame accepted is a ``violation``/``fatal`` one with an all-zero tag (the dying child has no need
    of the key and such a frame can only make the run fail)."""
    seq = 0
    try:
        while True:
            hdr = _read_exact(stream, 4)
            if hdr is None:
                q.put(("eof", None))
                return
            (n,) = struct.unpack(">I", hdr)
            if n > MAX_FRAME_BYTES + MAC_CHARS:
                q.put(("bad", "oversize frame from the child"))
                return
            if n < MAC_CHARS:
                q.put(("bad", "short frame from the child"))
                return
            raw = _read_exact(stream, n)
            if raw is None:
                q.put(("eof", None))
                return
            tag, body = raw[:MAC_CHARS], raw[MAC_CHARS:]
            authentic = hmac.compare_digest(tag, _mac(key, b"C", seq, body))
            if authentic:
                seq += 1
            try:
                msg = json.loads(body)
            except (ValueError, RecursionError, UnicodeDecodeError):
                q.put(("bad", "malformed frame from the child"))
                return
            if not isinstance(msg, dict):
                q.put(("bad", "frame is not an object"))
                return
            if not authentic:
                if tag == _ZERO_TAG and msg.get("k") in ("violation", "fatal"):
                    q.put(("frame", msg))
                    return
                q.put(("bad", "frame failed authentication (bad tag, replay or injected bytes)"))
                return
            q.put(("frame", msg))
    except (OSError, ValueError):
        q.put(("eof", None))


def _drain_stderr(stream, sink: list) -> None:
    kept = 0
    try:
        while True:
            chunk = stream.read(4096)
            if not chunk:
                return
            if kept < STDERR_CAP:
                sink.append(chunk[:STDERR_CAP - kept])
                kept += len(chunk)
    except (OSError, ValueError):
        return


class _Wire:
    """Per-run secret and parent-to-child sequence counter. The key goes to the child as the first 32 bytes of its stdin."""

    def __init__(self) -> None:
        self.key = secrets.token_bytes(KEY_BYTES)
        self.wseq = 0
        self.sent_key = False


def _write_frame(proc: subprocess.Popen, obj: dict, wire: "_Wire", timeout: float = 5.0) -> bool:
    """Write one authenticated frame to the child's stdin from a helper thread so a child that stops reading cannot
    hang the hub."""
    data = json.dumps(obj, ensure_ascii=True, separators=(",", ":"), allow_nan=False).encode("ascii")
    if len(data) > MAX_FRAME_BYTES:
        return False
    data = _mac(wire.key, b"P", wire.wseq, data) + data
    buf = struct.pack(">I", len(data)) + data
    wire.wseq += 1
    if not wire.sent_key:
        buf, wire.sent_key = wire.key + buf, True
    ok = [False]

    def work() -> None:
        try:
            proc.stdin.write(buf)
            proc.stdin.flush()
            ok[0] = True
        except (OSError, ValueError):
            ok[0] = False

    t = threading.Thread(target=work, daemon=True)
    t.start()
    t.join(timeout)
    return ok[0] and not t.is_alive()


def _kill_exact(proc: subprocess.Popen) -> None:
    """Kill the child we started, by its exact PID (POSIX: its own process group == its PID; Windows: the Job Object
    allows one process, so there is no tree)."""
    try:
        if sys.platform != "win32":
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                proc.kill()
        else:
            proc.kill()
    except (ProcessLookupError, PermissionError, OSError):
        pass
    try:
        proc.wait(timeout=10)
    except (subprocess.TimeoutExpired, OSError):
        pass


def _scratch_usage(path: str) -> tuple[int, int]:
    """(bytes, entries) under ``path``; entries are capped so a file-creation flood stays cheap to measure."""
    total = entries = 0
    stack = [path]
    while stack:
        d = stack.pop()
        try:
            with os.scandir(d) as it:
                for e in it:
                    entries += 1
                    if entries > SCRATCH_MAX_ENTRIES:
                        return total, entries
                    try:
                        if e.is_dir(follow_symlinks=False):
                            stack.append(e.path)
                        else:
                            total += e.stat(follow_symlinks=False).st_size
                    except OSError:
                        continue
        except OSError:
            continue
    return total, entries


def _remove_scratch(path: str) -> bool:
    for i in range(20):
        shutil.rmtree(path, ignore_errors=True)
        if not os.path.exists(path):
            return True
        time.sleep(0.05 * (i + 1))
    return False


SCRATCH_ORPHAN_AGE_S = 180.0      # F6-7: > the longest run a manifest may ask for (Limits.MAXIMA["wall_s"] = 60) plus slack


def sweep_scratch(root: Optional[str] = None, *, min_age_s: float = SCRATCH_ORPHAN_AGE_S, now: Optional[float] = None) -> int:
    """Remove ``iris_forge_*`` scratch directories (left by a hard-killed hub) older than ``min_age_s``. Only real
    directories directly under the temp dir; never follows links. Never raises. Returns how many were removed."""
    base = root or tempfile.gettempdir()
    t = time.time() if now is None else now
    n = 0
    try:
        with os.scandir(base) as it:
            entries = list(it)
    except OSError:
        return 0
    for e in entries:
        try:
            if not e.name.startswith("iris_forge_") or e.is_symlink() or not e.is_dir(follow_symlinks=False):
                continue
            st = e.stat(follow_symlinks=False)
            if t - max(st.st_mtime, st.st_ctime) < min_age_s:
                continue
            if _remove_scratch(e.path):
                n += 1
        except OSError:
            continue
    return n


def _json_size_ok(obj: Any, cap: int) -> Optional[str]:
    try:
        text = json.dumps(obj, ensure_ascii=True, separators=(",", ":"), allow_nan=False)
    except (TypeError, ValueError, RecursionError):
        return None
    return text if len(text) <= cap else None


# ------------------------------------------------------------------------------------------------ the run
def _fail(status: str, error: str, **kw: Any) -> SandboxResult:
    return SandboxResult(ok=False, status=status, error=error, **kw)


def _execute(req: SandboxRequest, debug: Optional[_Debug] = None) -> SandboxResult:
    lim = req.limits
    bridge = req.bridge if req.bridge is not None else NullBridge()
    if not isinstance(req.code, str) or not req.code.strip() or len(req.code.encode("utf-8", "replace")) > MAX_CODE_BYTES:
        return _fail(BAD_REQUEST, "code must be a non-empty string of at most 64 KB")
    args_text = _json_size_ok(dict(req.entry_args) if isinstance(req.entry_args, Mapping) else None, MAX_ARGS_BYTES)
    if args_text is None:
        return _fail(BAD_REQUEST, "entry_args must be a JSON object of at most 128 KB")

    t0 = time.monotonic()
    nonce = secrets.token_hex(16)
    wire = _Wire()
    scratch = tempfile.mkdtemp(prefix="iris_forge_")
    res = SandboxResult(ok=False, status="")   # "" = undecided: the exit code classifies it
    proc: Optional[subprocess.Popen] = None
    threads: list[threading.Thread] = []
    stderr_parts: list[bytes] = []
    try:
        kw: dict[str, Any] = dict(stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, cwd=scratch,
                                  close_fds=True)
        if sys.platform == "win32":
            kw["creationflags"] = 0x08000000 | 0x00000200   # CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP
        else:
            kw["start_new_session"] = True
        try:
            proc = subprocess.Popen(child_argv(scratch, nonce, lim, debug=debug), env=forge_env(scratch), **kw)
        except (OSError, ValueError) as e:
            return _fail(SPAWN_FAILED, f"could not start the sandbox child ({type(e).__name__})")
        res.pid = proc.pid
        if debug is not None and debug.on_spawn is not None:
            debug.on_spawn(proc, scratch)
        q: "queue.Queue" = queue.Queue()
        for target, a in ((_reader, (proc.stdout, q, wire.key)), (_drain_stderr, (proc.stderr, stderr_parts))):
            th = threading.Thread(target=target, args=a, daemon=True)
            th.start()
            threads.append(th)

        _run_loop(req, bridge, proc, q, nonce, wire, args_text, scratch, res, t0)
        if proc.poll() is None:
            # terminal frame seen but the process lingers (or we decided to stop): it must not outlive the run
            try:
                proc.wait(timeout=2.0)
            except subprocess.TimeoutExpired:
                res.killed = True
                _kill_exact(proc)
        res.exit_code = proc.returncode
        _classify_exit(res)
    except Exception as e:  # noqa: BLE001 - never raise into the hub; the child is reaped below
        res = SandboxResult(ok=False, status=ERROR, error=f"sandbox runner failure ({type(e).__name__})",
                            pid=res.pid, logs=res.logs, calls=res.calls)
    finally:
        if proc is not None:
            if proc.poll() is None:
                res.killed = True
                _kill_exact(proc)
            for s in (proc.stdin, proc.stdout, proc.stderr):
                try:
                    if s is not None:
                        s.close()
                except (OSError, ValueError):
                    pass
        for th in threads:
            th.join(timeout=2.0)
        res.stderr = b"".join(stderr_parts).decode("utf-8", "replace")[:STDERR_CAP]
        res.scratch_cleaned = _remove_scratch(scratch)
        res.wall_s = round(time.monotonic() - t0, 3)
    return res


def _run_loop(req: SandboxRequest, bridge: Bridge, proc: subprocess.Popen, q: "queue.Queue", nonce: str,
              wire: "_Wire", args_text: str, scratch: str, res: SandboxResult, t0: float) -> None:
    lim = req.limits
    out_cap = lim.output_kb * 1024
    log_cap = lim.log_kb * 1024
    log_bytes = 0
    over_budget = 0

    def stop(status: str, error: str, *, violation: Optional[str] = None, kill: bool = True) -> None:
        res.status, res.ok, res.error = status, False, error
        if violation is not None:
            res.violation = violation
        if kill and proc.poll() is None:
            res.killed = True
            _kill_exact(proc)

    init = {"n": nonce, "k": "init", "code": req.code, "args": json.loads(args_text), "seed": int(req.seed),
            "now": str(req.now)[:64]}
    if not _write_frame(proc, init, wire):
        # the child may have died already (e.g. exit 97): let the classifier read the exit code
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            stop(PROTOCOL, "the sandbox child did not accept the request")
        return

    child_time = 0.0
    last = time.monotonic()
    while True:
        now = time.monotonic()
        child_time += now - last
        last = now
        if child_time > lim.wall_s:
            return stop(TIMEOUT, f"the tool ran longer than {lim.wall_s:g}s")
        if now - t0 > lim.total_cap_s:
            return stop(TIMEOUT, "the run exceeded its absolute time cap")
        used, entries = _scratch_usage(scratch)
        if used > lim.scratch_kb * 1024 or entries > SCRATCH_MAX_ENTRIES:
            return stop(VIOLATION, "scratch quota exceeded", violation="scratch quota exceeded")
        try:
            kind, payload = q.get(timeout=0.05)
        except queue.Empty:
            if proc.poll() is not None:
                try:
                    kind, payload = q.get(timeout=1.0)
                except queue.Empty:
                    return
            else:
                continue
        if kind == "eof":
            return
        if kind == "bad":
            return stop(PROTOCOL, payload, violation="protocol_violation")
        msg = payload
        if msg.get("n") != nonce or not isinstance(msg.get("k"), str):
            return stop(PROTOCOL, "frame without the run nonce", violation="protocol_violation")
        k = msg["k"]
        if k == "log":
            t = msg.get("t")
            if isinstance(t, str) and len(res.logs) < MAX_LOG_LINES and log_bytes + len(t[:512]) <= log_cap:
                log_bytes += len(t[:512])
                res.logs.append(t[:512])
            continue
        if k == "fatal":
            why = msg.get("why")
            return stop(PROTOCOL, "the sandbox child hit an internal error",
                        violation=why[:200] if isinstance(why, str) else "fatal")
        if k == "violation":
            why = msg.get("why")
            return stop(VIOLATION, "the tool did something the sandbox forbids",
                        violation=why[:200] if isinstance(why, str) else "violation")
        if k in ("done", "error"):
            res.output = str(msg.get("out", ""))[:lim.stdio_kb * 1024]
            res.forged_stderr = str(msg.get("err", ""))[:lim.stdio_kb * 1024]
            res.truncated = bool(msg.get("trunc"))
            used, entries = _scratch_usage(scratch)   # final check: a run that writes and exits at once is still over quota
            if used > lim.scratch_kb * 1024 or entries > SCRATCH_MAX_ENTRIES:
                return stop(VIOLATION, "scratch quota exceeded", violation="scratch quota exceeded")
            if k == "error":
                typ = msg.get("type")
                res.error_type = str(msg.get("name", ""))[:80]
                res.status = OVERSIZE if typ == "oversize" else ERROR
                res.error = str(msg.get("msg", ""))[:300]
                res.ok = False
                return
            text = msg.get("r")
            if not isinstance(text, str) or len(text) > out_cap:
                return stop(PROTOCOL, "result missing or over the output limit", violation="protocol_violation")
            try:
                res.value = json.loads(text)
            except (ValueError, RecursionError):
                return stop(PROTOCOL, "result is not valid JSON", violation="protocol_violation")
            res.ok, res.status, res.error = True, OK, ""
            return
        if k != "call":
            return stop(PROTOCOL, "unknown frame kind", violation="protocol_violation")

        # ---- a bridge call
        tool, cargs, rid = msg.get("tool"), msg.get("args"), msg.get("id")
        if (not isinstance(tool, str) or not tool or len(tool) > 128 or not isinstance(cargs, dict)
                or isinstance(rid, bool) or not isinstance(rid, int)):
            return stop(PROTOCOL, "malformed bridge call", violation="protocol_violation")
        res.calls += 1
        if res.calls > lim.broker_calls:
            over_budget += 1
            if over_budget > BUDGET_GRACE:
                return stop(BUDGET, f"more than {lim.broker_calls} bridge calls", violation="call budget exceeded")
            reply: dict[str, Any] = {"ok": False, "error": f"budget: at most {lim.broker_calls} calls per run"}
        else:
            try:
                raw = bridge.call(tool, cargs)
                text = _json_size_ok(raw if isinstance(raw, Mapping) else None, BRIDGE_RESULT_MAX)
                reply = json.loads(text) if text is not None else {"ok": False, "error": "result_unusable_or_too_large"}
            except BridgeViolation as e:
                return stop(VIOLATION, "the tool made a request the broker forbids", violation=str(e)[:200] or "bridge")
            except Exception as e:  # noqa: BLE001 - a broken broker must not crash the runner
                reply = {"ok": False, "error": f"broker_error: {type(e).__name__}"}
        last = time.monotonic()   # time inside bridge.call (a human card) is not the tool's wall time
        if not _write_frame(proc, {"n": nonce, "k": "result", "id": rid, "v": reply}, wire):
            return stop(PROTOCOL, "the child stopped reading bridge replies")


def _classify_exit(res: SandboxResult) -> None:
    """If no frame decided the outcome (status still empty), derive it from how the child ended."""
    if res.status:
        return
    code = res.exit_code
    if code == EXIT_LIMITS_FAILED:
        res.status, res.ok, res.error = SANDBOX_FAILED, False, "the OS limits could not be applied; the code was not run"
    elif code == EXIT_VIOLATION:
        res.status, res.ok = VIOLATION, False
        res.error = "the tool did something the sandbox forbids"
        res.violation = res.violation or "audit violation"
    elif code == EXIT_PROTOCOL:
        res.status, res.ok, res.error = PROTOCOL, False, "the sandbox child hit a protocol error"
        res.violation = res.violation or "protocol_violation"
    elif code == 0:
        res.status, res.ok, res.error = PROTOCOL, False, "the sandbox child ended without returning a result"
        res.violation = res.violation or "protocol_violation"
    else:
        res.status, res.ok = LIMIT, False
        res.error = f"the tool was stopped by its resource limits or crashed (exit code {code})"


def run_request(req: SandboxRequest) -> SandboxResult:
    return _guarded(req, None)


def _guarded(req: SandboxRequest, debug: Optional[_Debug]) -> SandboxResult:
    try:
        return _execute(req, debug)
    except Exception as e:  # noqa: BLE001 - last line of defence: never raise into the hub
        return _fail(ERROR, f"sandbox runner failure ({type(e).__name__})")


def run_forged(code: str, entry_args: Mapping[str, Any], *, limits: Optional[SandboxLimits] = None,
               bridge: Optional[Bridge] = None, seed: int = 0, now: str = "") -> SandboxResult:
    """Run forged tool source (``def run(args, iris=None)``) in the sandbox child. Blocking; call it from a worker
    thread or use ``arun_forged``. The source is expected to have passed ``staticcheck.check`` already: this is the
    SECOND layer, it re-enforces the import allowlist and more at run time."""
    try:
        lim = limits if limits is not None else SandboxLimits()
        if not isinstance(lim, SandboxLimits):
            lim = SandboxLimits.from_manifest(lim)
    except (ValueError, TypeError) as e:
        return _fail(BAD_REQUEST, str(e))
    return _guarded(SandboxRequest(code, entry_args, lim, bridge, seed, now), None)


class _LoopBridge:
    """Adapts an async broker (``async def call``) to the blocking Bridge protocol for use from a worker thread."""

    def __init__(self, bridge: Any, loop: asyncio.AbstractEventLoop) -> None:
        self._b, self._loop = bridge, loop

    def call(self, tool: str, args: dict[str, Any]) -> Mapping[str, Any]:
        r = self._b.call(tool, args)
        if asyncio.iscoroutine(r) or isinstance(r, asyncio.Future):
            return asyncio.run_coroutine_threadsafe(_await(r), self._loop).result()
        return r


async def _await(x: Any) -> Any:
    return await x


async def arun_forged(code: str, entry_args: Mapping[str, Any], *, limits: Optional[SandboxLimits] = None,
                      bridge: Any = None, seed: int = 0, now: str = "") -> SandboxResult:
    """Same as ``run_forged`` but off the event loop; ``bridge.call`` may be a coroutine function."""
    loop = asyncio.get_running_loop()
    wrapped = _LoopBridge(bridge, loop) if bridge is not None else None
    return await asyncio.to_thread(run_forged, code, entry_args, limits=limits, bridge=wrapped, seed=seed, now=now)


def _run_forged_debug(code: str, entry_args: Mapping[str, Any], *, limits: Optional[SandboxLimits] = None,
                      bridge: Optional[Bridge] = None, imports: tuple[str, ...] = (), no_audit: bool = False,
                      fail_limits: bool = False, unblock: tuple[str, ...] = (), off: tuple[str, ...] = (),
                      on_spawn: Optional[Callable[[subprocess.Popen, str], None]] = None) -> SandboxResult:
    """TEST SEAM ONLY (tests/test_forge_sandbox.py). ``imports=('*',)`` switches the import allowlist off (the module
    list in ``harness.DEBUG_PRELOAD`` is preloaded) so the tests can reach the audit layer UNDER the import guard;
    ``no_audit`` skips the hook so the OS limits can be tested alone; ``fail_limits`` simulates a failure to apply
    the limits (child must exit 97 without reading the code). ``unblock`` removes single entries from the audit deny
    sets (exact events, prefixes, getattr names) and ``off`` switches single layers off (``audit-import``, ``guard``,
    ``finder``, ``machinery``) so each layer / entry can be tested alone. Nothing in the product calls this."""
    dbg = _Debug(imports=tuple(imports), unblock=tuple(unblock), off=tuple(off), no_audit=no_audit,
                 fail_limits=fail_limits, on_spawn=on_spawn)
    return _guarded(SandboxRequest(code, entry_args, limits or SandboxLimits(), bridge), dbg)


__all__ = ["Bridge", "BridgeViolation", "NullBridge", "SandboxLimits", "SandboxRequest", "SandboxResult",
           "run_forged", "arun_forged", "run_request", "forge_env", "FORGE_ENV_ALLOW"]
