"""Offline harness for the voice pipeline: no microphone, speaker or real hub.

* ``FileStream``  - stands in for ``sounddevice.RawInputStream`` (``read(n)``).
* ``VirtualClock`` - advanced by the samples read, so a 30 s session timeout is
  exercised in milliseconds (assign to ``Pipeline.clock``).
* ``RecordingTTS`` - records what the pipeline would say instead of playing it.
* ``FakeHub``      - a real local WebSocket server speaking the hub's
  token/done protocol.
* ``Scenario``     - builds a recording out of silence + audio segments.

Used by ``tests/test_voice_offline.py`` and ``scripts/voice_loopback.py``.
"""
from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass, field

import numpy as np

SAMPLE_RATE = 16_000


def resample_to_16k(samples: np.ndarray, sample_rate: int) -> np.ndarray:
    """float32 [-1, 1] at ``sample_rate`` -> float32 at 16 kHz."""
    samples = np.asarray(samples, dtype=np.float32)
    if sample_rate == SAMPLE_RATE:
        return samples
    from math import gcd

    from scipy.signal import resample_poly

    g = gcd(SAMPLE_RATE, int(sample_rate))
    return resample_poly(samples, SAMPLE_RATE // g, int(sample_rate) // g).astype(np.float32)


def to_pcm16(samples: np.ndarray) -> np.ndarray:
    return (np.clip(samples, -1.0, 1.0) * 32767.0).astype(np.int16)


class VirtualClock:
    """Seconds counter advanced by the audio consumed from a FileStream."""

    def __init__(self, start: float = 1000.0) -> None:
        self.t = start

    def __call__(self) -> float:
        return self.t


class FileStream:
    """sounddevice.RawInputStream look-alike backed by an int16 array.

    ``read(n)`` returns ``(bytes, overflowed)`` like sounddevice and advances the
    virtual clock. When the recording runs out it raises ``EOFError`` so a
    ``while True`` pipeline loop terminates. ``buffer(seconds)`` models mic audio
    that accumulates while the pipeline is busy (e.g. while TTS plays) and is
    reported through ``read_available``.
    """

    def __init__(self, pcm: np.ndarray, clock: VirtualClock | None = None) -> None:
        self.pcm = np.asarray(pcm, dtype=np.int16)
        self.pos = 0
        self.clock = clock or VirtualClock()
        self.read_available = 0
        self.discarded_samples = 0
        self.elapsed_s = 0.0

    def buffer(self, seconds: float) -> None:
        self.inject(np.zeros(int(seconds * SAMPLE_RATE), dtype=np.int16))

    def inject(self, pcm: np.ndarray) -> None:
        """Splice audio in at the read position: speaker bleed into the mic while
        TTS plays. It is also counted in ``read_available`` (mic backlog)."""
        pcm = np.asarray(pcm, dtype=np.int16)
        self.pcm = np.concatenate([self.pcm[:self.pos], pcm, self.pcm[self.pos:]])
        self.read_available += len(pcm)

    @property
    def exhausted(self) -> bool:
        return self.pos >= len(self.pcm)

    def consume(self, seconds: float) -> None:
        """Real time passes while the assistant speaks: the file keeps playing, and the
        half-duplex guard throws that mic audio away (e.g. the tail of a wake word that
        fired before the speaker finished the word)."""
        n = int(seconds * SAMPLE_RATE)
        n = min(n, max(0, len(self.pcm) - self.pos))
        self.pos += n
        self.clock.t += n / SAMPLE_RATE
        self.elapsed_s += n / SAMPLE_RATE
        self.discarded_samples += n

    def read(self, n: int):
        if self.pos >= len(self.pcm):
            raise EOFError("end of recording")
        if n <= self.read_available:
            self.read_available -= n
            self.discarded_samples += n  # caller is draining stale mic audio
        else:
            self.read_available = 0
        chunk = self.pcm[self.pos:self.pos + n]
        self.pos += n
        if len(chunk) < n:
            chunk = np.pad(chunk, (0, n - len(chunk)))
        self.clock.t += n / SAMPLE_RATE
        self.elapsed_s += n / SAMPLE_RATE
        return chunk.tobytes(), False


@dataclass
class RecordingTTS:
    """Pipeline-facing TTS double. ``speak`` records; ``wait_idle`` is instant.

    If ``stream`` is set, each utterance "plays" for ``seconds_for(text)`` during
    which the mic would have captured audio (see ``FileStream.buffer``).
    """

    stream: FileStream | None = None
    chars_per_second: float = 15.0
    echo: dict = field(default_factory=dict)  # text -> int16 audio heard by the mic
    realtime: bool = False  # speech consumes real time of the recording instead of inserting silence
    events: list = field(default_factory=list)  # (virtual_time, text)

    def seconds_for(self, text: str) -> float:
        return max(0.4, len(text) / self.chars_per_second)

    def speak(self, text: str) -> None:
        t = self.stream.clock.t if self.stream else 0.0
        self.events.append((t, text))
        if self.stream:
            if text in self.echo:
                self.stream.inject(self.echo[text])
            elif self.realtime:
                self.stream.consume(self.seconds_for(text))
            else:
                self.stream.buffer(self.seconds_for(text))

    def wait_idle(self, timeout: float | None = None) -> bool:
        return True

    def stop(self) -> None:
        pass

    @property
    def texts(self) -> list[str]:
        return [t for _, t in self.events]


class ScriptedTranscriber:
    """Returns canned transcripts in order (fast path for logic tests)."""

    def __init__(self, texts: list[str]) -> None:
        self.texts = list(texts)
        self.clips: list[np.ndarray] = []

    def transcribe(self, audio: np.ndarray) -> str:
        self.clips.append(np.asarray(audio))
        return self.texts.pop(0) if self.texts else ""


class SpyTranscriber:
    """Wraps a real transcriber and records clip durations + latency."""

    def __init__(self, inner) -> None:
        self.inner = inner
        self.clips: list[np.ndarray] = []
        self.results: list[str] = []
        self.latencies_ms: list[float] = []

    def transcribe(self, audio: np.ndarray) -> str:
        import time

        self.clips.append(np.asarray(audio))
        t0 = time.perf_counter()
        text = self.inner.transcribe(audio)
        self.latencies_ms.append((time.perf_counter() - t0) * 1000)
        self.results.append(text)
        return text


class FakeHub:
    """Local WebSocket server that answers each ``message`` with tokens + done."""

    def __init__(self, reply=lambda text: f"You said {text}.", send_audio: bool = False) -> None:
        self.reply = reply
        self.send_audio = send_audio
        self.received: list[dict] = []
        self.connections = 0
        self._server = None
        self.url = ""

    async def _handler(self, ws) -> None:
        self.connections += 1
        async for raw in ws:
            msg = json.loads(raw)
            self.received.append(msg)
            if msg.get("type") != "message":
                continue
            await ws.send(json.dumps({"type": "state", "state": "thinking"}))
            text = self.reply(msg.get("text", ""))
            for word in text.split(" "):
                await ws.send(json.dumps({"type": "token", "text": word + " "}))
            await ws.send(json.dumps({"type": "done"}))
            if self.send_audio:  # hub streams server-side TTS after "done"
                await ws.send(json.dumps({"type": "audio", "format": "wav", "data": "AAAA"}))

    async def __aenter__(self) -> "FakeHub":
        from websockets.asyncio.server import serve

        self._server = await serve(self._handler, "127.0.0.1", 0, ping_interval=None)
        port = self._server.sockets[0].getsockname()[1]
        self.url = f"ws://127.0.0.1:{port}/ws"
        return self

    async def __aexit__(self, *exc) -> None:
        self._server.close()
        await self._server.wait_closed()

    @property
    def messages(self) -> list[str]:
        return [m["text"] for m in self.received if m.get("type") == "message"]


class Scenario:
    """Concatenate silence and audio segments into one 16 kHz int16 recording."""

    def __init__(self) -> None:
        self._parts: list[np.ndarray] = []
        self.marks: dict[str, float] = {}

    def _t(self) -> float:
        return sum(len(p) for p in self._parts) / SAMPLE_RATE

    # Room-noise floor (RMS in int16 units, ~ -55 dBFS) used for "silence". A real microphone never produces exact
    # zeros, and wake-word models trained on padded clips can fire on speech-then-digital-silence, so the harness
    # must not feed them that artifact. Set to 0.0 for bit-exact silence in a specific test.
    NOISE_RMS = 60.0

    def silence(self, seconds: float) -> "Scenario":
        n = int(seconds * SAMPLE_RATE)
        if self.NOISE_RMS > 0:
            rng = np.random.default_rng(len(self._parts))  # deterministic per position
            self._parts.append(rng.normal(0.0, self.NOISE_RMS, n).astype(np.int16))
        else:
            self._parts.append(np.zeros(n, dtype=np.int16))
        return self

    def audio(self, samples_16k: np.ndarray, mark: str | None = None) -> "Scenario":
        if mark:
            self.marks[mark] = self._t()
        self._parts.append(to_pcm16(samples_16k))
        return self

    def build(self) -> np.ndarray:
        return np.concatenate(self._parts) if self._parts else np.zeros(0, np.int16)


async def run_pipeline(pipeline, stream, oww, vad, transcriber, tts) -> None:
    """Drive the real Pipeline state machine until the recording is exhausted."""
    try:
        await asyncio.wait_for(
            pipeline._main_loop(stream, oww, vad, transcriber, tts), timeout=600
        )
    except EOFError:
        pass
