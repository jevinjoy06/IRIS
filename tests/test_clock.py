"""C01: the clock seam. RealClock passes through; a fake clock drives time-based modules."""
import asyncio
import time
from datetime import datetime, timedelta, timezone

import pytest

from hub import clock, events, scheduler
from hub.agent import taint
from hub.integrations import poller as poller_mod
from hub.proactive.sensors.system import SystemSensor, Thresholds


class FakeClock:
    """Minimal manual clock: time only moves when the test says so."""

    def __init__(self, start: datetime):
        self._t = start
        self._mono = 1000.0
        self.sleeps: list[float] = []

    def now(self): return self._t
    def local_now(self): return self._t.astimezone()
    def time(self): return self._t.timestamp()
    def monotonic(self): return self._mono

    def advance(self, s: float):
        self._t += timedelta(seconds=s)
        self._mono += s

    async def sleep(self, seconds: float):
        self.sleeps.append(seconds)
        self.advance(seconds)
        await asyncio.sleep(0)


T0 = datetime(2026, 11, 20, 15, 30, tzinfo=timezone.utc)


def test_real_clock_passthrough():
    c = clock.RealClock()
    assert abs(c.time() - time.time()) < 1
    assert c.now().tzinfo is not None and c.local_now().tzinfo is not None
    a = c.monotonic()
    assert c.monotonic() >= a
    assert clock.get() is not None


def test_use_restores_previous():
    prev = clock.get()
    fake = FakeClock(T0)
    with clock.use(fake):
        assert clock.get() is fake
    assert clock.get() is prev


@pytest.mark.asyncio
async def test_real_sleep_returns():
    await clock.RealClock().sleep(0)


def test_scheduler_claim_due_uses_clock(temp_db):
    fake = FakeClock(T0)
    with clock.use(fake):
        res = scheduler.add("ping", "in 10 minutes")
        assert res["ok"]
        assert scheduler.claim_due() == []
        fake.advance(601)
        due = scheduler.claim_due()
        assert [d["goal"] for d in due] == ["ping"]
        assert scheduler.claim_due() == []


def test_taint_expiry_follows_clock():
    taint.reset_for_tests()
    fake = FakeClock(T0)
    with clock.use(fake):
        taint.mark("s1", source=taint.PRIVATE)
        assert taint.consume_sources("s1")
        fake.advance(60 * 60)
        assert taint.consume_sources("s1") == set()
    taint.reset_for_tests()


def test_events_now_uses_clock():
    with clock.use(FakeClock(T0)):
        assert events._now() == T0.isoformat()


def test_poller_default_clock_is_hub_clock():
    with clock.use(FakeClock(T0)):
        assert poller_mod._utcnow() == T0


@pytest.mark.asyncio
async def test_poller_run_sleeps_on_clock(monkeypatch, tmp_path):
    fake = FakeClock(T0)
    polls = 0

    class Client:
        dir = tmp_path
        def is_configured(self): return True
        def is_authorized(self): return True
        def warn_once(self, *_): pass

    p = poller_mod.GooglePoller(Client(), lambda s: None, interval=180,
                                state_path=tmp_path / "poller_state.json")

    async def fake_poll():
        nonlocal polls
        polls += 1
        if polls >= 3:
            raise asyncio.CancelledError
        return []

    monkeypatch.setattr(p, "poll_once", fake_poll)
    with clock.use(fake):
        with pytest.raises(asyncio.CancelledError):
            await p.run()
    assert fake.sleeps == [180, 180]


@pytest.mark.asyncio
async def test_system_sensor_sustain_on_clock():
    fake = FakeClock(T0)
    out: list[dict] = []
    reading = {"system": {"cpu_percent": 99}, "ollama": {"up": True}}

    async def read():
        return reading

    with clock.use(fake):
        s = SystemSensor(lambda topic, sig: out.append(sig), thresholds=Thresholds(),
                         read_fn=read, expected_model=None)
        await s.poll_once()
        assert not any(x["key"] == "cpu_high" for x in out)  # not sustained yet
        fake.advance(130)
        await s.poll_once()
        assert any(x["key"] == "cpu_high" for x in out)


@pytest.mark.asyncio
async def test_scheduler_loop_runs_due_item_and_stops(temp_db):
    ran: list[str] = []

    async def run_fn(item):
        ran.append(item["goal"])

    scheduler.add("do it", "now")
    task = scheduler.start(run_fn)
    assert isinstance(task, asyncio.Task)
    for _ in range(50):
        if ran:
            break
        await asyncio.sleep(0.02)
    await scheduler.stop()
    assert ran == ["do it"]
