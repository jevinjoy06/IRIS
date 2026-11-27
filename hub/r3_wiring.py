"""R3 glue: starts the GPU courtesy monitor from the hub lifespan (hub/server.py calls ``start()``).

The monitor polls ``nvidia-smi`` (via ``gpu_courtesy``), advances the ``Courtesy`` state machine and hands the
result to the proactive engine's ``on_courtesy``, which flips ``models`` light mode and publishes exactly one
card per entry/exit. Config (env, set in ``hub/.env``): ``IRIS_GPU_COURTESY`` (default on; ``0`` = off),
``IRIS_GPU_COURTESY_INTERVAL_S`` (default 15), ``IRIS_GPU_COURTESY_ALLOW`` / ``_DENY`` (comma-separated exe
names, both empty by default). A failing ``nvidia-smi`` fails safe: no GPU pressure is assumed (normal mode) and
the failure is logged once. The clock and runner are injectable so tests never run ``nvidia-smi``.
"""
from __future__ import annotations

import asyncio
import inspect
import logging
import os
import subprocess

from hub.tools.safe_env import build_minimal_env
import time
from typing import Any, Callable

from hub import gpu_courtesy
from hub.tools.safe_env import build_minimal_env

log = logging.getLogger("iris.r3")

DEFAULT_INTERVAL_S = 15.0
_FALSY = ("0", "false", "off", "no")


def _names(raw: str | None) -> frozenset:
    return frozenset(x.strip().lower() for x in (raw or "").split(",") if x.strip())


def courtesy_config(env: dict | None = None) -> dict:
    e = os.environ if env is None else env
    try:
        interval = float(e.get("IRIS_GPU_COURTESY_INTERVAL_S", DEFAULT_INTERVAL_S))
        if not interval > 0:
            raise ValueError
    except (TypeError, ValueError):
        interval = DEFAULT_INTERVAL_S
    return {"enabled": str(e.get("IRIS_GPU_COURTESY", "1")).strip().lower() not in _FALSY,
            "interval": interval,
            "allow": _names(e.get("IRIS_GPU_COURTESY_ALLOW")),
            "deny": _names(e.get("IRIS_GPU_COURTESY_DENY"))}


def run_nvidia_smi(timeout: float = 5.0) -> str:
    """Default runner. Unlike ``gpu_courtesy.query_nvidia_smi`` it raises on failure so the monitor can log it."""
    r = subprocess.run(gpu_courtesy.QUERY_ARGS, capture_output=True, text=True, timeout=timeout, check=False,
                       env=build_minimal_env())
    if r.returncode != 0:
        raise RuntimeError(f"nvidia-smi exited {r.returncode}")
    return r.stdout


class CourtesyMonitor:
    def __init__(self, engine: Any, *, courtesy: gpu_courtesy.Courtesy | None = None,
                 runner: Callable[[], Any] | None = None, clock: Callable[[], float] = time.monotonic,
                 interval: float = DEFAULT_INTERVAL_S, sleep: Callable[[float], Any] = asyncio.sleep) -> None:
        self.engine = engine
        self.courtesy = courtesy or gpu_courtesy.Courtesy()
        self.runner = runner
        self.clock = clock
        self.interval = interval
        self._sleep = sleep
        self._warned = False

    async def _read(self) -> str:
        if self.runner is not None:
            out = self.runner()
            return await out if inspect.isawaitable(out) else out
        return await asyncio.to_thread(run_nvidia_smi)

    async def poll_once(self) -> str | None:
        try:
            procs = gpu_courtesy.parse_nvidia_smi(await self._read())
        except Exception as e:  # noqa: BLE001 - no nvidia-smi / driver hiccup: assume no pressure, log once
            if not self._warned:
                self._warned = True
                log.warning("gpu courtesy: nvidia-smi unavailable (%s); staying in normal mode", e)
            procs = []
        else:
            self._warned = False
        event = self.courtesy.observe(procs, self.clock())
        if event:
            await self.engine.on_courtesy(event)
        return event

    async def run(self) -> None:
        while True:
            try:
                await self.poll_once()
            except Exception:  # noqa: BLE001 - the monitor must outlive an engine/publish fault
                log.exception("gpu courtesy poll failed")
            await self._sleep(self.interval)


_task: asyncio.Task | None = None


def start(engine: Any = None, *, env: dict | None = None, runner: Callable[[], Any] | None = None,
          clock: Callable[[], float] = time.monotonic) -> asyncio.Task | None:
    """Start the courtesy monitor on the running loop (replacing any previous one). None when switched off."""
    global _task
    stop()
    cfg = courtesy_config(env)
    if not cfg["enabled"]:
        log.info("gpu courtesy: disabled by config")
        return None
    if engine is None:
        from hub.proactive import engine as proactive_engine
        engine = proactive_engine.runtime
    mon = CourtesyMonitor(engine, courtesy=gpu_courtesy.Courtesy(cfg["allow"], cfg["deny"]), runner=runner,
                          clock=clock, interval=cfg["interval"])
    _task = asyncio.get_running_loop().create_task(mon.run())
    return _task


def stop() -> None:
    global _task
    if _task is not None and not _task.done():
        _task.cancel()
    _task = None
