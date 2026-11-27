import pytest

from hub.proactive.sensors.system import SignalEvaluator, SystemSensor, Thresholds


def rd(cpu=10, ram=40, disk_used=50, gpu_temp=50, batt=None, plugged=None, ollama_up=True,
       models=("agent:8b",)):
    return {
        "system": {"cpu_percent": cpu, "ram_percent": ram, "disk_percent": disk_used,
                   "battery_percent": batt,
                   "gpu": {"temperature_c": gpu_temp} if gpu_temp is not None else None},
        "battery_plugged": plugged,
        "ollama": {"up": ollama_up, "models": list(models)},
    }


def keys(sigs):
    return [s["key"] for s in sigs]


def ev(**kw):
    return SignalEvaluator(Thresholds(**kw), lambda: "agent:8b")


def test_healthy_emits_nothing():
    e = ev()
    assert e.evaluate(rd(), 0) == []


def test_cpu_needs_sustained_breach():
    e = ev()
    assert e.evaluate(rd(cpu=95), 0) == []
    assert e.evaluate(rd(cpu=95), 60) == []
    sigs = e.evaluate(rd(cpu=95), 120)
    assert keys(sigs) == ["cpu_high"]
    s = sigs[0]
    assert s["kind"] == "system" and s["severity"] == "warn"
    assert set(s) == {"kind", "severity", "key", "title", "detail", "data"}


def test_cpu_dip_resets_sustain_timer():
    e = ev()
    e.evaluate(rd(cpu=95), 0)
    e.evaluate(rd(cpu=50), 60)
    assert e.evaluate(rd(cpu=95), 70) == []
    assert e.evaluate(rd(cpu=95), 150) == []  # only 80 s since restart
    assert keys(e.evaluate(rd(cpu=95), 190)) == ["cpu_high"]


def test_no_repeat_while_active():
    e = ev()
    e.evaluate(rd(cpu=95), 0)
    assert keys(e.evaluate(rd(cpu=95), 120)) == ["cpu_high"]
    for t in range(150, 5000, 30):
        assert e.evaluate(rd(cpu=95), t) == []


def test_hysteresis_between_clear_and_breach():
    e = ev()
    e.evaluate(rd(cpu=95), 0)
    e.evaluate(rd(cpu=95), 120)
    # 85% is below breach (90) but above clear (80): still active
    e.evaluate(rd(cpu=85), 130)
    assert e._state["cpu_high"].active
    sigs = e.evaluate(rd(cpu=70), 140)
    assert keys(sigs) == ["cpu_high.recovered"]
    assert sigs[0]["severity"] == "info"
    assert not e._state["cpu_high"].active


def test_cooldown_suppresses_flapping_reannounce():
    e = ev(cooldown_s=900)
    e.evaluate(rd(cpu=95), 0)
    assert keys(e.evaluate(rd(cpu=95), 120))
    e.evaluate(rd(cpu=50), 200)
    e.evaluate(rd(cpu=95), 300)
    assert e.evaluate(rd(cpu=95), 420) == []  # re-breach inside cooldown
    assert e._state["cpu_high"].active
    # cleared, then breach well after cooldown
    e.evaluate(rd(cpu=50), 500)
    e.evaluate(rd(cpu=95), 2000)
    assert keys(e.evaluate(rd(cpu=95), 2120)) == ["cpu_high"]


def test_ram_threshold():
    e = ev(ram_sustain_s=0)
    assert keys(e.evaluate(rd(ram=91), 0)) == ["ram_high"]


def test_disk_free_low_immediate_and_clear():
    e = ev()
    assert keys(e.evaluate(rd(disk_used=95), 0)) == ["disk_low"]
    assert e.evaluate(rd(disk_used=89), 10) == []  # 11% free: inside hysteresis band
    assert e._state["disk_low"].active
    e.evaluate(rd(disk_used=80), 20)
    assert not e._state["disk_low"].active


def test_gpu_temp_and_missing_gpu():
    e = ev(gpu_sustain_s=0)
    assert keys(e.evaluate(rd(gpu_temp=90), 0)) == ["gpu_hot"]
    e2 = ev(gpu_sustain_s=0)
    assert e2.evaluate(rd(gpu_temp=None), 0) == []


