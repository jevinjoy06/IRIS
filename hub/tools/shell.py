"""Shell command execution tool with basic safety checks."""
import asyncio
import locale
import logging
import os
import re
import signal
import subprocess
import sys
import threading

from hub.tools.safe_env import build_minimal_env

log = logging.getLogger("iris.shell")


DANGEROUS_PATTERNS = [
    r'rm\s+-rf',
    r'format\s+',
    r'del\s+/f\s+/s\s+/q\s+[cC]:',
    r'mkfs',
    r'dd\s+if=',
    r'shred\s+',
    # PowerShell Remove-Item with recursive and/or force flags, in either
    # order (e.g. "Remove-Item -Recurse -Force").
    r'remove-item(?=.*-recurse)(?=.*-force)',
    # Bare del/erase of anything, beyond the narrow /f /s /q C: pattern above.
    r'\b(del|erase)\s+',
    # Recursive directory removal (rd/rmdir /s).
    r'\b(rd|rmdir)\b.*/s',
    # rm with -r and -f combined into a single flag cluster, in either order
    # (e.g. "rm -fr", not just the exact "-rf" substring above).
    r'rm\s+-[rfvid]*r[rfvid]*f[rfvid]*\b|rm\s+-[rfvid]*f[rfvid]*r[rfvid]*\b',
    # rm with -r and -f as separate flags, in either order (e.g. "rm -f -r").
    r'rm\s+-[rfvid]*r[rfvid]*\s+-[rfvid]*f[rfvid]*\b|rm\s+-[rfvid]*f[rfvid]*\s+-[rfvid]*r[rfvid]*\b',
    # Process termination.
    r'taskkill',
    r'stop-process',
    # Registry deletion.
    r'reg\s+delete',
    # Disk partitioning.
    r'diskpart',
    # Truncating output redirect: a single ">" (overwrites the target file),
    # but not ">>" (appends) and not "N>&M" (fd duplication, e.g. "2>&1").
    r'(?<!>)>(?!>|&)\s*\S',
]


def is_destructive_pattern(command: str) -> bool:
    """Return True if the command matches a known destructive pattern."""
    command_lower = command.lower()
    return any(re.search(pattern, command_lower) for pattern in DANGEROUS_PATTERNS)


def execute(command: str, timeout: int = 30) -> dict:
    """
    Execute a shell command with a timeout limit. Does not perform safety checks;
    callers that need to gate destructive commands should call is_destructive_pattern().

    Args:
        command: The command to run
        timeout: Max execution time in seconds (capped at 30)

    Returns:
        Dict with ok, stdout, stderr, and returncode
    """
    # Enforce max timeout of 30 seconds
    timeout = min(timeout, 30)

    try:
        result = subprocess.run(
            command,
            shell=True,
            capture_output=True,
            text=True,
            timeout=timeout,
            env=build_minimal_env(),  # QW-01: never inherit the hub's secrets
        )
        return {
            "ok": True,
            "stdout": result.stdout,
            "stderr": result.stderr,
            "returncode": result.returncode,
        }
    except subprocess.TimeoutExpired:
        return {
            "ok": False,
            "error": f"Command timed out after {timeout}s",
            "stdout": "",
            "stderr": "",
            "returncode": -1,
        }
    except Exception as e:
        return {
            "ok": False,
            "error": str(e),
            "stdout": "",
            "stderr": "",
            "returncode": -1,
        }


def kill_process_tree(pid: int) -> None:
    """Kill ``pid`` and every descendant (cmd.exe -> python -> ... grandchildren)."""
    if sys.platform == "win32":
        try:
            subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"],
                           capture_output=True, timeout=10, env=build_minimal_env())
        except Exception as e:  # noqa: BLE001 - best effort, but never silent
            log.warning("taskkill %s failed: %s", pid, e)
    else:
        try:
            os.killpg(os.getpgid(pid), signal.SIGKILL)
        except (ProcessLookupError, PermissionError, OSError) as e:
            log.debug("killpg %s: %s", pid, e)


MAX_TIMEOUT_S = 30
# Per stream. A command that prints without end (``type`` on a huge file, a runaway loop) must not grow
# the hub's memory by gigabytes inside the 30 s window; the model only ever sees a short tail anyway.
MAX_CAPTURE_BYTES = 4 * 1024 * 1024
TAIL_CHARS = 1500
KILL_NOTE = "the process and everything it started were killed"


def tail(text: str, limit: int = TAIL_CHARS) -> str:
    """Last ``limit`` chars of ``text`` (the end of a log is where the reason is)."""
    text = (text or "").strip()
    return text if len(text) <= limit else "..." + text[-limit:]


def describe_exception(e: BaseException) -> str:
    """Never-empty text for an exception (``str(NotImplementedError())`` is '')."""
    return f"{type(e).__name__}: {e}" if str(e) else type(e).__name__


