"""Ollama stall guard (docs/OLLAMA-RELIABILITY.md), all against a FAKE Ollama."""
import asyncio
import time

import httpx
import pytest

from hub import doctor, models, ollama_health as health
from tests.fake_ollama import GB, FakeOllama

MSGS = [{"role": "user", "content": "hi"}]


@pytest.fixture
def env(monkeypatch):
    monkeypatch.setenv("IRIS_OLLAMA_HEALTH", "1")
    monkeypatch.setenv("IRIS_VRAM_GB", "16")
    monkeypatch.setenv("IRIS_MODEL_ATTEMPTS", "1")
    health.reset()
    models._ps_cache = None
    models._ps_sizes.clear()
    models._size_cache.clear()
    models._load_locks.clear()
    models._agent_idle, models._agent_inflight = None, 0
    models._NO_THINK.clear()
    monkeypatch.setattr(models, "FIRST_TOKEN_RESIDENT_S", 0.4)
    monkeypatch.setattr(models, "FIRST_TOKEN_LOADING_S", 0.8)
    monkeypatch.setattr(models, "INACTIVITY_S", 0.4)
    monkeypatch.setattr(models, "_backoff", lambda a: 0)
    monkeypatch.setattr(models, "load_roles", lambda: {
        "agent": ["gpt"], "fast": ["qwen"], "vision": ["gem"]})
    monkeypatch.setattr(health, "CANARY_TIMEOUT_S", 0.4)
    monkeypatch.setattr(health, "CANARY_MIN_GAP_S", 0.0)
    monkeypatch.setattr(health, "PROBE_INTERVAL_S", 0.05)
    monkeypatch.setattr(health, "IDLE_WAIT_S", 0.2)
    notes = []
    monkeypatch.setattr(health, "_notice", lambda title, detail="": notes.append(title))
    acts = []
    monkeypatch.setattr(models, "_activity", lambda title, detail=None: acts.append(title))

    def install(fake):
        monkeypatch.setattr(models, "_client", lambda tmo: httpx.AsyncClient(
            transport=fake, base_url="http://x", timeout=tmo))
        return fake

    install.notes, install.acts = notes, acts
    yield install
    health.reset()


SIZES = {"gpt": 13 * GB, "qwen": 3 * GB, "gem": 9 * GB}


async def _settle():
    await asyncio.sleep(0.05)
    while health._s.checking is not None and not health._s.checking.done():
        await asyncio.sleep(0.02)
    await models.drain_background()


@pytest.mark.asyncio
async def test_swap_hang_marks_stalled_and_degrades_to_resident(env):
    fake = env(FakeOllama(SIZES, resident=["qwen"]))
    fake.wedged_swap = True
    with pytest.raises(models.ModelChainError):
        await models.chat("agent", MSGS, timeout=20)            # swap to gpt hangs, then is cut
    await _settle()
    # Ollama itself still answers (resident canary passes): not degraded, but gpt is stalled.
    assert not health.is_degraded()
    assert health.stalled_models() == ["gpt"]
    assert ("canary", "qwen") in fake.log
    t0 = time.monotonic()
    res = await models.chat("agent", MSGS, timeout=20)           # no new hang: served by resident qwen
    assert res.served_by == "qwen" and res.routed and time.monotonic() - t0 < 0.4
    with pytest.raises(models.ModelChainError):                  # first vision try hangs too (not known yet)
        await models.chat("vision", MSGS, timeout=20)
    await _settle()
    t0 = time.monotonic()
    with pytest.raises(models.OllamaDegraded):                   # now known: no stand-in, fail fast
        await models.chat("vision", MSGS, timeout=20)
    assert time.monotonic() - t0 < 0.4


@pytest.mark.asyncio
async def test_slow_but_alive_load_is_not_a_false_positive(env):
    fake = env(FakeOllama(SIZES, resident=["qwen"], load_s=0.5))   # slower than resident window, < loading window
    res = await models.chat("agent", MSGS, timeout=20)
    await _settle()
    assert res.content == "hello from gpt" and res.served_by == "gpt"
    assert not health.is_degraded() and health.stalled_models() == []
    assert not [n for n in env.notes]


@pytest.mark.asyncio
async def test_cancel_mid_load_releases_lock_and_verifies_state(env):
    fake = env(FakeOllama(SIZES, resident=["qwen"], load_s=5))
    task = asyncio.create_task(models.chat("agent", MSGS, timeout=30))
    await asyncio.sleep(0.2)
    assert models._load_lock().locked()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await _settle()
    assert not models._load_lock().locked()
    assert fake.cancelled == ["gpt"]                              # the HTTP stream was closed
    assert ("canary", "qwen") in fake.log                         # state verified against the resident model
    assert not health.is_degraded() and health.stalled_models() == []   # a user cancel is not a stall
    fake.load_s = 0
    assert (await models.chat("agent", MSGS, timeout=20)).served_by == "gpt"


