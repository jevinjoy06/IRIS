"""R3-01a: pre-connected voice link and the "never silent after wake" contract.

One authenticated hub WebSocket stays open while the pipeline sleeps (heartbeat, jittered
reconnect with a capped backoff). A wake reuses it, so the per-wake connect and auth cost
disappears. ``submit`` turns every wake into an *audible* outcome (an earcon and/or a local
canned line) within ``ack_timeout_s`` (1.2 s) even when the link is down, the connect hangs, or
the hub never answers. The link plays nothing itself: the pipeline plays ``Outcome.earcon`` and
speaks ``Outcome.speech`` through its own seams, so tests stay silent.

Everything time-related goes through asyncio (``asyncio.sleep`` / ``wait_for`` / loop time), so a
virtual-time loop drives it in tests.
"""
from __future__ import annotations

import asyncio
import json
import random
import time
from dataclasses import dataclass
from enum import Enum
from pathlib import Path

LINK_DOWN_LINE = "I can't reach the desktop. I'll keep that as a note."
ACK_TIMEOUT_LINE = "The desktop isn't answering."
SWAP_LINE = "Give me about {n} seconds."
SWAP_LINE_UNKNOWN = "Give me a moment."


class LinkState(Enum):
    UP = "up"
    CONNECTING = "connecting"
    DOWN = "down"


@dataclass
class Outcome:
    """What a wake turned into. ``audible`` is the silence invariant: it is never False."""

    kind: str  # sent | ack | ack_timeout | link_down | link_lost
    earcon: str | None = None
    speech: str | None = None
    elapsed: float = 0.0
    ws: object = None
    early: tuple = ()  # raw frames that arrived before the ack; the pipeline replays them
    eta_class: str | None = None
    model_resident: bool | None = None

    @property
    def audible(self) -> bool:
        return bool(self.earcon or self.speech)


class DraftInbox:
    """Client-side note store (JSONL). Rows are notes for the owner to review on reconnect and are
    never replayed as an action (``replay`` is always False). Never raises."""

    def __init__(self, path: str | Path | None = None) -> None:
        self.path = Path(path) if path else Path.home() / ".iris" / "voice_drafts.jsonl"

    def add(self, text: str, reason: str) -> bool:
        row = {"text": text, "ts": time.time(), "reason": reason, "replay": False}
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with open(self.path, "a", encoding="utf-8") as f:
                f.write(json.dumps(row) + "\n")
            return True
        except OSError as exc:
            print(f"[link] could not keep the note: {exc}")
            return False


async def _default_connect(url: str):
    import websockets  # type: ignore

    return await websockets.connect(url, ping_interval=None)