class _Capture:
    """Runs a child in worker threads so it works on ANY event loop.

    ``asyncio.create_subprocess_*`` raises a bare ``NotImplementedError`` on a
    Windows SelectorEventLoop, which is what ``uvicorn --reload`` (``python -m
    hub``) uses; the old code surfaced that as ``error: ""``. Threads + Popen do
    not depend on the loop type, keep partial output when the child has to be
    killed, and can be killed from the cancellation path.
    """

    def __init__(self) -> None:
        self.proc: subprocess.Popen | None = None
        self.out = bytearray()
        self.err = bytearray()
        self.timed_out = False

    def _pump(self, stream, buf: bytearray) -> None:
        try:
            while True:
                chunk = stream.read1(65536) if hasattr(stream, "read1") else stream.read(65536)
                if not chunk:
                    break
                room = MAX_CAPTURE_BYTES - len(buf)
                if room > 0:
                    buf.extend(chunk[:room])  # keep draining past the cap so the child never blocks on a full pipe
        except (OSError, ValueError):
            pass  # pipe closed under us after a kill; what we have is what we keep

    def run(self, args, *, shell_mode: bool, cwd: str | None, timeout: float,
            env: dict[str, str] | None = None) -> None:
        kwargs: dict = {}
        if sys.platform != "win32":
            kwargs["start_new_session"] = True  # own process group so killpg reaches grandchildren
        self.proc = subprocess.Popen(
            args, shell=shell_mode, cwd=cwd, stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            env=build_minimal_env() if env is None else env,  # QW-01: never the hub's real env
            **kwargs)
        readers = [threading.Thread(target=self._pump, args=(self.proc.stdout, self.out), daemon=True),
                   threading.Thread(target=self._pump, args=(self.proc.stderr, self.err), daemon=True)]
        for t in readers:
            t.start()
        try:
            self.proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            self.timed_out = True
            kill_process_tree(self.proc.pid)
            try:
                self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                log.warning("pid %s survived the tree kill", self.proc.pid)
        for t in readers:
            t.join(timeout=3)  # grandchildren that escaped the kill must not hang us

    def kill(self) -> None:
        if self.proc is not None and self.proc.poll() is None:
            kill_process_tree(self.proc.pid)


async def run_captured(args, *, shell_mode: bool, timeout: float, cwd: str | None = None,
                        env: dict[str, str] | None = None) -> dict:
    """Run a child without blocking the loop; returns raw facts, never raises
    (except CancelledError, after killing the tree).

    ``env`` defaults to :func:`build_minimal_env` (QW-01: the child never
    inherits the hub's real environment / secrets) — pass an explicit dict
    only when a caller has already built one the same way (e.g. git_local's
    GIT_* overrides layered on top of the same allowlist).

    Keys: spawn_error (str|None), timed_out, returncode, stdout/stderr (bytes).
    """
    cap = _Capture()
    loop = asyncio.get_running_loop()
    fut = loop.run_in_executor(None, lambda: cap.run(args, shell_mode=shell_mode, cwd=cwd, timeout=timeout, env=env))
    try:
        await asyncio.shield(fut)
    except asyncio.CancelledError:
        cap.kill()  # never leave the tree running
        raise
    except Exception as e:  # noqa: BLE001 - spawn failure is a tool result, not a crash
        return {"spawn_error": describe_exception(e), "timed_out": False, "returncode": None,
                "stdout": bytes(cap.out), "stderr": bytes(cap.err)}
    return {"spawn_error": None, "timed_out": cap.timed_out, "returncode": cap.proc.returncode,
            "stdout": bytes(cap.out), "stderr": bytes(cap.err)}


def _decode(data: bytes) -> str:
    try:
        return data.decode(locale.getpreferredencoding(False), errors="replace")
    except LookupError:
        return data.decode("utf-8", errors="replace")


async def execute_async(command: str, timeout: int = 30) -> dict:
    """Run ``command`` without blocking the event loop; cancellable.

    On timeout or task cancellation the WHOLE process tree is killed (killing
    only the shell leaves grandchildren holding the output pipes). Same result
    shape as :func:`execute`, and ``error`` is NEVER empty when something went
    wrong: a timeout names the limit (and keeps the partial output), a spawn
    failure names the exception, a non-zero exit carries the code and the tail
    of stderr/stdout.
    """
    timeout = max(1, min(timeout, MAX_TIMEOUT_S))
    r = await run_captured(command, shell_mode=True, timeout=timeout)
    stdout, stderr = _decode(r["stdout"]), _decode(r["stderr"])
    if r["spawn_error"]:
        return {"ok": False, "error": f"could not start the command: {r['spawn_error']}",
                "stdout": stdout, "stderr": stderr, "returncode": -1}
    if r["timed_out"]:
        partial = " Partial output is included." if (stdout or stderr) else " It printed nothing before that."
        return {"ok": False,
                "error": f"Command timed out after {timeout}s (the limit); {KILL_NOTE}.{partial}",
                "timed_out": True, "stdout": stdout, "stderr": stderr, "returncode": -1}
    rc = r["returncode"]
    out = {"ok": True, "stdout": stdout, "stderr": stderr, "returncode": rc}
    if rc != 0:
        detail = tail(stderr) or tail(stdout) or "no output"
        out["error"] = f"exited with code {rc}: {detail}"
    return out
