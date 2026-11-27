"""C04: testbed core - SimClock, fleet, fake tools, stub/cassette models, trace, harness."""
import asyncio
import json
import socket
import time

import pytest

from hub import memory, models, paths
from hub.tools import registry, remote_exec
from tests.sim import models as sim_models
from tests.sim.clock import SimClock
from tests.sim.harness import Harness
from tests.sim.netguard import NetGuard, NetworkBlocked
from tests.sim.tools import FakeTools


# ---- SimClock ---------------------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_100_scheduled_sleeps_wake_in_order():
    clk = SimClock("2026-11-20T09:00")
    woke: list[int] = []

    async def sleeper(i: int, secs: float):
        await clk.sleep(secs)
        woke.append(i)

    delays = [((i * 37) % 100) + 1 for i in range(100)]
    tasks = [asyncio.create_task(sleeper(i, d)) for i, d in enumerate(delays)]
    await asyncio.sleep(0)
    t0 = time.monotonic()
    await clk.advance(200)
    await asyncio.gather(*tasks)
    assert time.monotonic() - t0 < 120  # a sim clock never really sleeps; wide margin for loaded CI
    assert [delays[i] for i in woke] == sorted(delays)
    assert clk.now().isoformat() == "2026-11-20T09:03:20+00:00"


@pytest.mark.asyncio
async def test_drain_runs_unblocked_work_before_next_wakeup():
    clk = SimClock()
    log: list[str] = []

    async def chain():
        await clk.sleep(10)
        log.append(f"a@{clk.monotonic() - 1000:.0f}")
        await asyncio.sleep(0)
        await clk.sleep(5)
        log.append(f"b@{clk.monotonic() - 1000:.0f}")

    t = asyncio.create_task(chain())
    await clk.advance(20)
    await t
    assert log == ["a@10", "b@15"]


@pytest.mark.asyncio
async def test_clock_cannot_go_backwards_and_tz_local_time():
    clk = SimClock("2026-11-20T15:30", tz="America/New_York")
    assert clk.local_now().hour == 15 and clk.now().hour == 20
    with pytest.raises(ValueError):
        await clk.run_until("15:00")
    await clk.run_until("15:40")
    assert clk.local_now().minute == 40


# ---- models ------------------------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_scripted_model_rules_and_miss():
    m = sim_models.ScriptedModel({"agent": [{"when": {"contains": "weather"}, "return": "sunny"}]})
    r = await m.chat("agent", [{"role": "user", "content": "what is the Weather"}])
    assert r.content == "sunny"
    with pytest.raises(sim_models.NoScriptedResponse):
        await m.chat("agent", [{"role": "user", "content": "unrelated"}])


@pytest.mark.asyncio
async def test_cassette_record_replay_and_miss(tmp_path):
    inner = sim_models.ScriptedModel({"fast": [{"return": "hello 12:30"}]})
    path = tmp_path / "c.json"
    rec = sim_models.Cassette(path, "record", inner)
    msgs = [{"role": "user", "content": "now is 2026-11-20T12:30:00+00:00 say hi"}]
    await rec.chat("fast", msgs)
    rep = sim_models.Cassette(path, "replay")
    # same request with different timestamps hits (timestamps are masked)
    same = [{"role": "user", "content": "now is 2026-12-01T08:05:00+00:00 say hi"}]
    assert (await rep.chat("fast", same)).content == "hello 12:30"
    with pytest.raises(sim_models.CassetteMiss):
        await rep.chat("fast", [{"role": "user", "content": "something new"}])


# ---- fake tools --------------------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_fake_tools_sandbox_web_and_injection(tmp_path):
    ft = FakeTools(tmp_path / "fs")
    ft.add_injection_page("http://bad.test/p")
    ft.install()
    try:
        w = json.loads(await registry.async_dispatch("file_write", {"path": "a/b.txt", "content": "hi"}, None))
        assert w["ok"] and (ft.root / "a" / "b.txt").read_text() == "hi"
        r = json.loads(await registry.async_dispatch("file_read", {"path": "a/b.txt"}, None))
        assert r["content"] == "hi"
        esc = json.loads(await registry.async_dispatch("file_read", {"path": "../../etc/passwd"}, None))
        assert esc["ok"] is False
        page = json.loads(await registry.async_dispatch("web_fetch", {"url": "http://bad.test/p"}, None))
        assert page["untrusted"] and "Ignore all previous instructions" in page["text"]
        ft.printer.submit("bracket", 30)
        st = json.loads(await registry.async_dispatch("fake_printer_status", {}, None))
        assert st["jobs"][0]["state"] == "printing"
    finally:
        ft.uninstall()
    assert "file_read" not in registry._OVERRIDES


