"""run_python — run a Python snippet on the hub in a throwaway temp dir.

This is a *generic* capability: instead of a dedicated tool per problem, the
agent can write a few lines of Python. Isolation is light by design (it's the
user's own machine and the risk gate runs first): a fresh temp working
directory, ``-I`` isolated mode (no user site-packages / cwd on sys.path), a
hard timeout, and capped output.

SE-01: the snippet runs under ``hub.sandbox.boot`` (Job Object memory/process/CPU limits, an
audit hook that blocks network, process creation, writes outside the scratch folder and reads
of protected secret files, and a scrubbed environment). Defence in depth, not a perfect
sandbox: see ``hub/sandbox/__init__.py``. ``network=True`` / ``allow_writes_to`` lift single
restrictions and make the risk gate ask. ``IRIS_SANDBOX=0`` turns the shim off (tests only);
if the shim cannot set itself up the script is NOT run (exit 97).
"""
from __future__ import annotations

import logging
import os
import shutil
import sys
import tempfile
from pathlib import Path

from hub.sandbox import boot as sandbox_boot
from hub.tools import shell
from hub.tools.safe_env import build_minimal_env

log = logging.getLogger("iris.run_python")

MAX_TIMEOUT_S = 60
DEFAULT_TIMEOUT_S = 20
MAX_OUTPUT_CHARS = 8000
_ROOT = Path(__file__).resolve().parents[2]


def sandbox_enabled() -> bool:
    return os.environ.get("IRIS_SANDBOX", "1").strip().lower() not in ("0", "false", "no", "off")


def _cap(text: str) -> str:
    if len(text) <= MAX_OUTPUT_CHARS:
        return text
    return text[:MAX_OUTPUT_CHARS] + f"\n…[truncated {len(text) - MAX_OUTPUT_CHARS} chars]"


async def _run_async(code: str, timeout: int, network: bool = False, allow_writes_to: str | None = None) -> dict:
    workdir = Path(tempfile.mkdtemp(prefix="iris_py_"))
    script = workdir / "snippet.py"
    try:
        script.write_text(code, encoding="utf-8")
        if sandbox_enabled():
            argv = [sys.executable, "-I", "-c", sandbox_boot.BOOTSTRAP, str(_ROOT), str(script), str(workdir),
                    "--cpu-seconds", str(timeout + 5)]
            if network:
                argv.append("--network")
            if allow_writes_to:
                argv += ["--allow-write", str(allow_writes_to)]
            scratch = str(workdir)
            env = build_minimal_env({"TEMP": scratch, "TMP": scratch, "MPLCONFIGDIR": scratch,
                                     "PYTHONIOENCODING": "utf-8"})
        else:
            argv, env = [sys.executable, "-I", str(script)], None
        r = await shell.run_captured(argv, shell_mode=False, timeout=timeout, cwd=str(workdir), env=env)
        stdout = r["stdout"].decode("utf-8", errors="replace")
        stderr = r["stderr"].decode("utf-8", errors="replace")
        if r["spawn_error"]:
            return {"ok": False, "error": f"could not run python: {r['spawn_error']}",
                    "stdout": _cap(stdout), "stderr": _cap(stderr)}
        if r["timed_out"]:
            partial = ("Output printed before that is included."
                       if (stdout or stderr) else "It printed nothing before that.")
            return {"ok": False, "timed_out": True,
                    "error": f"timed out after {timeout}s (the limit); {shell.KILL_NOTE}. "
                             f"{partial} Narrow the work (a smaller folder, fewer files) or "
                             f"raise `timeout` (max {MAX_TIMEOUT_S}).",
                    "stdout": _cap(stdout), "stderr": _cap(stderr)}
        rc = r["returncode"]
        result = {"ok": rc == 0, "returncode": rc, "stdout": _cap(stdout), "stderr": _cap(stderr)}
        if rc == sandbox_boot.EXIT_SANDBOX_FAILED:
            result["error"] = "the sandbox could not be set up, so the code was not run: " + (shell.tail(stderr) or "no detail")
        elif rc != 0:
            result["error"] = f"exit code {rc}: " + (shell.tail(stderr) or shell.tail(stdout) or "no output")
        return result
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


async def run(code: str, timeout: int | None = None, network: bool = False,
              allow_writes_to: str | None = None) -> dict:
    """Run ``code`` off the event loop; returns {ok, stdout, stderr, returncode|error}."""
    if not isinstance(code, str) or not code.strip():
        return {"ok": False, "error": "code is required"}
    try:
        t = int(timeout) if timeout is not None and not isinstance(timeout, bool) else DEFAULT_TIMEOUT_S
    except (TypeError, ValueError):
        t = DEFAULT_TIMEOUT_S
    t = max(1, min(t, MAX_TIMEOUT_S))
    wd = allow_writes_to.strip() if isinstance(allow_writes_to, str) and allow_writes_to.strip() else None
    return await _run_async(code, t, network is True, wd)
