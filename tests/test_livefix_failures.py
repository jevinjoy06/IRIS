"""BUG-22: tool failures must say why; subprocess tools must work on a Selector loop."""
import asyncio
import json
import sys

import pytest

from hub.agent import runner
from hub.tools import run_python, shell


def _run_on_selector(coro_fn):
    """Windows `uvicorn --reload` (python -m hub) runs the app on a SelectorEventLoop,
    where asyncio.create_subprocess_* raises a bare NotImplementedError."""
    return asyncio.run(coro_fn(), loop_factory=asyncio.SelectorEventLoop)


def test_shell_works_on_selector_loop():
    async def go():
        return await shell.execute_async("echo hello")
    r = _run_on_selector(go)
    assert r["ok"] and "hello" in r["stdout"] and r["returncode"] == 0


def test_run_python_works_on_selector_loop():
    async def go():
        return await run_python.run("print(6*7)")
    r = _run_on_selector(go)
    assert r["ok"] and "42" in r["stdout"]


@pytest.mark.asyncio
async def test_nonzero_exit_has_code_and_tail():
    r = await shell.execute_async(f'"{sys.executable}" -c "import sys; sys.stderr.write(\'boom reason\'); sys.exit(7)"')
    assert "7" in r["error"] and "boom reason" in r["error"]
    assert r["returncode"] == 7


@pytest.mark.asyncio
async def test_timeout_states_limit_kill_and_keeps_partial_output():
    cmd = f'"{sys.executable}" -c "import time; print(\'early\', flush=True); time.sleep(30)"'
    r = await shell.execute_async(cmd, 2)
    assert r["ok"] is False and r["timed_out"] is True
    assert "2s" in r["error"] and "killed" in r["error"]
    assert "early" in r["stdout"]


@pytest.mark.asyncio
async def test_spawn_failure_never_empty(monkeypatch):
    def boom(*a, **k):
        raise NotImplementedError()
    monkeypatch.setattr(shell.subprocess, "Popen", boom)
    r = await shell.execute_async("echo x")
    assert r["ok"] is False and "NotImplementedError" in r["error"]
    r2 = await run_python.run("print(1)")
    assert r2["ok"] is False and "NotImplementedError" in r2["error"]


@pytest.mark.asyncio
async def test_run_python_failures_explained():
    r = await run_python.run("import sys\nprint('seen')\nsys.exit(3)")
    assert r["ok"] is False and "3" in r["error"] and "seen" in r["error"]
    t = await run_python.run("import time\nprint('pre', flush=True)\ntime.sleep(30)", 2)
    assert t["ok"] is False and "2s" in t["error"] and "killed" in t["error"] and "pre" in t["stdout"]


def test_failure_reason_never_empty():
    assert runner.failure_reason({"ok": False, "error": ""})
    assert "7" in runner.failure_reason({"ok": True, "returncode": 7})
    assert runner.failure_reason({"ok": False, "stderr": "bad thing"}) == "bad thing"


def test_describe_exception_never_empty():
    assert shell.describe_exception(NotImplementedError()) == "NotImplementedError"


@pytest.mark.asyncio
async def test_registry_crash_has_message(monkeypatch):
    from hub.tools import registry

    async def boom(*a, **k):
        raise NotImplementedError()
    monkeypatch.setattr(registry.run_python, "run", boom)
    out = json.loads(await registry.async_dispatch("run_python", {"code": "1", "risk": "none"}, None))
    assert out["ok"] is False and "NotImplementedError" in out["error"]
