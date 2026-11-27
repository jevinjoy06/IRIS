"""R23 real-small (T3): the live-model run, opt-in and serial. Never part of pytest or CI.

    IRIS_REAL_SMALL=1 python scripts/sim_nightly.py --tier t3        (or: npm run sim:real)

What it does, in order (each step can abort the run with a reason, nothing is retried silently):

1. ``enabled()``       the env flag ``IRIS_REAL_SMALL=1`` must be set, else the run is refused (exit 2).
2. ``isolation()``     process env must carry IRIS_ISOLATED=1, HUB_PORT in 7870-7879 and an IRIS_HOME that is a temp
                       dir; ports 7865 / 7866 / 7899 are refused outright. The live DB is never opened: the eval
                       scripts build their own throwaway DB under IRIS_HOME.
3. ``live_hub_busy()`` if something listens on :7865 the run aborts unless that hub is provably idle (read-only GET of
                       ``/api/tasks`` with ``IRIS_LIVE_TOKEN``; no token or an unreadable answer = busy, fail closed).
4. ``wait_idle_gpu()`` waits (bounded) for GPU utilisation to stay low for several samples, so it never competes with
                       the owner. No ``nvidia-smi`` = no GPU data = proceed (CPU box).
5. serial subprocesses (concurrency 1): ``scripts/eval_agent.py`` then ``scripts/eval_conversation.py``; the numbers
   are gated: task success >= 0.80, conversation judge mean >= 4.0.

Only numbers are returned / printed (no transcripts), so a T3 result can be pasted in a PR.
"""
from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path
from typing import Any, Callable

ROOT = Path(__file__).resolve().parents[2]
FORBIDDEN_PORTS = frozenset({7865, 7866, 7899})
PORT_RANGE = range(7870, 7880)
LIVE_PORT = 7865
GATES = {"task_success": 0.80, "judge_mean": 4.0}
GPU_IDLE_PCT = 15
GPU_IDLE_SAMPLES = 3


class RealRefused(RuntimeError):
    """The run must not start (flag, isolation or a busy live hub)."""


def enabled(env: dict | None = None) -> bool:
    return (env if env is not None else os.environ).get("IRIS_REAL_SMALL", "").strip() == "1"


def isolation(env: dict | None = None) -> int:
    """Validate the process env; returns the isolated hub port."""
    e = env if env is not None else os.environ
    if e.get("IRIS_ISOLATED", "").strip().lower() not in ("1", "true", "yes", "on"):
        raise RealRefused("IRIS_ISOLATED=1 is required")
    try:
        port = int(e.get("HUB_PORT", ""))
    except ValueError:
        raise RealRefused("HUB_PORT must be a port in 7870-7879") from None
    if port in FORBIDDEN_PORTS or port not in PORT_RANGE:
        raise RealRefused(f"HUB_PORT={port} refused (allowed 7870-7879; never 7865/7866/7899)")
    home = e.get("IRIS_HOME", "")
    if not home:
        raise RealRefused("IRIS_HOME (a temp dir) is required")
    h = Path(home).resolve()
    tmp = Path(tempfile.gettempdir()).resolve()
    if tmp not in h.parents and h != tmp:
        raise RealRefused(f"IRIS_HOME {h} is not under the temp dir {tmp}")
    return port


def _port_open(port: int, host: str = "127.0.0.1", timeout: float = 0.5) -> bool:
    """True when something may be listening. Fails closed: ONLY an explicit refusal proves nothing is there; a timeout
    (a busy hub with a full accept backlog) or any other error means "cannot rule it out" and counts as listening."""
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except ConnectionRefusedError:
        return False
    except OSError:
        return True


def live_hub_busy(*, port_open: Callable[[int], bool] | None = None, fetch: Callable[[str, str], Any] | None = None,
                  env: dict | None = None) -> str | None:
    """None when it is safe to run (nothing on :7865, or it is provably idle); else the reason to abort."""
    e = env if env is not None else os.environ
    if not (port_open or _port_open)(LIVE_PORT):
        return None
    token = e.get("IRIS_LIVE_TOKEN", "")
    if not token:
        return "a hub is listening on :7865 and IRIS_LIVE_TOKEN is not set, so idleness cannot be proven"
    try:
        data = (fetch or _fetch)(f"http://127.0.0.1:{LIVE_PORT}/api/tasks", token)
    except Exception as ex:  # noqa: BLE001 - unreadable = assume busy
        return f"the hub on :7865 did not answer the idle probe ({type(ex).__name__})"
    items = data.get("tasks", data) if isinstance(data, dict) else data
    if not isinstance(items, list):
        return "the hub on :7865 returned an unexpected task list"
    if any(not isinstance(t, dict) or "status" not in t for t in items):
        return "the hub on :7865 returned tasks without a status, so idleness cannot be proven"
    if any(str(t["status"]).lower() in ("running", "active", "in_progress", "started") for t in items):
        return "the hub on :7865 is mid-turn"
    return None


