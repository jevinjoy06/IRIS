"""R3-01a: pre-connected voice link + "never silent after wake". Fakes only: no mic, model, GPU or network.

Time is virtual: ``run`` drives a selector loop whose clock jumps to the next timer, so a
1.2 s ack timeout or a 15 s heartbeat costs nothing. Fault schedules are seeded ``random``
(hypothesis is not a project dependency).
"""
import asyncio
import json
import random

import numpy as np
import pytest

from voice.link import (
    ACK_TIMEOUT_LINE,
    LINK_DOWN_LINE,
    DraftInbox,
    LinkState,
    VoiceLink,
)
from voice.pipeline import Pipeline, PipelineState

INF = float("inf")


class VirtualLoop(asyncio.SelectorEventLoop):
    """Event loop whose clock advances to the next scheduled timer instead of sleeping."""

    def __init__(self):
        super().__init__()
        self._vt = 0.0
        real_select = self._selector.select

        def select(timeout=None):
            if timeout:
                self._vt += timeout
            return real_select(0)

        self._selector.select = select

    def time(self):
        return self._vt


def run(coro_fn):
    loop = VirtualLoop()
    try:
        return loop.run_until_complete(coro_fn())
    finally:
        loop.close()


class FakeWS:
    def __init__(self, server):
        self.server = server
        self.sent = []
        self.closed = False
        self.inbox = asyncio.Queue()

    async def send(self, raw):
        if self.closed:
            raise ConnectionError("closed")
        msg = json.loads(raw)
        self.sent.append(msg)
        s = self.server
        if msg.get("type") == "auth" and s.auth_fail:
            self.closed = True
            return
        if msg.get("type") == "message" and s.ack_delay is not None:
            asyncio.get_running_loop().call_later(
                s.ack_delay, self.inbox.put_nowait, json.dumps(s.ack_frame))
        if msg.get("type") == "message" and s.early_token:
            self.inbox.put_nowait(json.dumps({"type": "token", "text": "hi"}))

    async def recv(self):
        if self.closed:
            raise ConnectionError("closed")
        return await self.inbox.get()

    def __aiter__(self):
        return self

    async def __anext__(self):
        return await self.recv()

    async def ping(self):
        if self.closed:
            raise ConnectionError("closed")
        fut = asyncio.get_running_loop().create_future()
        if not self.server.drop_pongs:
            fut.set_result(0.0)
        return fut

    async def close(self):
        self.closed = True


class FakeServer:
    def __init__(self, **kw):
        self.connect_delay = 0.0
        self.refuse = False
        self.auth_fail = False
        self.drop_pongs = False
        self.ack_delay = 0.1
        self.early_token = False
        self.ack_frame = {"type": "voice_ack", "eta_class": "instant", "model_resident": True}
        self.attempts = []
        self.sockets = []
        self.__dict__.update(kw)

    async def connect(self, url):
        self.attempts.append(asyncio.get_running_loop().time())
        if self.connect_delay:
            await asyncio.sleep(self.connect_delay)
        if self.refuse:
            raise ConnectionRefusedError("refused")
        ws = FakeWS(self)
        self.sockets.append(ws)
        return ws


def make_link(server, tmp_path, **kw):
    kw.setdefault("rng", random.Random(1))
    kw.setdefault("drafts", DraftInbox(tmp_path / "drafts.jsonl"))
    kw.setdefault("ack_required", True)
    return VoiceLink("ws://fake/ws", connect=server.connect, token="tok", **kw)


# ----------------------------------------------------------------- lifecycle
def test_link_connects_while_sleeping_and_authenticates(tmp_path):
    srv = FakeServer()

    async def go():
        link = make_link(srv, tmp_path)
        assert link.state is LinkState.DOWN
        await link.start()
        await asyncio.sleep(1)
        assert link.state is LinkState.UP
        assert srv.sockets[0].sent[0] == {"type": "auth", "token": "tok"}
        await link.stop()
        assert link.state is LinkState.DOWN

    run(go)


def test_idle_and_attach_frames_are_sent_when_configured(tmp_path):
    srv = FakeServer()

    async def go():
        link = make_link(srv, tmp_path, idle_frame={"type": "hello", "role": "voice_idle"},
                         attach_frame={"type": "hello", "role": "voice"})
        await link.start()
        await asyncio.sleep(1)
        await link.attach()
        await link.release()
        await link.stop()
        roles = [m["role"] for m in srv.sockets[0].sent if m.get("type") == "hello"]
        assert roles == ["voice_idle", "voice", "voice_idle"]

    run(go)


