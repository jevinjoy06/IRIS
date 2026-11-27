"""Hub-side system health sensor.

Split in two: `SignalEvaluator` is pure (readings in, signals out, explicit
clock) and `SystemSensor` does the I/O (get_system_info, psutil battery,
Ollama /api/ps) and publishes.

Signals fire only on state transitions: a rule must be breached continuously
for its `sustain` seconds to become active, must pass a looser *clear*
threshold (hysteresis) to become inactive again, and a per-key cooldown bounds
how often the same key can announce itself.

Published payload (topic "signals"):
  {"kind":"system","severity":"info|warn|critical","key":str,"title":str,
   "detail":str,"data":{}}
"""
from __future__ import annotations

import asyncio
import inspect
import logging
import os
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable

from hub import clock as _hub_clock

log = logging.getLogger("iris.proactive.system")

Publish = Callable[[str, dict], Any]  # may be sync or async


@dataclass
class Thresholds:
    cpu_percent: float = 90.0
    cpu_clear: float = 80.0
    cpu_sustain_s: float = 120.0
    ram_percent: float = 90.0
    ram_clear: float = 85.0
    ram_sustain_s: float = 30.0
    disk_free_percent: float = 10.0
    disk_free_clear: float = 12.0
    gpu_temp_c: float = 85.0
    gpu_temp_clear: float = 80.0
    gpu_sustain_s: float = 30.0
    battery_percent: float = 15.0
    battery_clear: float = 20.0
    ollama_down_sustain_s: float = 20.0
    model_unloaded_sustain_s: float = 0.0
    cooldown_s: float = 900.0


@dataclass
class Rule:
    key: str
    severity: str
    sustain_s: float
    # reading -> True (breached) / False (healthy) / None (unknown: keep state)
    breached: Callable[[dict], bool | None]
    # reading -> True (cleared) / False / None; evaluated only while active
    cleared: Callable[[dict], bool | None]
    title: str
    detail: Callable[[dict], str]
    data: Callable[[dict], dict] = lambda r: {}
    recovery_title: str | None = None


def _num(reading: dict, *path: str) -> float | None:
    cur: Any = reading
    for p in path:
        if not isinstance(cur, dict):
            return None
        cur = cur.get(p)
    if isinstance(cur, bool) or not isinstance(cur, (int, float)):
        return None
    return float(cur)


def _cmp(value: float | None, fn: Callable[[float], bool]) -> bool | None:
    return None if value is None else fn(value)


def _loaded(reading: dict) -> list[str]:
    o = reading.get("ollama") or {}
    return [m for m in o.get("models", []) if isinstance(m, str)]


def _same_model(a: str, b: str) -> bool:
    norm = lambda s: s[:-7] if s.endswith(":latest") else s  # noqa: E731
    return norm(a) == norm(b)