def _fetch(url: str, token: str) -> Any:
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}"})  # read-only GET
    with urllib.request.urlopen(req, timeout=3) as r:  # noqa: S310 - fixed loopback URL
        return json.loads(r.read().decode("utf-8"))


def gpu_util() -> int | None:
    exe = shutil.which("nvidia-smi")
    if not exe:
        return None
    try:
        out = subprocess.run([exe, "--query-gpu=utilization.gpu", "--format=csv,noheader,nounits"],
                             capture_output=True, text=True, timeout=10).stdout
        return max(int(x) for x in out.split())
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def wait_idle_gpu(*, timeout_s: float = 600, poll_s: float = 10, sample: Callable[[], int | None] = gpu_util,
                  sleep: Callable[[float], None] = time.sleep, now: Callable[[], float] = time.monotonic) -> bool:
    """True once GPU util stays below the threshold for several consecutive samples (or there is no GPU data)."""
    deadline, calm = now() + timeout_s, 0
    while now() < deadline:
        u = sample()
        if u is None:
            return True
        calm = calm + 1 if u < GPU_IDLE_PCT else 0
        if calm >= GPU_IDLE_SAMPLES:
            return True
        sleep(poll_s)
    return False


def summarize(agent: list[dict] | None, convo: dict | None) -> dict:
    """Numbers only. ``agent`` = eval_agent --json rows, ``convo`` = eval_conversation --json document."""
    out: dict = {}
    if agent is not None:
        real = [r for r in agent if not r.get("warn")]
        out["task_success"] = (sum(1 for r in real if r.get("ok")) / len(real)) if real else 0.0
        out["agent_scenarios"] = len(real)
        out["agent_infra_warnings"] = len(agent) - len(real)
    if convo is not None:
        s = convo.get("summary") or {}
        out["judge_mean"] = float(s.get("judge_mean") or 0.0)
        out["convo_det_mean"] = float(s.get("det_mean") or 0.0)
    return out


def check_gates(nums: dict) -> list[str]:
    fails = []
    for k, bound in GATES.items():
        if k not in nums:
            fails.append(f"gate {k}: not measured")
        elif nums[k] < bound:
            fails.append(f"gate {k}: {nums[k]:.2f} < {bound}")
    return fails


def _run(cmd: list[str], env: dict, timeout: float) -> int:
    return subprocess.run(cmd, cwd=ROOT, env=env, timeout=timeout).returncode


def run_real_small(*, env: dict | None = None, timeout_s: float = 3600, only_agent: str | None = None,
                   only_convo: str | None = None) -> dict:
    """The whole T3 run. Raises ``RealRefused`` before starting anything when a precondition fails."""
    e = dict(env if env is not None else os.environ)
    if not enabled(e):
        raise RealRefused("set IRIS_REAL_SMALL=1 to run against a live model")
    isolation(e)
    why = live_hub_busy(env=e)
    if why:
        raise RealRefused(why)
    if not wait_idle_gpu():
        raise RealRefused("the GPU did not go idle within the wait budget")
    tmp = Path(tempfile.mkdtemp(prefix="iris-real-"))
    try:
        a_json, c_json = tmp / "agent.json", tmp / "convo.json"
        a_cmd = [sys.executable, "scripts/eval_agent.py", "--json", str(a_json)] + (["--only", only_agent] if only_agent else [])
        c_cmd = [sys.executable, "scripts/eval_conversation.py", "--json", str(c_json)] + (["--only", only_convo] if only_convo else [])
        rc = {"agent": _run(a_cmd, e, timeout_s), "convo": _run(c_cmd, e, timeout_s)}      # serial: concurrency 1
        agent = json.loads(a_json.read_text("utf-8")) if a_json.exists() else None
        convo = json.loads(c_json.read_text("utf-8")) if c_json.exists() else None
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    nums = summarize(agent, convo)
    nums["exit_codes"] = rc
    nums["gate_failures"] = check_gates(nums)
    return nums
