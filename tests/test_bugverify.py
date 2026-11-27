"""Regression tests added by the bug-verification pass (docs/qa/bug-verification.md).

Each one fails if the named bug comes back; found by mutation (re-introduce the bug, expect a red test).
"""
import asyncio
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "clients" / "laptop"))
import agent  # noqa: E402

from hub import server  # noqa: E402

PY = f'"{sys.executable}"'


def test_bug5_size_caps_are_absolute_limits():
    """BUG-5: the existing tests compare against the constants themselves, so raising a constant
    (or dropping the cap) went unnoticed. Pin the real numbers."""
    assert server.MAX_MESSAGE_TEXT_CHARS <= 64 * 1024
    assert server.MAX_FRAME_CHARS <= 256 * 1024


@pytest.mark.asyncio
async def test_bug1_timeout_really_kills_the_grandchild(tmp_path):
    """BUG-1: after the 30 s cap the whole process tree must be dead, not just abandoned.
    A grandchild appends to a file every 0.1 s; after the timeout returns it must stop."""

    beat = tmp_path / "beat.txt"
    code = (f"import time\\nwhile True:\\n open(r'{beat}','a').write('x'); time.sleep(0.1)")
    script = tmp_path / "beat.py"
    script.write_text(code.replace("\\n", "\n"))
    r = await agent.run_command(f'{PY} "{script}"', 1)
    assert not r["ok"] and "timed out" in r["error"]
    await asyncio.sleep(0.6)  # let any survivor write again
    size1 = beat.stat().st_size
    await asyncio.sleep(0.8)
    assert beat.stat().st_size == size1, "the command kept running after its timeout"