def build_rules(t: Thresholds, expected_model: Callable[[], str | None]) -> list[Rule]:
    disk_free = lambda r: (None if _num(r, "system", "disk_percent") is None  # noqa: E731
                           else 100.0 - _num(r, "system", "disk_percent"))
    batt_low = lambda r: (  # noqa: E731
        None if r.get("battery_plugged") is None or _num(r, "system", "battery_percent") is None
        else (not r["battery_plugged"]) and _num(r, "system", "battery_percent") < t.battery_percent
    )
    batt_clear = lambda r: (  # noqa: E731
        None if r.get("battery_plugged") is None or _num(r, "system", "battery_percent") is None
        else bool(r["battery_plugged"]) or _num(r, "system", "battery_percent") > t.battery_clear
    )

    def model_missing(r: dict) -> bool | None:
        want = expected_model()
        o = r.get("ollama")
        if not want or not o or not o.get("up"):
            return None  # can't say: unconfigured or Ollama down (own rule)
        return not any(_same_model(want, m) for m in _loaded(r))

    return [
        Rule("cpu_high", "warn", t.cpu_sustain_s,
             lambda r: _cmp(_num(r, "system", "cpu_percent"), lambda v: v > t.cpu_percent),
             lambda r: _cmp(_num(r, "system", "cpu_percent"), lambda v: v < t.cpu_clear),
             "CPU is pegged",
             lambda r: f"CPU above {t.cpu_percent:.0f}% for {t.cpu_sustain_s / 60:.0f}+ min "
                       f"(now {_num(r, 'system', 'cpu_percent'):.0f}%)",
             lambda r: {"cpu_percent": _num(r, "system", "cpu_percent")},
             "CPU load back to normal"),
        Rule("ram_high", "warn", t.ram_sustain_s,
             lambda r: _cmp(_num(r, "system", "ram_percent"), lambda v: v > t.ram_percent),
             lambda r: _cmp(_num(r, "system", "ram_percent"), lambda v: v < t.ram_clear),
             "Memory is nearly full",
             lambda r: f"RAM at {_num(r, 'system', 'ram_percent'):.0f}%",
             lambda r: {"ram_percent": _num(r, "system", "ram_percent")},
             "Memory pressure eased"),
        Rule("disk_low", "warn", 0.0,
             lambda r: _cmp(disk_free(r), lambda v: v < t.disk_free_percent),
             lambda r: _cmp(disk_free(r), lambda v: v > t.disk_free_clear),
             "Disk space is low",
             lambda r: f"Only {disk_free(r):.1f}% of the disk is free",
             lambda r: {"free_percent": disk_free(r)}),
        Rule("gpu_hot", "warn", t.gpu_sustain_s,
             lambda r: _cmp(_num(r, "system", "gpu", "temperature_c"), lambda v: v > t.gpu_temp_c),
             lambda r: _cmp(_num(r, "system", "gpu", "temperature_c"), lambda v: v < t.gpu_temp_clear),
             "GPU is running hot",
             lambda r: f"GPU at {_num(r, 'system', 'gpu', 'temperature_c'):.0f}C",
             lambda r: {"temperature_c": _num(r, "system", "gpu", "temperature_c")},
             "GPU temperature back to normal"),
        Rule("battery_low", "warn", 0.0, batt_low, batt_clear,
             "Battery is low",
             lambda r: f"Battery at {_num(r, 'system', 'battery_percent'):.0f}% and unplugged",
             lambda r: {"battery_percent": _num(r, "system", "battery_percent")}),
        Rule("ollama_down", "critical", t.ollama_down_sustain_s,
             lambda r: None if r.get("ollama") is None else not r["ollama"].get("up"),
             lambda r: None if r.get("ollama") is None else bool(r["ollama"].get("up")),
             "Ollama is not responding",
             lambda r: f"The local model server is unreachable ({(r.get('ollama') or {}).get('error', 'no response')})",
             lambda r: {},
             "Ollama is back"),
        Rule("model_unloaded", "info", t.model_unloaded_sustain_s, model_missing,
             lambda r: None if model_missing(r) is None else not model_missing(r),
             "Agent model is not loaded",
             lambda r: f"{expected_model()} is not resident; the next task will pay a cold start "
                       f"(loaded: {', '.join(_loaded(r)) or 'none'})",
             lambda r: {"expected": expected_model(), "loaded": _loaded(r)}),
    ]


@dataclass
class _State:
    active: bool = False
    breach_since: float | None = None
    last_emit: float | None = None


class SignalEvaluator:
    """Pure transition logic. `evaluate(reading, now)` returns new signals."""

    def __init__(self, thresholds: Thresholds | None = None,
                 expected_model: Callable[[], str | None] | None = None):
        self.t = thresholds or Thresholds()
        self.rules = build_rules(self.t, expected_model or (lambda: None))
        self._state: dict[str, _State] = {r.key: _State() for r in self.rules}

    def evaluate(self, reading: dict, now: float) -> list[dict]:
        out: list[dict] = []
        for rule in self.rules:
            st = self._state[rule.key]
            try:
                out.extend(self._step(rule, st, reading, now))
            except Exception:  # a malformed reading must not break other rules
                log.exception("rule %s failed", rule.key)
        return out

    def _step(self, rule: Rule, st: _State, reading: dict, now: float) -> list[dict]:
        if not st.active:
            b = rule.breached(reading)
            if b is None:
                return []
            if not b:
                st.breach_since = None
                return []
            if st.breach_since is None:
                st.breach_since = now
            if now - st.breach_since < rule.sustain_s:
                return []
            st.active = True
            if st.last_emit is not None and now - st.last_emit < self.t.cooldown_s:
                return []  # re-breach inside cooldown: stay active, stay quiet
            st.last_emit = now
            return [self._signal(rule, rule.severity, rule.key, rule.title, rule.detail(reading),
                                 rule.data(reading))]
        c = rule.cleared(reading)
        if c:
            st.active = False
            st.breach_since = None
            if rule.recovery_title:
                return [self._signal(rule, "info", rule.key + ".recovered", rule.recovery_title,
                                     "", {})]
        return []

    @staticmethod
    def _signal(rule: Rule, severity: str, key: str, title: str, detail: str, data: dict) -> dict:
        return {"kind": "system", "severity": severity, "key": key, "title": title,
                "detail": detail, "data": data}


