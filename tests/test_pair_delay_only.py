"""QA-LIVE-01: pairing codes are only ever DELAYED. The gate (routes.guess_slot) serialises one peer's guesses, waits out the
peer's delay BEFORE evaluating the next one (so a parallel flood or a dropped connection gains nothing), never evaluates
more than GUESS_MAX_WAITERS queued attempts and never refuses a correct code."""
import asyncio

import pytest

from hub.oauth import routes, service
from hub.oauth.service import OAuthError


@pytest.fixture
def clock(monkeypatch):
    t = [5000.0]
    monkeypatch.setattr(service.store, "now", lambda: t[0])
    slept = []

    async def sleep(d):
        slept.append(round(d, 3))
        t[0] += d
    monkeypatch.setattr(routes, "_storm_sleep", sleep)
    return t, slept


def _attempt(peer, wrong):
    async def run():
        async with routes.guess_slot(peer):
            if wrong:
                service.note_peer_failure(peer)
            else:
                service.reset_peer(peer)
    return run()


def test_delays_double_to_the_cap_and_a_right_code_waits_at_worst_the_cap(clock):
    t, slept = clock

    async def main():
        for _ in range(14):
            await _attempt("100.64.0.9", True)
        await _attempt("100.64.0.9", False)            # the right code after 14 wrong ones: evaluated after <= 30 s
    asyncio.run(main())
    assert slept[:5] == [0.2, 0.4, 0.8, 1.6, 3.2]       # the delay each NEXT guess waits (the first guess waits for nothing)
    assert max(slept) == 30.0 == service.GUESS_DELAY_CAP
    assert slept[-1] == 30.0
    assert service.guess_delay("100.64.0.9") == 0.0       # the right code reset the peer


def test_a_fresh_peer_and_a_loopback_peer_are_never_slowed_beyond_the_rules(clock):
    t, slept = clock

    async def main():
        for _ in range(30):
            await _attempt("127.0.0.1", True)
        await _attempt("203.0.113.5", False)           # an unrelated peer: no wait at all
        await _attempt("127.0.0.1", False)
    asyncio.run(main())
    assert max(slept) <= service.LOOPBACK_DELAY <= 1.0
    assert 30.0 not in slept


def test_parallel_flood_is_serialised_and_only_the_overflow_is_told_to_retry_unevaluated(clock):
    t, slept = clock
    evaluated = []
    total = service.GUESS_MAX_WAITERS + 6

    async def attempt(i):
        try:
            async with routes.guess_slot("198.51.100.7"):
                evaluated.append(i)
                service.note_peer_failure("198.51.100.7")
                await asyncio.sleep(0)
        except OAuthError as e:
            return e
        return None

    async def main():
        return await asyncio.gather(*[attempt(i) for i in range(total)])
    out = asyncio.run(main())
    refused = [e for e in out if e is not None]
    assert len(evaluated) == service.GUESS_MAX_WAITERS and len(refused) == 6
    assert evaluated == list(range(service.GUESS_MAX_WAITERS))       # in arrival order
    assert all(e.status == 429 and e.error == "slow_down" and e.body()["retry_after"] >= 1 for e in refused)
    assert len(slept) == service.GUESS_MAX_WAITERS - 1       # each later guess waited out the previous one's delay
    # afterwards the peer's state is clean again: the right code is evaluated (no lockout, no stuck waiter)
    asyncio.run(_attempt("198.51.100.7", False))
    assert service.guess_state("198.51.100.7").waiters == 0


def test_a_cancelled_waiter_does_not_free_its_delay(clock):
    t, slept = clock

    async def main():
        await _attempt("192.0.2.44", True)
        task = asyncio.create_task(_attempt("192.0.2.44", True))
        await asyncio.sleep(0)
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        await _attempt("192.0.2.44", True)
    asyncio.run(main())
    assert service.guess_state("192.0.2.44").waiters == 0
    assert all(d > 0 for d in slept)


def test_state_is_bounded_under_a_spray(clock):
    t, _ = clock
    service.reset_state()
    for i in range(service.MAX_PEERS + 500):
        service.note_peer_failure(f"10.{i // 62500}.{(i // 250) % 250}.{i % 250 + 1}")
    assert len(service._guess) <= service.MAX_PEERS
