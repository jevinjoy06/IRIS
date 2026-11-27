"""BUG-4: cancelling / timing out a shell command must kill the whole process tree."""
import asyncio
import pathlib
import sys
import time

import psutil
import pytest

from hub.tools import shell

_PY = sys.executable.replace("\\", "/")

_SCRIPT = """\
import os, subprocess, sys, time
if len(sys.argv) > 2:
    open(sys.argv[1], 'w').write(str(os.getpid()))
    time.sleep(60)
else:
    subprocess.Popen([sys.executable, __file__, sys.argv[1], 'g'])
    time.sleep(60)
"""


def _tree_cmd(tmp_path) -> tuple[str, pathlib.Path]:
    """A command whose grandchild python records its pid, then everything sleeps."""
    pidfile = tmp_path / "pid.txt"
    script = tmp_path / "tree.py"
    script.write_text(_SCRIPT)
    return f'"{_PY}" "{script}" "{pidfile}"', pidfile


async def _wait_pid(pidfile, timeout=10):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        try:
            txt = pidfile.read_text().strip()
            if txt:
                return int(txt)
        except (OSError, ValueError):
            pass
        await asyncio.sleep(0.1)
    raise AssertionError("grandchild never started")


async def _assert_dead(pid, timeout=5):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if not psutil.pid_exists(pid):
            return
        await asyncio.sleep(0.1)
    raise AssertionError(f"grandchild {pid} still alive")


@pytest.mark.asyncio
async def test_cancel_kills_grandchildren_quickly(tmp_path):
    cmd, pidfile = _tree_cmd(tmp_path)
    task = asyncio.create_task(shell.execute_async(cmd, 30))
    gpid = await _wait_pid(pidfile)
    t0 = time.monotonic()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await _assert_dead(gpid, 3)
    assert time.monotonic() - t0 < 3


@pytest.mark.asyncio
async def test_timeout_kills_tree_and_returns_promptly(tmp_path):
    cmd, pidfile = _tree_cmd(tmp_path)
    t0 = time.monotonic()
    res = await shell.execute_async(cmd, 2)
    assert res["ok"] is False and "timed out" in res["error"]
    assert time.monotonic() - t0 < 8  # not the 60 s the grandchild would hold the pipe
    await _assert_dead(await _wait_pid(pidfile), 5)


@pytest.mark.asyncio
async def test_execute_async_normal():
    res = await shell.execute_async("echo hello")
    assert res["ok"] is True and "hello" in res["stdout"] and res["returncode"] == 0


@pytest.mark.asyncio
async def test_run_step_enforces_deadline(monkeypatch):
    from hub.agent import runner
    from hub.tools import registry

    async def slow(*a, **k):
        await asyncio.sleep(30)
        return "{}"
    monkeypatch.setattr(registry, "async_dispatch", slow)
    ctx = runner.TaskContext(require_tool=False, learn=False, confirmer=None)
    result = runner.TaskResult(task_id="t", goal="g", ok=False, answer="")
    t0 = time.monotonic()
    content, ok = await runner._run_step(ctx, "t", "system_info", {}, {"system_info"}, {}, result,
                                         deadline=time.monotonic() + 0.5)
    assert ok is False and "timed out" in content
    assert time.monotonic() - t0 < 2.5
