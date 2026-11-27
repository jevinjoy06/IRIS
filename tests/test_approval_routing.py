"""R3-02a: approval routing to the freshest-input device + deadline extension (fake clock)."""
import asyncio

import pytest

from hub import pending_confirmations as pc


def test_freshest_physical_input_device_chosen():
    assert pc.pick_target({"desk": 5, "laptop": 30}, origin="phone") == "desk"


def test_stale_or_missing_input_falls_back_to_origin():
    assert pc.pick_target({"desk": 400, "laptop": 61}, origin="phone") == "phone"
    assert pc.pick_target({}, origin="phone") == "phone"


def test_origin_wins_a_tie_and_bad_values_ignored():
    assert pc.pick_target({"desk": 5, "phone": 5}, origin="phone") == "phone"
    assert pc.pick_target({"desk": "x", "pc": -1, "d2": None, "d3": True}, origin="o") == "o"


def test_idle_seconds_adds_age_of_report():
    assert pc.idle_seconds({"idle_s": 10, "updated_at": 100.0}, now=130.0) == 40.0
    assert pc.idle_seconds({}, now=1.0) is None
    assert pc.idle_seconds(None, now=1.0) is None


@pytest.mark.asyncio
async def test_resolves_exactly_once():
    pc.create("r1")
    pc.register("r1", origin="phone", target="desk")
    assert pc.resolve("r1", True, source="desk") is True
    assert pc.resolve("r1", False, source="phone") is False  # already resolved


@pytest.mark.asyncio
async def test_only_target_or_origin_may_answer():
    fut = pc.create("r2")
    pc.register("r2", origin="phone", target="desk")
    assert pc.resolve("r2", True, source="evil") is False
    assert pc.resolve("r2", True, source="") is False       # unbound/voice socket
    assert pc.resolve("r2", True, source=None) is False      # registered requests need a source
    assert not fut.done()
    assert pc.resolve("r2", True, source="phone") is True    # originating device still allowed
    assert await fut is True


@pytest.mark.asyncio
async def test_voice_can_never_approve():
    fut = pc.create("r3")
    pc.register("r3", origin="phone", target="desk")
    assert pc.resolve("r3", True, source="voice") is False
    assert pc.resolve("r3", True, source="desk", via="voice") is False
    assert not fut.done()
    pc.discard("r3")


@pytest.mark.asyncio
async def test_unregistered_request_keeps_legacy_resolve():
    pc.create("r4")
    assert pc.resolve("r4", True) is True


@pytest.mark.asyncio
async def test_discard_clears_registration():
    pc.create("r5")
    pc.register("r5", origin="a", target="b")
    pc.discard("r5")
    assert pc.allowed_sources("r5") is None


class FakeClock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t


def _waiter(clock):
    async def wait(fut, tick):
        clock.t += tick
        await asyncio.sleep(0)
    return wait


@pytest.mark.asyncio
async def test_deadline_extends_while_nobody_is_here():
    clock = FakeClock()
    fut = asyncio.get_running_loop().create_future()
    with pytest.raises(asyncio.TimeoutError):
        await pc.wait_for_decision(fut, base=90, extended=600, nobody_here=lambda: True,
                                   clock=clock, tick=10, waiter=_waiter(clock))
    assert clock.t >= 600  # waited, did not fail at 90 s


@pytest.mark.asyncio
async def test_deadline_not_extended_when_someone_is_present():
    clock = FakeClock()
    fut = asyncio.get_running_loop().create_future()
    with pytest.raises(asyncio.TimeoutError):
        await pc.wait_for_decision(fut, base=90, extended=600, nobody_here=lambda: False,
                                   clock=clock, tick=10, waiter=_waiter(clock))
    assert 90 <= clock.t < 100


@pytest.mark.asyncio
async def test_answer_during_extension_wins():
    clock = FakeClock()
    fut = asyncio.get_running_loop().create_future()

    async def wait(f, tick):
        clock.t += tick
        if clock.t >= 250 and not f.done():
            f.set_result(True)
        await asyncio.sleep(0)

    got = await pc.wait_for_decision(fut, base=90, extended=600, nobody_here=lambda: True,
                                     clock=clock, tick=10, waiter=wait)
    assert got is True and 250 <= clock.t < 260


@pytest.mark.asyncio
async def test_extension_ends_when_input_returns_without_an_answer():
    clock = FakeClock()
    fut = asyncio.get_running_loop().create_future()
    with pytest.raises(asyncio.TimeoutError):
        await pc.wait_for_decision(fut, base=90, extended=600,
                                   nobody_here=lambda: clock.t < 300,
                                   clock=clock, tick=10, waiter=_waiter(clock))
    assert 300 <= clock.t < 320


class _WS:
    def __init__(self):
        self.sent = []

    async def send_json(self, m):
        self.sent.append(m)


@pytest.mark.asyncio
async def test_server_routes_to_freshest_device_and_binds_answerers(monkeypatch):
    from hub import devices, server
    devices.reset_for_tests()
    phone, desk, evil = _WS(), _WS(), _WS()
    devices.register_chat("phone", "Phone", phone)
    devices.register_chat("desk", "Desk", desk)
    devices.register_chat("evil", "Evil", evil)
    now = __import__("time").time()
    server.proactive_engine.context_store.update("desk", {"process": "code.exe", "idle_s": 3})
    server.proactive_engine.context_store.update("evil", {"process": "x.exe", "idle_s": 500})
    pc.create("rq")
    await server._route_confirmation(phone, {"type": "confirm_required", "request_id": "rq"})
    assert desk.sent and desk.sent[0]["approver_device"] == "desk" and phone.sent and not evil.sent
    assert pc.resolve("rq", True, source="evil") is False
    assert pc.resolve("rq", True, source="desk") is True
    server.proactive_engine.context_store.remove("desk")
    server.proactive_engine.context_store.remove("evil")
    devices.reset_for_tests()


@pytest.mark.asyncio
async def test_server_nobody_here_when_all_idle():
    from hub import devices, server
    devices.reset_for_tests()
    devices.register_chat("desk", "Desk", _WS())
    server.proactive_engine.context_store.update("desk", {"process": "code.exe", "idle_s": 900})
    assert server._nobody_here() is True
    server.proactive_engine.context_store.update("desk", {"process": "code.exe", "idle_s": 2})
    assert server._nobody_here() is False
    server.proactive_engine.context_store.remove("desk")
    devices.reset_for_tests()


def test_session_binding_and_routing_both_enforced():
    """M1 (only the owning session answers) and C14 (a routed card is answered by its target/origin device)."""
    import asyncio

    from hub import pending_confirmations as pc

    async def go():
        # unrouted: the owner binding decides
        pc.create("m1", owner="sess-A")
        assert pc.resolve("m1", True, by="sess-B") is False
        assert pc.resolve("m1", True, by="sess-A") is True
        # routed: target/origin device answers even from a different socket/session; a stranger cannot
        pc.create("c14", owner="sess-A")
        pc.register("c14", origin="laptop", target="desktop")
        assert pc.resolve("c14", True, by="sess-B", source="stranger") is False
        assert pc.resolve("c14", True, by="sess-B") is False  # unregistered socket fails closed
        assert pc.resolve("c14", True, by="sess-B", source="desktop") is True

    asyncio.run(go())