def test_heartbeat_every_15s_and_dead_peer_triggers_reconnect(tmp_path):
    srv = FakeServer()
    pings = []

    async def go():
        link = make_link(srv, tmp_path)
        await link.start()
        await asyncio.sleep(1)
        ws = srv.sockets[0]
        orig = ws.ping

        async def counted():
            pings.append(asyncio.get_running_loop().time())
            return await orig()

        ws.ping = counted
        await asyncio.sleep(46)
        assert len(pings) == 3 and 14.9 < pings[1] - pings[0] < 15.1
        srv.drop_pongs = True  # peer goes silent
        await asyncio.sleep(60)
        assert len(srv.sockets) >= 2  # noticed and reconnected
        await link.stop()

    run(go)


def test_reconnect_backoff_is_jittered_capped_and_not_a_storm(tmp_path):
    srv = FakeServer(refuse=True)

    async def go():
        link = make_link(srv, tmp_path, backoff_base_s=0.5, backoff_cap_s=8.0)
        await link.start()
        await asyncio.sleep(120)
        await link.stop()
        gaps = [b - a for a, b in zip(srv.attempts, srv.attempts[1:])]
        assert len(srv.attempts) < 40  # not a storm
        assert max(gaps) <= 8.0 + 0.01 and gaps[-1] >= 4.0  # capped, grown into the cap's jitter band
        assert gaps[4] > gaps[0]  # grows
        assert link.state is LinkState.DOWN

    run(go)


def test_two_links_with_different_seeds_do_not_retry_in_lockstep(tmp_path):
    a, b = FakeServer(refuse=True), FakeServer(refuse=True)

    async def go():
        for srv, seed in ((a, 1), (b, 2)):
            await make_link(srv, tmp_path, rng=random.Random(seed)).start()
        await asyncio.sleep(30)

    run(go)
    assert a.attempts[:4] != b.attempts[:4]


def test_auth_failure_is_down_and_retries_with_backoff(tmp_path):
    srv = FakeServer(auth_fail=True)

    async def go():
        link = make_link(srv, tmp_path)
        await link.start()
        await asyncio.sleep(30)
        assert link.state is LinkState.DOWN
        assert 2 <= len(srv.attempts) < 15
        await link.stop()

    run(go)


# ------------------------------------------------------------------ outcomes
def test_ack_within_300ms_gives_working_earcon_no_speech(tmp_path):
    srv = FakeServer(ack_delay=0.25)

    async def go():
        link = make_link(srv, tmp_path)
        await link.start()
        await asyncio.sleep(1)
        out = await link.submit("what time is it")
        assert out.kind == "ack" and out.earcon == "working" and out.speech is None
        assert 0.24 < out.elapsed < 0.4 and out.ws is srv.sockets[0]
        sent = srv.sockets[0].sent[-1]
        assert sent == {"type": "message", "text": "what time is it", "origin": "voice"}

    run(go)


def test_swap_ack_says_give_me_about_n_seconds(tmp_path):
    srv = FakeServer(ack_frame={"type": "voice_ack", "eta_class": "swap", "model_resident": False, "eta_s": 14})

    async def go():
        link = make_link(srv, tmp_path)
        await link.start()
        await asyncio.sleep(1)
        out = await link.submit("hello")
        assert out.kind == "ack" and out.eta_class == "swap"
        assert out.speech == "Give me about 14 seconds."

    run(go)


def test_no_ack_in_1_2s_is_error_earcon_plus_local_line(tmp_path):
    srv = FakeServer(ack_delay=None)

    async def go():
        link = make_link(srv, tmp_path)
        await link.start()
        await asyncio.sleep(1)
        out = await link.submit("hello")
        assert out.kind == "ack_timeout" and out.earcon == "error" and out.speech == ACK_TIMEOUT_LINE
        assert 1.19 < out.elapsed < 1.25

    run(go)


def test_frames_before_the_ack_are_kept_for_the_pipeline(tmp_path):
    srv = FakeServer(early_token=True, ack_delay=0.2)

    async def go():
        link = make_link(srv, tmp_path)
        await link.start()
        await asyncio.sleep(1)
        out = await link.submit("hello")
        assert out.kind == "ack" and [json.loads(r)["type"] for r in out.early] == ["token"]

    run(go)


def test_link_down_speaks_local_line_and_keeps_a_note_never_an_action(tmp_path):
    srv = FakeServer(refuse=True)

    async def go():
        link = make_link(srv, tmp_path)
        out = await link.submit("remind me to call mum")
        assert out.kind == "link_down" and out.earcon == "error" and out.speech == LINK_DOWN_LINE
        assert LINK_DOWN_LINE == "I can't reach the desktop. I'll keep that as a note."
        assert out.elapsed <= 1.2 + 1e-6

    run(go)
    rows = [json.loads(x) for x in (tmp_path / "drafts.jsonl").read_text().splitlines()]
    assert rows[0]["text"] == "remind me to call mum" and rows[0]["replay"] is False


