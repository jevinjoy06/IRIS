"""Device agent (clients/laptop/agent.py): non-blocking, tree-killing command runner."""
import asyncio
import json
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "clients" / "laptop"))
import agent  # noqa: E402

PY = f'"{sys.executable}"'


@pytest.mark.asyncio
async def test_run_command_ok():
    r = await agent.run_command(f'{PY} -c "print(42)"', 10)
    assert r["ok"] and r["returncode"] == 0 and r["stdout"].strip() == "42"


@pytest.mark.asyncio
async def test_timeout_kills_whole_tree_and_returns_on_time():
    # cmd -> python (grandchild) keeps the pipe open well past the timeout
    t0 = time.monotonic()
    r = await agent.run_command(f'{PY} -c "import time;time.sleep(60)"', 2)
    dt = time.monotonic() - t0
    assert not r["ok"] and "timed out after 2s" in r["error"]
    assert dt < 8, dt


@pytest.mark.asyncio
async def test_output_is_bounded():
    r = await agent.run_command(f'{PY} -c "print(\'x\'*500000)"', 20)
    assert r["ok"] and len(r["stdout"]) <= agent.MAX_OUTPUT_BYTES


@pytest.mark.asyncio
async def test_event_loop_stays_responsive_during_command():
    ticks = 0

    async def ticker():
        nonlocal ticks
        while True:
            await asyncio.sleep(0.05)
            ticks += 1

    t = asyncio.ensure_future(ticker())
    await agent.run_command(f'{PY} -c "import time;time.sleep(1)"', 10)
    t.cancel()
    assert ticks >= 8  # a blocking subprocess.run would give ~0


@pytest.mark.asyncio
async def test_handle_message_sends_timeout_result():
    sent = []

    class WS:
        async def send(self, data):
            sent.append(json.loads(data))

    msg = {"type": "exec_command", "request_id": "r1", "timeout": 1,
           "command": f'{PY} -c "import time;time.sleep(30)"'}
    await agent.handle_message(WS(), json.dumps(msg))
    assert sent[0]["type"] == "exec_result" and sent[0]["request_id"] == "r1"
    assert sent[0]["ok"] is False and "timed out" in sent[0]["error"]