@pytest.mark.asyncio
async def test_canary_failure_degrades_fails_fast_and_recovers(env):
    fake = env(FakeOllama(SIZES, resident=["gpt"]))
    fake.wedged_all = True
    with pytest.raises(models.ModelChainError):
        await models.chat("agent", MSGS, timeout=20)             # resident gpt stops answering: stall
    await _settle()
    assert health.is_degraded()
    assert any("stopped responding" in n for n in env.notes)
    assert "ollama_auto_restart" in health.snapshot()["fix"]
    t0 = time.monotonic()
    with pytest.raises(models.OllamaDegraded) as ei:
        await models.chat("agent", MSGS, timeout=20)
    assert "Ollama stopped responding" in str(ei.value) and "ollama ps" in str(ei.value)
    assert time.monotonic() - t0 < 2.0                            # fast, not a 75 s hang
    fake.wedged_all = False                                       # Ollama is restarted
    await asyncio.sleep(0.06)
    res = await models.chat("agent", MSGS, timeout=20)           # gate re-probes, recovers
    assert res.served_by == "gpt" and not health.is_degraded()
    assert any("responding again" in n for n in env.notes)


@pytest.mark.asyncio
async def test_no_concurrent_loads_and_waiter_reuses_loaded_model(env):
    fake = env(FakeOllama(SIZES, load_s=0.3))
    a, b, c = await asyncio.gather(
        models.chat("agent", MSGS, timeout=20),
        models.chat("fast", MSGS, timeout=20),
        models.chat("agent", MSGS, timeout=20))
    await _settle()
    assert fake.max_loads_in_flight == 1
    assert {a.served_by, b.served_by, c.served_by} == {"gpt", "qwen"}
    assert fake.log.count(("load", "gpt")) == 1                   # second agent call saw it resident


@pytest.mark.asyncio
async def test_vision_unloads_agent_first_announces_and_restores(env):
    fake = env(FakeOllama(SIZES, resident=["gpt"]))
    res = await models.chat("vision", MSGS, timeout=20)
    assert res.served_by == "gem"
    assert fake.log.index(("unload", "gpt")) < fake.log.index(("load", "gem"))
    assert any("vision" in a.lower() and "20 s" in a for a in env.acts)
    await _settle()
    assert list(fake.resident) == ["gpt"]                         # vision unloaded, agent back
    assert fake.log[-1] == ("warm", "gpt") or ("load", "gpt") in fake.log
    assert fake.max_loads_in_flight == 1


@pytest.mark.asyncio
async def test_vision_that_fits_does_not_touch_the_agent_model(env):
    fake = env(FakeOllama({"gpt": 4 * GB, "qwen": 3 * GB, "gem": 5 * GB}, resident=["gpt"]))
    assert (await models.chat("vision", MSGS, timeout=20)).served_by == "gem"
    await _settle()
    assert not [e for e in fake.log if e[0] == "unload"]
    assert set(fake.resident) == {"gpt", "gem"}


@pytest.mark.asyncio
async def test_vision_waits_out_concurrent_agent_call_instead_of_evicting(env, monkeypatch):
    fake = env(FakeOllama(SIZES, resident=["gpt"]))
    monkeypatch.setattr(models, "VISION_BUSY_WAIT_S", 0.2)
    models._agent_enter()                                         # an agent call is mid-flight
    try:
        with pytest.raises(models.ModelChainError, match="busy"):
            await models.chat("vision", MSGS, timeout=20)
    finally:
        models._agent_exit()
    assert not [e for e in fake.log if e[0] == "unload"]          # agent model untouched
    assert not models._load_lock().locked()


@pytest.mark.asyncio
async def test_status_and_doctor_report_degraded(env, monkeypatch):
    health.mark_degraded("canary failed")
    snap = health.snapshot()
    assert snap["status"] == "degraded" and "Stop-Process" in snap["fix"]
    from fastapi.testclient import TestClient
    from hub.server import app
    body = TestClient(app).get("/status").json()
    assert body["ollama"]["status"] == "degraded"

    monkeypatch.setattr(doctor, "_http_json", lambda url, timeout=2.0: {"connected_clients": 0, "ollama": snap}
                        if url.endswith("/status") else {})
    checks = doctor.check_ollama_health({"HUB_PORT": "7865"})
    fails = [c for c in checks if c.status == doctor.FAIL]
    assert fails and "Stop-Process" in fails[0].hint and "ollama serve" in fails[0].hint


@pytest.mark.asyncio
async def test_auto_restart_is_opt_in_with_cooldown(env, monkeypatch):
    calls = []
    monkeypatch.setattr(health, "restart_ollama", lambda: calls.append(1) or "relaunched")
    fake = env(FakeOllama(SIZES, resident=["gpt"]))
    monkeypatch.setattr(health, "_auto_restart_enabled", lambda: False)
    health.mark_degraded("x")
    await asyncio.sleep(0.05)
    assert calls == []                                            # default: never restarts
    health.reset()
    monkeypatch.setattr(health, "_auto_restart_enabled", lambda: True)
    health.mark_degraded("x")
    for _ in range(50):
        if calls:
            break
        await asyncio.sleep(0.05)
    assert calls == [1]
    await asyncio.sleep(1.5)
    health._s.status = "ok"
    health.mark_degraded("again")                                 # inside the cooldown
    await asyncio.sleep(0.1)
    assert calls == [1]