def test_battery_only_when_unplugged():
    e = ev()
    assert e.evaluate(rd(batt=10, plugged=True), 0) == []
    assert keys(e.evaluate(rd(batt=10, plugged=False), 1)) == ["battery_low"]
    e2 = ev()
    assert e2.evaluate(rd(batt=10, plugged=None), 0) == []  # unknown power state
    assert e2.evaluate(rd(batt=None, plugged=None), 0) == []  # desktop


def test_battery_clears_on_plug_in():
    e = ev()
    e.evaluate(rd(batt=10, plugged=False), 0)
    e.evaluate(rd(batt=10, plugged=True), 5)
    assert not e._state["battery_low"].active


def test_ollama_down_sustained_critical_and_recovery():
    e = ev()
    assert e.evaluate(rd(ollama_up=False, models=()), 0) == []
    sigs = e.evaluate(rd(ollama_up=False, models=()), 25)
    assert keys(sigs) == ["ollama_down"] and sigs[0]["severity"] == "critical"
    assert keys(e.evaluate(rd(), 60)) == ["ollama_down.recovered"]


def test_model_unloaded_only_when_ollama_up():
    e = ev()
    assert keys(e.evaluate(rd(models=()), 0)) == ["model_unloaded"]
    e2 = ev(ollama_down_sustain_s=999)
    assert e2.evaluate(rd(ollama_up=False, models=()), 0) == []


def test_model_loaded_no_signal_and_latest_tag_normalized():
    e = SignalEvaluator(Thresholds(), lambda: "agent")
    assert e.evaluate(rd(models=("agent:latest",)), 0) == []


def test_no_expected_model_disables_rule():
    e = SignalEvaluator(Thresholds(), lambda: None)
    assert e.evaluate(rd(models=()), 0) == []


def test_empty_system_reading_is_ignored():
    e = ev()
    assert e.evaluate({"system": {}, "ollama": None}, 0) == []
    assert e.evaluate({}, 1) == []


def test_malformed_values_do_not_crash():
    e = ev()
    bad = {"system": {"cpu_percent": "lots", "ram_percent": None, "gpu": "x"}, "ollama": "weird"}
    assert e.evaluate(bad, 0) == []


# ---- sensor (I/O layer with fake read + publish)

class Clk:
    t = 0.0

    def __call__(self):
        return self.t


@pytest.mark.asyncio
async def test_sensor_publishes_to_signals_topic_sync_and_async():
    sync_got, async_got = [], []

    async def reader():
        return rd(disk_used=97)

    s = SystemSensor(lambda t, p: sync_got.append((t, p)), read_fn=reader, expected_model="agent:8b",
                     clock=Clk())
    await s.poll_once()
    assert sync_got[0][0] == "signals" and sync_got[0][1]["key"] == "disk_low"

    async def apub(t, p):
        async_got.append((t, p))

    s2 = SystemSensor(apub, read_fn=reader, clock=Clk())
    await s2.poll_once()
    assert async_got[0][1]["key"] == "disk_low"


@pytest.mark.asyncio
async def test_sensor_dedupes_across_polls():
    got = []

    async def reader():
        return rd(disk_used=97)

    s = SystemSensor(lambda t, p: got.append(p), read_fn=reader, clock=Clk())
    for _ in range(5):
        await s.poll_once()
    assert len(got) == 1


@pytest.mark.asyncio
async def test_sensor_survives_reader_and_publish_errors():
    async def bad_reader():
        raise RuntimeError("boom")

    s = SystemSensor(lambda t, p: None, read_fn=bad_reader)
    assert await s.poll_once() == []

    async def reader():
        return rd(disk_used=97)

    def bad_pub(t, p):
        raise RuntimeError("bus down")

    s2 = SystemSensor(bad_pub, read_fn=reader)
    assert len(await s2.poll_once()) == 1


@pytest.mark.asyncio
async def test_sensor_run_loop_stops():
    import asyncio

    n = 0

    async def reader():
        nonlocal n
        n += 1
        return rd()

    s = SystemSensor(lambda t, p: None, interval=0.01, read_fn=reader)
    task = asyncio.create_task(s.run())
    await asyncio.sleep(0.05)
    s.stop()
    await asyncio.wait_for(task, 1)
    assert n >= 2


@pytest.mark.asyncio
async def test_read_ollama_unreachable():
    from hub.proactive.sensors.system import read_ollama

    out = await read_ollama("http://127.0.0.1:1", timeout=0.5)
    assert out["up"] is False and out["models"] == []