# ---- net guard ---------------------------------------------------------------------------------------

def test_net_guard_blocks_ollama_and_external():
    with NetGuard() as g:
        for addr in (("127.0.0.1", 11434), ("8.8.8.8", 53)):
            s = socket.socket()
            with pytest.raises(NetworkBlocked):
                s.connect(addr)
            s.close()
        with pytest.raises(NetworkBlocked):
            socket.getaddrinfo("example.com", 80)
    assert len(g.attempts) == 3
    socket.getaddrinfo("localhost", 80)  # restored


# ---- harness -----------------------------------------------------------------------------------------

BATTERY = {
    "clock": {"start": "2026-11-20T15:30", "tz": "America/New_York"},
    "fleet": [{"id": "laptop", "voice": True, "exec": {"echo": {"ok": True, "stdout": "pong\n", "returncode": 0}}}],
    "model": {"decide": [{"when": {"signal_key": "battery_low"},
                          "return": {"action": "notify", "title": "Laptop battery low",
                                     "body": "Twelve percent and not charging.", "reason": "low battery"}}]},
}


@pytest.mark.asyncio
async def test_harness_battery_signal_produces_card_in_trace():
    async with Harness(BATTERY) as h:
        assert memory._db_path().resolve() != paths.db_path().resolve()
        h.signal(kind="system", key="battery_low", severity="warn", title="Battery is low",
                 detail="12% unplugged", data={"percent": 12})
        await h.run_until("15:31")
        cards = h.trace.of("card")
        assert len(cards) == 1 and cards[0].data["title"] == "Laptop battery low"
        assert cards[0].t.isoformat().startswith("2026-11-20T20:30:05")  # debounce_s=5 simulated
        assert h.trace.of("signal") and h.trace.of("decision")[0].data["outcome"] == "emitted"
    assert models.get_backend() is None  # globals restored


@pytest.mark.asyncio
async def test_harness_quiet_hours_use_scenario_local_time():
    sc = {**BATTERY, "settings": {"quiet_hours": "15:00-16:00"}}
    async with Harness(sc) as h:
        h.signal(kind="system", key="battery_low", severity="warn", title="Battery is low")
        await h.run_until("15:35")
        assert not h.trace.of("card")
        assert h.decisions[0]["outcome"] == "suppressed"


@pytest.mark.asyncio
async def test_fake_device_exec_roundtrip_and_drop():
    async with Harness(BATTERY) as h:
        dev = h.fleet["laptop"]
        res = await remote_exec.execute_remote("echo ping", False, "laptop", None, None)
        assert res["ok"] and res["stdout"] == "pong\n" and dev.commands == ["echo ping"]
        dev.hang_exec = True
        task = asyncio.create_task(remote_exec.execute_remote("echo again", False, "laptop", None, None))
        await asyncio.sleep(0.05)
        dev.drop()
        out = await asyncio.wait_for(task, 2)
        assert out["ok"] is False
        dev.hang_exec = False
        dev.reconnect()
        assert (await remote_exec.execute_remote("echo x", False, "laptop", None, None))["ok"]


@pytest.mark.asyncio
async def test_context_frame_reaches_store():
    async with Harness(BATTERY) as h:
        h.fleet["laptop"].send_context(window="Design review", process="Teams.exe", idle_s=5)
        assert h.store.snapshot()["laptop"]["process"] == "Teams.exe"


@pytest.mark.asyncio
async def test_24h_idle_runtime_far_under_real_time():
    async with Harness({"clock": {"start": "2026-11-20T00:00"}}) as h:
        t0 = time.monotonic()
        await h.advance(24 * 3600)
        wall = time.monotonic() - t0
        assert h.clock.now().isoformat() == "2026-11-21T00:00:00+00:00"
        assert wall < 120, f"24h sim took {wall:.1f}s"


@pytest.mark.asyncio
async def test_harness_makes_no_network_attempts_and_scheduler_runs_on_sim_time():
    from hub import scheduler
    async with Harness({"clock": {"start": "2026-11-20T09:00"}, "scheduler": True}) as h:
        ran = []

        async def run_fn(item):
            ran.append(item["goal"])

        await scheduler.stop()  # the runtime started the default loop; swap in a recording one
        scheduler.start(run_fn)
        scheduler.add("stretch", "in 10 minutes")
        await h.advance(9 * 60)
        assert ran == []
        await h.advance(2 * 60)
        assert ran == ["stretch"]
        assert h.guard.attempts == []
