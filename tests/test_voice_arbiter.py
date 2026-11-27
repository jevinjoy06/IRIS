"""NF-16 hub arbiter: of several wake claims inside the window exactly one device is granted."""
import asyncio

import pytest

from hub.voice_arbiter import Arbiter, parse_claim


def _c(device, score=0.8, rms=-30.0, age=999.0):
    return {"device": device, "score": score, "rms_dbfs": rms, "last_input_age_s": age}


async def _run(arb, claims, delays=None):
    delays = delays or [0] * len(claims)

    async def one(c, d):
        await asyncio.sleep(d)
        return await arb.claim(c)

    return await asyncio.gather(*(one(c, d) for c, d in zip(claims, delays)))


def run(coro):
    return asyncio.run(coro)


def test_single_claim_wins_after_window():
    assert run(_run(Arbiter(window_s=0.05), [_c("laptop")])) == [True]


def test_two_claims_exactly_one_granted_highest_score():
    res = run(_run(Arbiter(window_s=0.05), [_c("laptop", score=0.6), _c("desktop", score=0.9)]))
    assert res == [False, True]


def test_three_claims_one_winner():
    res = run(_run(Arbiter(window_s=0.05), [_c("a", 0.7), _c("b", 0.7, rms=-20), _c("c", 0.5)]))
    assert sum(res) == 1 and res[1] is True


def test_recent_input_bonus_breaks_close_call():
    res = run(_run(Arbiter(window_s=0.05), [_c("laptop", 0.8, age=1.0), _c("desktop", 0.82, age=900)]))
    assert res == [True, False]


def test_late_claim_is_denied_not_a_second_winner():
    res = run(_run(Arbiter(window_s=0.05), [_c("laptop", 0.9), _c("desktop", 0.99)], delays=[0, 0.08]))
    assert res == [True, False]


def test_same_device_reclaim_replaces():
    res = run(_run(Arbiter(window_s=0.05), [_c("laptop", 0.5), _c("laptop", 0.9)]))
    assert sum(res) == 1


def test_new_wake_after_grace_is_a_new_group():
    async def go():
        arb = Arbiter(window_s=0.03, grace_s=0.05)
        a = await arb.claim(_c("laptop"))
        await asyncio.sleep(0.15)
        b = await arb.claim(_c("desktop"))
        return a, b

    assert run(go()) == (True, True)


def test_parse_claim_validates():
    assert parse_claim({"device": "x", "score": 0.7, "rms_dbfs": -20, "last_input_age_s": 3}) is not None
    assert parse_claim({"device": "", "score": 0.7}) is None
    assert parse_claim({"device": "x", "score": "hi"}) is None
    assert parse_claim({"device": "x", "score": float("nan")}) is None
    assert parse_claim({"device": "x", "score": True}) is None
    c = parse_claim({"device": "x", "score": 0.7})
    assert c["rms_dbfs"] == -90.0 and c["last_input_age_s"] >= 3600