def test_hung_connect_does_not_hold_the_wake_past_the_deadline(tmp_path):
    srv = FakeServer(connect_delay=60.0)

    async def go():
        link = make_link(srv, tmp_path)
        out = await link.submit("hello")
        assert out.kind == "link_down" and out.elapsed <= 1.2 + 1e-6

    run(go)


def test_unwritable_draft_store_still_yields_audible_outcome(tmp_path):
    srv = FakeServer(refuse=True)
    bad = DraftInbox(tmp_path)  # a directory: open() fails

    async def go():
        out = await make_link(srv, tmp_path, drafts=bad).submit("x")
        assert out.speech == LINK_DOWN_LINE

    run(go)


def _schedule(rng):
    return dict(
        connect_delay=rng.choice([0.0, 0.05, 0.9, 2.0, 7.0, 30.0]),
        refuse=rng.random() < 0.25,
        auth_fail=rng.random() < 0.2,
        drop_pongs=rng.random() < 0.2,
        ack_delay=rng.choice([0.0, 0.1, 0.3, 1.0, 1.19, 1.3, 5.0, None]),
        ack_frame=rng.choice([
            {"type": "voice_ack", "eta_class": "instant", "model_resident": True},
            {"type": "voice_ack", "eta_class": "tool", "model_resident": True},
            {"type": "voice_ack", "eta_class": "swap", "model_resident": False, "eta_s": 9},
            {"type": "voice_ack", "eta_class": "swap", "model_resident": False},
        ]),
        early_token=rng.random() < 0.3,
    )


@pytest.mark.parametrize("chunk", range(4))
def test_invariant_every_wake_has_an_audible_outcome_within_1_5s(tmp_path, chunk):
    """200 seeded fault schedules (50 per chunk): delay/drop/refuse/auth-fail, wake at a random time."""
    for i in range(50):
        seed = chunk * 50 + i
        rng = random.Random(seed)
        kw = _schedule(rng)
        wake_at = rng.choice([0.0, 0.5, 3.0, 16.0, 40.0, 100.0])
        mid_drop = rng.random() < 0.3
        srv = FakeServer(**kw)

        async def go():
            link = make_link(srv, tmp_path, rng=random.Random(seed))
            await link.start()
            await asyncio.sleep(wake_at)
            if mid_drop and srv.sockets:
                srv.sockets[-1].closed = True
            loop = asyncio.get_running_loop()
            t0 = loop.time()
            out = await link.submit("hello iris")
            t1 = loop.time()
            await link.stop()
            return out, t1 - t0

        out, took = run(go)
        assert out.audible, f"seed {seed}: silent outcome {out.kind}"
        assert took <= 1.5, f"seed {seed}: {took:.2f}s ({out.kind})"
        assert out.kind in ("ack", "ack_timeout", "link_down", "link_lost"), seed
        if out.kind != "ack":
            assert out.earcon == "error"  # a failure always carries the error earcon


# ------------------------------------------------------------------ pipeline
class RecTTS:
    def __init__(self):
        self.said = []

    def speak(self, text):
        self.said.append(text)

    def wait_idle(self, timeout=None):
        return True


class Stream:
    read_available = 0

    def read(self, n):
        return b"\x00" * (n * 2), False


def _pipeline(tmp_path, **cfg):
    played = []
    cfg.setdefault("earcon_player", lambda samples, rate: played.append(len(samples)))
    cfg["draft_path"] = str(tmp_path / "pd.jsonl")
    return Pipeline(cfg), played


def _fake_session(p, texts):
    """Scripted transcripts through the real _active_session; the virtual clock is ``p.clock``."""
    state = {"t": 1000.0, "i": 0}
    p.clock = lambda: state["t"]

    def rec(stream, vad):
        state["t"] += 5.0
        if state["i"] >= len(texts):
            return None
        return np.zeros(16000, dtype=np.float32)

    class T:
        def transcribe(self, audio):
            t = texts[state["i"]]
            state["i"] += 1
            return t

    p._record_utterance = rec
    return T()


def test_timeout_to_sleep_plays_earcon_not_speech(tmp_path):
    p, played = _pipeline(tmp_path)
    tts = RecTTS()
    link = make_link(FakeServer(), tmp_path)
    p.link = link
    tr = _fake_session(p, [])

    async def go():
        await link.start()
        return await p._active_session(Stream(), None, tr, tts)

    assert run(go) is PipelineState.SLEEPING
    assert tts.said == [] and len(played) >= 1  # earcon, no spoken line