# ------------------------------------------------------------------ I/O layer

def _default_ollama_base() -> str:
    base = os.getenv("OLLAMA_BASE_URL", "http://localhost:11434/v1").rstrip("/")
    return base[:-3] if base.endswith("/v1") else base


async def read_ollama(base_url: str | None = None, timeout: float = 3.0) -> dict:
    import httpx

    url = (base_url or _default_ollama_base()).rstrip("/") + "/api/ps"
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            resp = await client.get(url)
            resp.raise_for_status()
            models = [m.get("name") or m.get("model") for m in resp.json().get("models", [])]
        return {"up": True, "models": [m for m in models if isinstance(m, str)]}
    except Exception as e:
        return {"up": False, "models": [], "error": type(e).__name__}


def read_system() -> dict:
    """Blocking (cpu_percent samples for 1 s): call via a thread."""
    from hub.tools.system_info import get_system_info

    info = get_system_info()
    if not info.get("ok"):
        return {}
    return info


def read_battery_plugged() -> bool | None:
    try:
        import psutil

        b = psutil.sensors_battery()
        return None if b is None else bool(b.power_plugged)
    except Exception:
        return None


class SystemSensor:
    def __init__(
        self,
        publish: Publish,
        interval: float = 15.0,
        thresholds: Thresholds | None = None,
        *,
        expected_model: Callable[[], str | None] | str | None = None,
        read_fn: Callable[[], Awaitable[dict]] | None = None,
        clock: Callable[[], float] | None = None,
    ):
        self._publish = publish
        self.interval = interval
        if isinstance(expected_model, str) or expected_model is None:
            fixed = expected_model
            expected_model = lambda: fixed  # noqa: E731
        self.evaluator = SignalEvaluator(thresholds, expected_model)
        self._read = read_fn or self.read
        self._clock = clock or (lambda: _hub_clock.get().monotonic())
        self._stop = asyncio.Event()
        self.latest: dict | None = None

    def latest_system_reading(self) -> dict | None:
        """The most recent reading (None before the first poll)."""
        return self.latest

    async def read(self) -> dict:
        system, ollama = await asyncio.gather(asyncio.to_thread(read_system), read_ollama())
        plugged = await asyncio.to_thread(read_battery_plugged)
        return {"system": system, "ollama": ollama, "battery_plugged": plugged}

    async def poll_once(self) -> list[dict]:
        try:
            reading = await self._read()
        except Exception:
            log.exception("system sensor read failed")
            return []
        self.latest = reading
        signals = self.evaluator.evaluate(reading, self._clock())
        for s in signals:
            try:
                res = self._publish("signals", s)
                if inspect.isawaitable(res):
                    await res
            except Exception:
                log.exception("publishing signal %s failed", s.get("key"))
        return signals

    async def run(self) -> None:
        while not self._stop.is_set():
            await self.poll_once()
            try:
                await self._sleep_or_stop()
            except asyncio.TimeoutError:
                pass

    async def _sleep_or_stop(self) -> None:
        waiter = asyncio.ensure_future(self._stop.wait())
        sleeper = asyncio.ensure_future(_hub_clock.get().sleep(self.interval))
        try:
            await asyncio.wait({waiter, sleeper}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for t in (waiter, sleeper):
                t.cancel()
            await asyncio.gather(waiter, sleeper, return_exceptions=True)

    def stop(self) -> None:
        self._stop.set()