class VoiceLink:
    def __init__(
        self,
        url: str,
        *,
        connect=None,
        token: str = "",
        token_provider=None,
        heartbeat_s: float = 15.0,
        pong_timeout_s: float = 5.0,
        connect_timeout_s: float = 5.0,
        ack_timeout_s: float = 1.2,
        ack_required: bool = False,
        backoff_base_s: float = 0.5,
        backoff_cap_s: float = 30.0,
        rng: random.Random | None = None,
        drafts: DraftInbox | None = None,
        idle_frame: dict | None = None,
        attach_frame: dict | None = None,
    ) -> None:
        self.url = url
        self._connect = connect or _default_connect
        self.token = token
        self.token_provider = token_provider
        self.heartbeat_s = heartbeat_s
        self.pong_timeout_s = pong_timeout_s
        self.connect_timeout_s = connect_timeout_s
        self.ack_timeout_s = ack_timeout_s
        # Until the hub sends ``voice_ack`` (R3-01b / C6) waiting for it would turn every turn into an
        # error, so the pipeline leaves this off and a sent message counts as the outcome.
        self.ack_required = ack_required
        self.backoff_base_s = backoff_base_s
        self.backoff_cap_s = backoff_cap_s
        self.rng = rng or random.Random()
        self.drafts = drafts or DraftInbox()
        # Role frames (``voice_idle`` while asleep, ``voice`` once attached). The hub side lands with C6,
        # so both default to None (nothing sent).
        self.idle_frame = idle_frame
        self.attach_frame = attach_frame
        self.state = LinkState.DOWN
        self.ws = None
        self._attached = False
        self._task: asyncio.Task | None = None
        self._lock: asyncio.Lock | None = None
        self._down: asyncio.Event | None = None

    # ------------------------------------------------------------ lifecycle
    async def start(self) -> None:
        if self._task is not None and not self._task.done():
            return
        self._lock = asyncio.Lock()
        self._down = asyncio.Event()
        self._task = asyncio.get_running_loop().create_task(self._maintain())

    async def stop(self) -> None:
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            except Exception as exc:  # noqa: BLE001 - shutting down; nothing left to protect
                print(f"[link] stopped with error: {exc}")
        await self._drop()

    async def attach(self) -> None:
        """A wake owns the socket now: heartbeats pause (the session traffic proves life)."""
        self._attached = True
        await self._send_role(self.attach_frame)

    async def release(self) -> None:
        self._attached = False
        await self._send_role(self.idle_frame)

    async def _send_role(self, frame) -> None:
        if frame is None or self.ws is None:
            return
        try:
            await asyncio.wait_for(self.ws.send(json.dumps(frame)), self.pong_timeout_s)
        except Exception as exc:  # noqa: BLE001
            print(f"[link] role frame failed: {exc}")
            self.mark_down()

    def mark_down(self) -> None:
        """The pipeline saw the socket die: wake the maintainer so it reconnects."""
        self.state = LinkState.DOWN
        if self._down is not None:
            self._down.set()

    async def _drop(self) -> None:
        ws, self.ws = self.ws, None
        self.state = LinkState.DOWN
        if ws is not None:
            try:
                await asyncio.wait_for(ws.close(), 1.0)
            except Exception:  # noqa: BLE001, S110 - already dead; the reconnect makes a fresh socket
                pass

    async def _open(self) -> None:
        self.state = LinkState.CONNECTING
        ws = None
        try:
            ws = await asyncio.wait_for(self._connect(self.url), self.connect_timeout_s)
            token = (await self.token_provider()) if self.token_provider else self.token
            if token:
                await ws.send(json.dumps({"type": "auth", "token": token}))
            if self.idle_frame is not None:
                await ws.send(json.dumps(self.idle_frame))
            # Probe: a refused auth shows up as a dead socket here, not at the user's next wake.
            pong = await ws.ping()
            await asyncio.wait_for(pong, self.pong_timeout_s)
        except BaseException:
            self.state = LinkState.DOWN
            if ws is not None:
                try:
                    await asyncio.wait_for(ws.close(), 1.0)
                except Exception:  # noqa: BLE001, S110
                    pass
            raise
        self.ws = ws
        self.state = LinkState.UP
        if self._down is not None:
            self._down.clear()

    async def _ensure(self) -> None:
        lock = self._lock or asyncio.Lock()
        async with lock:
            if self.state is not LinkState.UP or self.ws is None:
                await self._open()

    def _backoff(self, attempt: int) -> float:
        ceiling = min(self.backoff_cap_s, self.backoff_base_s * (2 ** attempt))
        return ceiling * (0.5 + 0.5 * self.rng.random())  # jitter within [50%, 100%] of the ceiling

    async def _maintain(self) -> None:
        attempt = 0
        while True:
            try:
                await self._ensure()
                attempt = 0
                await self._heartbeat()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - any failure just means "reconnect later"
                print(f"[link] down: {exc!r}")
            await self._drop()
            await asyncio.sleep(self._backoff(attempt))
            attempt += 1

    async def _heartbeat(self) -> None:
        while True:
            try:
                await asyncio.wait_for(self._down.wait(), self.heartbeat_s)
                raise ConnectionError("marked down")
            except asyncio.TimeoutError:
                pass
            if self._attached:
                continue
            pong = await self.ws.ping()
            await asyncio.wait_for(pong, self.pong_timeout_s)

    # -------------------------------------------------------------- a wake
    async def submit(self, text: str) -> Outcome:
        """Send one voice message and return an audible outcome within ``ack_timeout_s``."""
        loop = asyncio.get_running_loop()
        t0 = loop.time()
        deadline = t0 + self.ack_timeout_s

        def left() -> float:
            return max(0.0, deadline - loop.time())

        def done(kind, **kw) -> Outcome:
            return Outcome(kind, elapsed=loop.time() - t0, **kw)

        try:
            await asyncio.wait_for(self._ensure(), left())
            ws = self.ws
            await asyncio.wait_for(
                ws.send(json.dumps({"type": "message", "text": text, "origin": "voice"})), left())
        except Exception as exc:  # noqa: BLE001 - timeout, refusal, auth failure: all "can't reach"
            print(f"[link] cannot reach the hub: {exc!r}")
            self.mark_down()
            self.drafts.add(text, "link_down")
            return done("link_down", earcon="error", speech=LINK_DOWN_LINE)

        if not self.ack_required:
            return done("sent", ws=ws)

        early: list = []
        while True:
            try:
                raw = await asyncio.wait_for(ws.recv(), left())
            except asyncio.TimeoutError:
                return done("ack_timeout", earcon="error", speech=ACK_TIMEOUT_LINE, ws=ws, early=tuple(early))
            except Exception as exc:  # noqa: BLE001
                print(f"[link] lost while waiting for the ack: {exc!r}")
                self.mark_down()
                return done("link_lost", earcon="error", speech=ACK_TIMEOUT_LINE)
            try:
                frame = json.loads(raw)
            except (TypeError, ValueError):
                frame = {}
            if isinstance(frame, dict) and frame.get("type") == "voice_ack":
                return self._ack_outcome(frame, ws, early, done)
            early.append(raw)

    @staticmethod
    def _ack_outcome(frame: dict, ws, early: list, done) -> Outcome:
        eta_class = frame.get("eta_class")
        speech = None
        if eta_class == "swap":
            eta = frame.get("eta_s")
            ok = isinstance(eta, (int, float)) and not isinstance(eta, bool) and eta > 0
            speech = SWAP_LINE.format(n=int(round(eta))) if ok else SWAP_LINE_UNKNOWN
        return done("ack", earcon="working", speech=speech, ws=ws, early=tuple(early),
                    eta_class=eta_class, model_resident=frame.get("model_resident"))