def test_timeout_without_a_speaker_keeps_the_spoken_line(tmp_path):
    p = Pipeline({"hub_url": "ws://127.0.0.1:1/ws", "draft_path": str(tmp_path / "d")})
    tts = RecTTS()
    p.link = make_link(FakeServer(), tmp_path)
    tr = _fake_session(p, [])

    async def go():
        return await p._active_session(Stream(), None, tr, tts)

    run(go)
    assert tts.said == ["Okay, going back to sleep"]  # never silent when no earcon player exists


def test_link_down_at_wake_speaks_local_line_and_keeps_session_for_one_followup(tmp_path):
    p, played = _pipeline(tmp_path)
    tts = RecTTS()
    p.link = make_link(FakeServer(refuse=True), tmp_path)
    tr = _fake_session(p, ["first thing", "second thing", "third thing"])

    async def go():
        return await p._active_session(Stream(), None, tr, tts)

    assert run(go) is PipelineState.SLEEPING
    assert tts.said == [LINK_DOWN_LINE, LINK_DOWN_LINE]  # first + one follow-up, then asleep
    notes = [json.loads(x)["text"] for x in (tmp_path / "drafts.jsonl").read_text().splitlines()]
    assert notes == ["first thing", "second thing"]


def _reply_after_message(ws, frames_for_turn):
    """Make the fake hub stream ``frames_for_turn(n)`` after the n-th voice message."""
    orig = ws.send
    turns = []

    async def send(raw):
        await orig(raw)
        if json.loads(raw).get("type") == "message":
            turns.append(1)
            for f in frames_for_turn(len(turns)):
                ws.inbox.put_nowait(json.dumps(f))

    ws.send = send
    return turns


def test_pipeline_ack_then_reply_is_spoken_over_the_prelinked_socket(tmp_path):
    p, played = _pipeline(tmp_path)
    tts = RecTTS()
    srv = FakeServer(ack_delay=0.1)
    link = make_link(srv, tmp_path)
    p.link = link
    tr = _fake_session(p, ["hello"])

    async def go():
        await link.start()
        await asyncio.sleep(1)
        _reply_after_message(srv.sockets[0], lambda n: [{"type": "token", "text": "Hi there."}, {"type": "done"}])
        return await p._active_session(Stream(), None, tr, tts)

    run(go)
    assert tts.said == ["Hi there."] and len(srv.sockets) == 1  # no per-wake connect
    assert played  # 'working' earcon from the ack


def test_hub_error_mid_turn_keeps_the_session_open_for_one_followup(tmp_path):
    p, played = _pipeline(tmp_path)
    tts = RecTTS()
    srv = FakeServer(ack_delay=0.05)
    link = make_link(srv, tmp_path)
    p.link = link
    tr = _fake_session(p, ["one", "two"])
    holder = {}

    async def go():
        await link.start()
        await asyncio.sleep(1)
        holder["turns"] = _reply_after_message(
            srv.sockets[0],
            lambda n: [{"type": "error", "text": "boom"}] if n == 1
            else [{"type": "token", "text": "ok"}, {"type": "done"}])
        return await p._active_session(Stream(), None, tr, tts)

    run(go)
    assert len(holder["turns"]) == 2 and tts.said[-1] == "ok"  # second utterance still reached the hub


def test_socket_that_dies_without_done_is_not_silent(tmp_path):
    p, played = _pipeline(tmp_path)
    tts = RecTTS()
    srv = FakeServer(ack_delay=0.05)
    link = make_link(srv, tmp_path)
    p.link = link
    tr = _fake_session(p, ["one"])

    async def go():
        await link.start()
        await asyncio.sleep(1)
        ws = srv.sockets[0]

        async def dying_recv():
            raise ConnectionError("gone")

        orig = ws.recv
        calls = {"n": 0}

        async def recv():
            calls["n"] += 1
            return await (orig() if calls["n"] == 1 else dying_recv())

        ws.recv = recv
        return await p._active_session(Stream(), None, tr, tts)

    run(go)
    assert len(played) >= 2  # 'working' (ack) plus the 'error' earcon


# ----------------------------------------------------------- C6: defaults flipped on (R3-01b)
def test_link_defaults_require_ack_and_send_roles(tmp_path):
    p = Pipeline({"voice_link": True, "draft_path": str(tmp_path / "d.jsonl")})
    link = p._make_link()
    assert link.ack_required is True
    assert link.idle_frame == {"type": "hello", "role": "voice_idle"}
    assert link.attach_frame == {"type": "hello", "role": "voice"}


def test_link_escape_hatch_restores_old_behaviour(tmp_path):
    p = Pipeline({"voice_ack_required": False, "voice_roles": False,
                  "draft_path": str(tmp_path / "d.jsonl")})
    link = p._make_link()
    assert link.ack_required is False and link.idle_frame is None and link.attach_frame is None
