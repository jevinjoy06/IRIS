"""Wake word → VAD → Moonshine → WebSocket pipeline with active session mode.

State machine:
1. SLEEPING: Listen for wake word via openWakeWord
2. ACTIVE: Record utterances in a loop, transcribe, send to hub, speak responses
   - Session ends on: stop phrase, 30s silence timeout, or hub error

Dependencies:
- openWakeWord: wake word detection
- webrtcvad: silence/speech detection
- Moonshine: speech-to-text
- pyttsx3: text-to-speech (async, non-blocking)
- websockets: hub communication
"""
import asyncio
import contextlib
import json
import collections
import os
import re
import time
from datetime import datetime
from enum import Enum
from pathlib import Path

import numpy as np
import sounddevice as sd
import webrtcvad

from voice.earcons import Earcons, sounddevice_player
from voice.bargein import BargeDetector, FRAME_SAMPLES as BARGE_FRAME_SAMPLES
from voice.link import DraftInbox, VoiceLink
from voice.mic_events import build_event, post_mic_event
from voice.transcribe import Transcriber
from voice import output_profile
from voice.partials import PartialEmitter
from voice.endpoint import HARD_CAP_MS, ends_mid_clause, extension_frames
from voice.tts import TTS, clean_for_speech, load_pronunciations

# NF-16: how long a client waits for the hub's wake_grant before proceeding alone.
WAKE_GRANT_TIMEOUT_S = 0.5

SAMPLE_RATE = 16_000
CHANNELS = 1

# webrtcvad requires 10/20/30 ms frames at 8/16/32 kHz.
VAD_FRAME_MS = 30
VAD_FRAME_SAMPLES = SAMPLE_RATE * VAD_FRAME_MS // 1000  # 480

# Stop recording after this many consecutive silent frames (600 ms).
SILENCE_CUTOFF_FRAMES = 20
# Discard clips shorter than this many speech frames (240 ms).
MIN_SPEECH_FRAMES = 8
# Keep this many non-speech frames before the first speech frame (90 ms) so the
# VAD's onset latency doesn't clip the first phoneme of the utterance.
PRE_ROLL_FRAMES = 3
# P02b: keep this much mic audio before a barge so the first word is not lost (500 ms of 20 ms frames).
BARGE_PREROLL_FRAMES = 25
# A reply is never listened-over longer than this (same bound as the old wait_idle).
BARGE_MAX_SPEAK_S = 60.0
# Stop-word barges that are only a command to be quiet: after the barge they are NOT sent to the hub or treated as
# the end-of-session stop phrase; the mic simply stays open for what comes next.
_BARGE_ONLY_WORDS = frozenset({"stop", "wait", "never mind", "nevermind", "hey iris"})
# Words that may surround a stop phrase without changing its meaning.
_STOP_FILLERS = frozenset(
    ["please", "okay", "ok", "now", "iris", "hey", "listening", "thanks",
     "thank", "you", "for", "the", "that's", "thats", "all"]
)
# Hard cap: abort recording after 30 s if VAD never triggers silence.
MAX_RECORD_FRAMES = (SAMPLE_RATE * 30) // VAD_FRAME_SAMPLES


VOICE_DIR = Path(__file__).resolve().parent
REPO_ROOT = VOICE_DIR.parent
# The wake phrase is "hey iris". This is the file voice/training/train_iris.py writes.
DEFAULT_WAKE_MODEL = VOICE_DIR / "models" / "iris.onnx"


class WakeModelNotFoundError(FileNotFoundError):
    """The configured wake-word model file does not exist (there is no fallback model)."""


def resolve_wake_model(value: str | os.PathLike | None) -> Path:
    """Resolve ``wake_word_model`` to a path independent of the current directory.

    Empty/None -> voice/models/iris.onnx. Absolute paths are used as-is; relative ones are
    tried against the repo root ("voice/models/iris.onnx") then voice/ ("models/iris.onnx",
    what train_iris.py writes), then the CWD. If nothing exists the repo-root candidate is
    returned so the error message shows a stable location.
    """
    if not value:
        return DEFAULT_WAKE_MODEL
    p = Path(os.path.expanduser(str(value)))
    if p.is_absolute():
        return p
    candidates = [REPO_ROOT / p, VOICE_DIR / p, Path.cwd() / p]
    for c in candidates:
        if c.is_file():
            return c
    return candidates[0]


def wake_model_key(path: str | os.PathLike) -> str:
    """openWakeWord names its predictions after the file name without the extension."""
    return os.path.splitext(os.path.basename(str(path)))[0]


class PipelineState(Enum):
    """Pipeline state."""
    SLEEPING = "sleeping"
    ACTIVE = "active"


def _normalize(text: str) -> list[str]:
    """Lowercase, unify apostrophes, drop punctuation; return word tokens."""
    text = text.lower().replace("\u2019", "'").replace("\u2018", "'")
    return re.findall(r"[a-z0-9']+", text)


def is_stop_phrase(text: str, phrases: list[str]) -> bool:
    """True if the utterance is (essentially) just a stop phrase.

    A bare substring test ended the session on "start a stopwatch" or "how much
    sleep do I need", so require a whole-word match and at most two extra words
    that are all fillers ("please stop listening", "okay goodbye iris").
    """
    words = _normalize(text)
    if not words:
        return False
    for phrase in phrases:
        pw = _normalize(phrase)
        if not pw or len(pw) > len(words):
            continue
        for i in range(len(words) - len(pw) + 1):
            if words[i:i + len(pw)] == pw:
                extra = words[:i] + words[i + len(pw):]
                if len(extra) <= 2 and all(w in _STOP_FILLERS for w in extra):
                    return True
    return False


async def claim_wake(hub_url: str, token: str | None, claim: dict, *, connect=None,
                     timeout: float = WAKE_GRANT_TIMEOUT_S) -> bool:
    """NF-16: ask the hub whether THIS device may answer this wake. Returns True when granted, and also
    True when the hub cannot be reached or does not answer in time (single-device behaviour unchanged)."""
    try:
        if connect is None:
            import websockets  # type: ignore
            connect = websockets.connect

        async def _ask() -> bool:
            async with connect(hub_url, ping_interval=None) as ws:
                if token:
                    await ws.send(json.dumps({"type": "auth", "token": token}))
                # this socket is voice too: the hub then does not let it accept anything voice may not
                await ws.send(json.dumps({"type": "hello", "role": "voice_idle"}))
                await ws.send(json.dumps({"type": "wake_claim", **claim}))
                async for raw in ws:
                    msg = json.loads(raw)
                    if msg.get("type") == "wake_grant":
                        return msg.get("granted") is not False
            return True

        return await asyncio.wait_for(_ask(), timeout=timeout + 0.35)  # hub window + our grant wait
    except Exception as exc:  # noqa: BLE001 - never lose a wake because arbitration failed
        print(f"[wake] arbitration unavailable ({exc}); answering")
        return True


class _Chain:
    """Frames the link read ahead of its ack, then the live socket."""

    def __init__(self, early, ws) -> None:
        self._early = list(early)
        self._ws = ws.__aiter__()

    def __aiter__(self):
        return self

    async def __anext__(self):
        if self._early:
            return self._early.pop(0)
        return await self._ws.__anext__()


class Pipeline:
    """Voice pipeline with openWakeWord and active session state machine.

    Offline/test seams (no mic or speaker needed): ``stream`` is any object with
    ``read(n) -> (bytes, overflow)`` (optionally ``read_available``), ``vad`` /
    ``oww_model`` / ``transcriber`` / ``tts`` are passed into ``_main_loop``,
    ``hub_url`` may point at a local fake hub, and ``clock`` replaces
    ``time.time`` so session timeouts can run on a virtual clock.
    """

    def __init__(self, cfg: dict) -> None:
        self.cfg = cfg
        self.hub_url: str = cfg.get("hub_url", "ws://localhost:7865/ws")
        self.hub_token: str = cfg.get("hub_token", "") or ""
        # Optional async callable returning a fresh OAuth access token (set by the client).
        self.hub_token_provider = cfg.get("hub_token_provider")
        # Blocking twin of the provider (R4-03c) for the plain-HTTP calls that run on worker threads.
        self.hub_token_sync = cfg.get("hub_token_sync")
        self.wake_word_model: str = str(resolve_wake_model(cfg.get("wake_word_model")))
        # OWW uses the filename stem as prediction_buffer key (e.g. "iris" from "iris.onnx")
        self._wake_word_key: str = wake_model_key(self.wake_word_model)
        self.wake_word_threshold: float = cfg.get("wake_word_threshold", 0.5)
        self.active_session_timeout: int = cfg.get("active_session_timeout_seconds", 30)
        self.stop_phrases: list[str] = cfg.get(
            "stop_phrases", ["stop", "goodbye", "that's all", "sleep", "nevermind"]
        )
        self.tts_rate: int = cfg.get("tts_rate", 175)
        self.tts_volume: float = cfg.get("tts_volume", 0.9)
        self.tts_voice: str = cfg.get("tts_voice", "af_heart")
        self.uart_port: str | None = cfg.get("uart_wake_port", None)
        self.uart_baud: int = cfg.get("uart_wake_baud", 115200)
        self._uart_listener = None
        self.clock = None  # callable returning seconds; None = time.time
        # VAD tuning (config: vad_silence_ms / vad_aggressiveness 0-3).
        self.silence_cutoff_frames: int = max(
            1, int(cfg.get("vad_silence_ms", SILENCE_CUTOFF_FRAMES * VAD_FRAME_MS)) // VAD_FRAME_MS
        )
        self.vad_aggressiveness: int = int(cfg.get("vad_aggressiveness", 3))
        # VO-03: when the first transcript ends mid-clause ("set a timer for"), wait a bounded extra time for more
        # speech. eou_extend_ms = extra wait; eou_extend_cap_ms = ceiling on the TOTAL trailing silence (never above
        # HARD_CAP_MS); eou_words replaces the trailing-word list (eou_extra_words adds to it).
        self.eou_extend_enabled: bool = bool(cfg.get("eou_extend_enabled", True))
        self.eou_extend_cap_ms: int = max(0, min(int(cfg.get("eou_extend_cap_ms", 2000)), HARD_CAP_MS))
        self.eou_extend_ms: int = max(0, min(int(cfg.get("eou_extend_ms", 900)), self.eou_extend_cap_ms))
        from voice.endpoint import DEFAULT_WORDS
        self.eou_words: tuple[str, ...] = tuple(cfg.get("eou_words") or DEFAULT_WORDS) + tuple(
            cfg.get("eou_extra_words") or ())
        self._last_tail_silence_ms: int = 0
        # NF-17: earcons (no player until run() wires the speaker, so tests stay silent).
        self.earcons = Earcons(cfg.get("earcon_player"), enabled=bool(cfg.get("earcons", True)))
        # NF-16: sync callable ``(claim: dict) -> bool``; None = no arbitration (single device).
        self.wake_arbiter = cfg.get("wake_arbiter")
        self.device_name: str = str(cfg.get("device_id") or cfg.get("device_name") or os.environ.get("COMPUTERNAME") or "voice")
        # Optional callable returning seconds since last keyboard/mouse input (client supplies it).
        self.last_input_age_provider = cfg.get("last_input_age_provider")
        self._rate_factor = 1.0
        # Privacy P3: sync callable ``(event: dict) -> None``; None = no reporting (tests stay offline).
        self.mic_event_sink = cfg.get("mic_event_sink")
        self._mic = {"len": 0, "turn": False, "off": False}
        # R3-01a: pre-connected link (built in run(); None = legacy connect-per-wake, used by offline tests).
        self.link: VoiceLink | None = None
        # R3-11a: streaming partial ASR (built in run() when a link exists; injectable for tests; None = off).
        self.partial_emitter: PartialEmitter | None = cfg.get("partial_emitter")
        # P02b barge-in: speaking blocks on the mic instead of dropping it. ``barge_in`` False restores the old
        # half-duplex behaviour. Speakers (the default, owner decision D2) = stop words only; headphones = any speech.
        self.barge_in: bool = bool(cfg.get("barge_in", True))
        self.output_kind: str = str(cfg.get("output_kind", "speakers")).lower()
        self.barge_coupling: float = float(cfg.get("barge_coupling", 0.5))
        self.barge_floor_db: float = float(cfg.get("barge_floor_db", -50.0))
        self._barge_seed: list | None = None   # mic frames to start the next recording with (set by a barge)
        self._barge_word: str | None = None
        self._last_barge_spoken = 0

    def _http_mic_sink(self, event: dict) -> None:
        """Default sink wired by run(): fire-and-forget POST on a daemon thread."""
        import threading
        def _send() -> None:
            post_mic_event(self.hub_url, self._sync_token(), event)

        threading.Thread(target=_send, daemon=True).start()

    def _sync_token(self) -> str:
        """A token for a blocking HTTP call: the voice grant's fresh access token, else the legacy one. Never raises."""
        if callable(self.hub_token_sync):
            try:
                return self.hub_token_sync() or ""
            except Exception as exc:  # noqa: BLE001 - telemetry/lexicon calls must not break listening
                print(f"[auth] voice could not get an access token ({type(exc).__name__}); will retry")
                return ""
        return self.hub_token

    def _emit_mic_event(self) -> None:
        """One event per wake: device, transcript length, whether a turn ran, off-record. Never audio or text."""
        m, self._mic = self._mic, {"len": 0, "turn": False, "off": False}
        if not callable(self.mic_event_sink):
            return
        try:
            self.mic_event_sink(build_event(self.device_name, m["len"], m["turn"], m["off"]))
        except Exception as exc:  # noqa: BLE001 - reporting must never break listening
            print(f"[privacy] mic event failed: {exc}")

    def _build_claim(self, score: float, audio_chunk) -> dict:
        rms = float(np.sqrt(np.mean(np.square(audio_chunk / 32768.0)))) if len(audio_chunk) else 0.0
        age = 3600.0
        if callable(self.last_input_age_provider):
            try:
                age = float(self.last_input_age_provider())
            except Exception as exc:  # noqa: BLE001 - idle time is only a tie-break hint
                print(f"[wake] input-age unavailable: {exc}")
        return {"device": self.device_name, "score": float(score),
                "rms_dbfs": round(20.0 * np.log10(max(rms, 1e-6)), 1),
                "last_input_age_s": age, "t": time.time()}

    def _hub_arbiter(self, claim: dict) -> bool:
        """Blocking wrapper for the sleeping loop: run the async claim on a worker thread's own loop."""
        import concurrent.futures

        async def _go() -> bool:
            token = (await self.hub_token_provider()) if self.hub_token_provider else self.hub_token
            return await claim_wake(self.hub_url, token, claim)

        try:
            with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
                return pool.submit(lambda: asyncio.run(_go())).result()
        except Exception as exc:  # noqa: BLE001 - never lose a wake because arbitration failed
            print(f"[wake] arbitration unavailable ({exc}); answering")
            return True

    def _make_link(self) -> VoiceLink:
        # The hub sends voice_ack and handles role frames (R3-01b). Escape hatch for an older hub:
        # "voice_ack_required": false and/or "voice_roles": false in voice/config.json.
        roles = bool(self.cfg.get("voice_roles", True))
        return VoiceLink(
            self.hub_url,
            token=self.hub_token,
            token_provider=self.hub_token_provider,
            ack_required=bool(self.cfg.get("voice_ack_required", True)),
            idle_frame={"type": "hello", "role": "voice_idle"} if roles else None,
            attach_frame={"type": "hello", "role": "voice"} if roles else None,
            drafts=DraftInbox(self.cfg.get("draft_path")),
        )

    def _make_partial_emitter(self, transcriber: Transcriber) -> PartialEmitter | None:
        """Config ``partial_asr``: "auto" (default: on, off on battery), true (even on battery), false (off).
        Needs the pre-connected link: partials ride the same authenticated socket as the final transcript."""
        mode = self.cfg.get("partial_asr", "auto")
        if mode is False or self.link is None:
            return None
        return PartialEmitter(transcriber.transcribe_window, self._send_partial_threadsafe,
                              allow_on_battery=(mode is True))

    def _send_partial_threadsafe(self, frame: dict) -> None:
        """Called from the recording thread: hand the frame to the event loop; never block or raise."""
        loop = getattr(self, "_loop", None)
        if loop is None or self.link is None:
            return
        asyncio.run_coroutine_threadsafe(self._send_partial(frame), loop)

    async def _send_partial(self, frame: dict) -> None:
        ws = getattr(self.link, "ws", None)
        if ws is None:
            return
        try:
            await asyncio.wait_for(ws.send(json.dumps(frame)), 1.0)
        except Exception as exc:  # noqa: BLE001 - a partial is a nicety; the final transcript still goes
            print(f"[partial] not sent: {type(exc).__name__}")

    def _now(self) -> float:
        return (self.clock or time.time)()

    def _make_transcriber(self) -> Transcriber:
        """R3-10a: Moonshine with the personal-lexicon post-correction (config ``lexicon_correction``, default on)."""
        hook = None
        if self.cfg.get("lexicon_correction", True):
            try:
                from hub import lexicon
                hook = lexicon.correct
            except Exception as e:  # noqa: BLE001 - remote clients may not ship the hub package
                print(f"[transcribe] lexicon unavailable ({type(e).__name__}); raw transcripts")
        return Transcriber(post_hook=hook)

    def _adapt_output(self, text: str, tts) -> str:
        """R3-13: apply the adaptive output profile (quiet hours, room noise) to one spoken answer.

        Inputs are optional: config ``quiet_hours`` (\"23:00-07:30\"), ``noise_provider`` (callable returning mic
        samples or None), ``adaptive_output`` (default on). With none set this is the identity.
        """
        if not self.cfg.get("adaptive_output", True):
            return text
        try:
            provider = self.cfg.get("noise_provider")
            noise = provider() if callable(provider) else None
            prof = output_profile.compute_profile(
                (self.cfg.get("now_provider") or datetime.now)(), str(self.cfg.get("quiet_hours") or ""), noise)
            setter = getattr(tts, "set_rate", None)
            if callable(setter):
                setter(int(self.tts_rate * self._rate_factor * prof.rate))
            vol = getattr(tts, "set_volume", None)
            if callable(vol):
                vol(min(1.0, self.tts_volume * 10 ** (prof.gain_db / 20)))
            if prof.word_cap:
                from hub.agent import speech
                return speech.speech_budget(text, prof.word_cap)
        except Exception as e:  # noqa: BLE001 - never lose the answer to a profile fault
            print(f"[voice] output profile skipped ({type(e).__name__}: {e})")
        return text

    def check_wake_model(self) -> None:
        """Fail fast, with the fix, if the wake-word model file is missing. There is
        deliberately NO fallback to any other model."""
        if not Path(self.wake_word_model).is_file():
            raise WakeModelNotFoundError(
                f"No wake-word model found at {self.wake_word_model} - copy your trained "
                "iris.onnx into voice/models/ or run: python voice/training/train_iris.py "
                "(see docs/voice/wakeword.md)"
            )

    def run(self) -> None:
        """Main entry point: initialize pipeline and run state machine."""
        self.check_wake_model()
        from openwakeword.model import Model  # type: ignore

        # Initialize components
        oww_model = Model(
            wakeword_models=[self.wake_word_model], inference_framework="onnx"
        )
        vad = webrtcvad.Vad(self.vad_aggressiveness)  # 0-3; 3 = most aggressive
        transcriber = self._make_transcriber()
        tts = TTS(rate=self.tts_rate, volume=self.tts_volume, voice=self.tts_voice)
        if self.cfg.get("pronunciations", True):
            load_pronunciations(self.hub_url, self._sync_token())  # R3-10b; never raises
        if self.earcons.player is None:
            self.earcons.player = sounddevice_player
        if self.mic_event_sink is None and self.cfg.get("mic_events", True):
            self.mic_event_sink = self._http_mic_sink
        if self.wake_arbiter is None and self.cfg.get("wake_arbitration", True):
            self.wake_arbiter = self._hub_arbiter
        if self.link is None and self.cfg.get("voice_link", True):
            self.link = self._make_link()

        print(
            f"IRIS voice — openWakeWord '{self.wake_word_model}' "
            f"at {SAMPLE_RATE} Hz, threshold={self.wake_word_threshold}"
        )

        # Warm up Moonshine so first transcription has no cold-start delay
        print("[transcribe] warming up Moonshine...", end=" ", flush=True)
        transcriber.warmup()
        if self.partial_emitter is None:
            self.partial_emitter = self._make_partial_emitter(transcriber)

        # Initialize UART wake listener if configured
        if self.uart_port:
            from voice.wake_listener import UARTWakeListener
            self._uart_listener = UARTWakeListener(self.uart_port, self.uart_baud)
            self._uart_listener.start()
            print(f"[uart_wake] listening on {self.uart_port} at {self.uart_baud} baud")

        try:
            with sd.RawInputStream(
                samplerate=SAMPLE_RATE,
                channels=CHANNELS,
                dtype="int16",
            ) as stream:
                asyncio.run(self._main_loop(stream, oww_model, vad, transcriber, tts))
        except KeyboardInterrupt:
            print("\n[pipeline] shutting down")
        finally:
            if self._uart_listener:
                self._uart_listener.stop()
            tts.stop()

    async def _main_loop(
        self, stream, oww_model, vad, transcriber: Transcriber, tts: TTS
    ) -> None:
        """Run state machine: SLEEPING ↔ ACTIVE."""
        state = PipelineState.SLEEPING
        if self.link is not None:
            await self.link.start()
        try:
            while True:
                if state == PipelineState.SLEEPING:
                    if self.link is not None:
                        # The blocking wake scan runs off-loop so the link can heartbeat and reconnect.
                        state = await asyncio.to_thread(
                            self._sleeping_loop, stream, oww_model, vad, transcriber, tts)
                    else:
                        state = self._sleeping_loop(stream, oww_model, vad, transcriber, tts)
                elif state == PipelineState.ACTIVE:
                    state = await self._active_loop(stream, vad, transcriber, tts)
        finally:
            if self.link is not None:
                await self.link.stop()

    def _sleeping_loop(
        self, stream, oww_model, vad, transcriber: Transcriber, tts: TTS
    ) -> PipelineState:
        """Listen for wake word. Return ACTIVE on detection."""
        # openWakeWord frame length is typically 1280 samples (80 ms at 16 kHz)
        frame_len = 1280

        # A fresh sleep must not see the previous wake word still sitting in
        # OWW's feature buffers (instant re-trigger) or a stale UART byte.
        reset = getattr(oww_model, "reset", None)
        if callable(reset):
            reset()
        if self._uart_listener:
            self._uart_listener.triggered()

        while True:
            raw, _ = stream.read(frame_len)
            audio_chunk = np.frombuffer(bytes(raw), dtype=np.int16).astype(np.float32)

            # Feed to openWakeWord model
            oww_model.predict(audio_chunk)
            score = oww_model.prediction_buffer[self._wake_word_key][-1]

            if score > self.wake_word_threshold:
                print(f"\n[wake] {self.wake_word_model} detected (score={score:.2f})")
                if self.wake_arbiter is not None and not self.wake_arbiter(
                        self._build_claim(score, audio_chunk)):
                    # Another device in the room won this wake: stay asleep, play nothing.
                    print("[wake] another device answers; staying asleep")
                    if callable(reset):
                        reset()
                    continue
                self._wake_cue(tts, stream)
                return PipelineState.ACTIVE

            # Also check UART hardware trigger from FPGA
            if self._uart_listener and self._uart_listener.triggered():
                print("[wake] FPGA hardware trigger received")
                self._wake_cue(tts, stream)  # hardware trigger is local: never arbitrated
                return PipelineState.ACTIVE

    def _wake_cue(self, tts, stream) -> None:
        """Audible 'I'm listening': an earcon when a speaker player is wired, else a spoken 'Yes'."""
        if self.earcons.play("wake"):
            time.sleep(0.2)  # let the cue finish so the mic does not record it
            self._wait_and_flush(tts, stream)
        else:
            self._speak_and_wait(tts, stream, "Yes")

    @staticmethod
    def _wait_and_flush(tts, stream) -> None:
        """Half-duplex guard: block until TTS finished, then drop mic audio that
        piled up meanwhile (it is IRIS hearing itself, not the user)."""
        wait = getattr(tts, "wait_idle", None)
        if callable(wait):
            wait(60.0)
        avail = getattr(stream, "read_available", 0)
        if isinstance(avail, int) and avail > 0:
            stream.read(avail)

    # ------------------------------------------------------------------ P02b barge-in
    def _make_barge_detector(self, transcriber, tts):
        """A detector when barge-in is on and the TTS can report what it is playing; else None (old behaviour)."""
        if not self.barge_in or not callable(getattr(tts, "playback_frame", None)):
            return None
        mode = "any_speech" if self.output_kind == "headphones" else "stop_words"

        def spotter(audio) -> str:  # Moonshine on the last second of mic audio; the detector absorbs failures
            return transcriber.transcribe(audio) or ""

        try:
            return BargeDetector(mode, self.barge_coupling, self.barge_floor_db,
                                 spotter=spotter if mode == "stop_words" else None)
        except ValueError as exc:
            print(f"[barge] disabled: {exc}")
            return None

    def _speak_listening(self, tts, stream, vad, transcriber):
        """Replaces ``_wait_and_flush`` after a reply: keep reading the mic while TTS plays and feed the detector.

        No barge: identical to the old behaviour (buffered echo is dropped). Barge: stop TTS (flushes its queue),
        keep the last 500 ms of mic audio as the seed of the next recording, and return the BargeEvent so the caller
        can tell the hub. A barge only stops speech and opens the mic; it never confirms anything.
        """
        det = self._make_barge_detector(transcriber, tts)
        if det is None:
            self._wait_and_flush(tts, stream)
            return None
        det.reset()
        recent: collections.deque = collections.deque(maxlen=BARGE_PREROLL_FRAMES)
        deadline = time.monotonic() + BARGE_MAX_SPEAK_S
        while tts.is_speaking() and time.monotonic() < deadline:
            raw, _ = stream.read(BARGE_FRAME_SAMPLES)
            pcm = np.frombuffer(bytes(raw), dtype=np.int16)
            if len(pcm) < BARGE_FRAME_SAMPLES:
                break  # offline stream ran out: behave like a finished reply
            recent.append(pcm.copy())
            try:
                vad_p = 1.0 if vad.is_speech(pcm.tobytes(), SAMPLE_RATE) else 0.0
            except Exception:  # noqa: BLE001 - a VAD hiccup must not break playback: treat as no speech
                vad_p = 0.0
            ev = det.feed(pcm.astype(np.float32) / 32_768.0, tts.playback_frame(BARGE_FRAME_SAMPLES), vad_p)
            if ev is not None:
                spoken = int(tts.spoken_chars()) if callable(getattr(tts, "spoken_chars", None)) else 0
                tts.stop()
                self._barge_seed = list(recent)
                self._barge_word = ev.word
                self._last_barge_spoken = spoken
                print(f"[barge] {ev.reason}{' (' + ev.word + ')' if ev.word else ''} after {spoken} chars")
                return ev
        self._wait_and_flush(tts, stream)
        return None

    async def _send_barge_interrupt(self, ws, spoken_chars: int) -> None:
        """Best-effort ``interrupt`` frame over the live hub socket (the link's, or the legacy session's)."""
        sock = ws if ws is not None else getattr(self.link, "ws", None)
        if sock is None:
            return
        frame = {"type": "interrupt", "reason": "barge", "spoken_chars": max(0, int(spoken_chars))}
        try:
            await asyncio.wait_for(sock.send(json.dumps(frame)), 2.0)
        except Exception as exc:  # noqa: BLE001 - the barge already stopped speech locally; the hub note is optional
            print(f"[barge] interrupt not delivered: {exc}")

    def _speak_and_wait(self, tts, stream, text: str) -> None:
        tts.speak(text)
        self._wait_and_flush(tts, stream)

    async def _active_loop(
        self, stream, vad, transcriber: Transcriber, tts: TTS
    ) -> PipelineState:
        """One wake = one session = one privacy mic event (see ``_active_session``)."""
        self._mic = {"len": 0, "turn": False, "off": False}
        try:
            return await self._active_session(stream, vad, transcriber, tts)
        finally:
            self._emit_mic_event()

    @contextlib.asynccontextmanager
    async def _legacy_ws(self):
        """Connect-per-wake fallback (no pre-connected link)."""
        import websockets  # type: ignore

        async with websockets.connect(self.hub_url, ping_interval=None) as ws:
            token = (await self.hub_token_provider()) if self.hub_token_provider else self.hub_token
            if token:
                await ws.send(json.dumps({"type": "auth", "token": token}))
            print("[session] connected to hub")
            yield ws

    @contextlib.asynccontextmanager
    async def _linked_ws(self):
        """Pre-connected link: the socket already exists, a wake only attaches to it."""
        await self.link.attach()
        try:
            yield None
        finally:
            await self.link.release()

    async def _hub_turn(self, text: str, tts: TTS, ws) -> bool:
        """Deliver one transcript; every outcome is audible (earcon and/or a local line)."""
        if self.link is None:
            return await self._send_and_speak(text, tts, ws)
        out = await self.link.submit(text)
        if out.earcon:
            self.earcons.play(out.earcon)
        if out.speech:
            tts.speak(out.speech)  # local canned line: no hub round trip
        if out.kind in ("sent", "ack"):
            return await self._send_and_speak(text, tts, out.ws, already_sent=True, early=out.early)
        return False

    async def _active_session(
        self, stream, vad, transcriber: Transcriber, tts: TTS
    ) -> PipelineState:
        """Active listening mode: hold one WS connection for the whole session.

        Returns SLEEPING on: stop phrase, timeout, or a second hub failure (the first one keeps the
        session open for one follow-up).
        """
        last_speech_time = self._now()
        errors_left = 1

        try:
            async with (self._legacy_ws() if self.link is None else self._linked_ws()) as ws:
                while True:
                    # Check timeout: 30 s of no new speech
                    if self._now() - last_speech_time > self.active_session_timeout:
                        print(f"[session] timeout ({self.active_session_timeout}s no speech)")
                        # R3-01: falling asleep is an earcon, not a spoken line (spoken only with no speaker wired).
                        if self.earcons.play("end"):
                            self._wait_and_flush(tts, stream)
                        else:
                            self._speak_and_wait(tts, stream, "Okay, going back to sleep")
                        return PipelineState.SLEEPING

                    # Record one utterance with VAD
                    if self.partial_emitter is not None:
                        # The recording loop blocks: run it off the event loop so partials can be sent meanwhile.
                        self._loop = asyncio.get_running_loop()
                        audio = await self._loop.run_in_executor(None, self._record_utterance, stream, vad)
                    else:
                        audio = self._record_utterance(stream, vad)
                    if audio is None:
                        # VAD timeout (5 s no speech detected)
                        continue

                    last_speech_time = self._now()
                    self.earcons.play("end")  # end of listening

                    # Transcribe
                    dur_s = len(audio) / SAMPLE_RATE
                    print(f"[transcribe] processing {dur_s:.1f}s clip...", end=" ", flush=True)
                    t0 = time.perf_counter()
                    text = transcriber.transcribe(audio).strip()
                    print(f"({(time.perf_counter() - t0) * 1000:.0f} ms)")
                    if text and self.eou_extend_enabled and ends_mid_clause(text, self.eou_words):
                        # VO-03: stopped mid-clause: give the speaker a bounded extra moment to finish.
                        if self.partial_emitter is not None:
                            self._loop = asyncio.get_running_loop()
                            text, audio = await self._loop.run_in_executor(
                                None, self._maybe_extend, text, audio, stream, vad, transcriber)
                        else:
                            text, audio = self._maybe_extend(text, audio, stream, vad, transcriber)
                        text = text.strip()
                    if not text:
                        print("(empty transcript)")
                        continue
                    print(f'You: "{text}"')
                    self._mic["len"] += len(text)

                    # A barge that was only "stop"/"wait"/"hey iris": already acted on (TTS stopped); keep listening.
                    barge_word, self._barge_word = self._barge_word, None
                    if barge_word and " ".join(_normalize(text)) in _BARGE_ONLY_WORDS:
                        print(f"[barge] '{text}' consumed; listening")
                        continue

                    # Check for stop phrase
                    if is_stop_phrase(text, self.stop_phrases):
                        print("[session] stop phrase detected")
                        self._speak_and_wait(tts, stream, "Goodbye")
                        return PipelineState.SLEEPING

                    # Send to hub and collect response over the shared connection
                    self._mic["turn"] = True
                    ok = await self._hub_turn(text, tts, ws)
                    if not ok:
                        if errors_left <= 0:
                            print("[session] hub error, returning to sleep")
                            return PipelineState.SLEEPING
                        errors_left -= 1  # keep the session open for one follow-up
                        print("[session] hub error, staying open for one follow-up")
                    # Don't record our own reply (but listen for a barge while it plays); restart the idle clock after it.
                    if self.partial_emitter is not None or self.link is not None:
                        self._loop = asyncio.get_running_loop()
                        barge = await self._loop.run_in_executor(
                            None, self._speak_listening, tts, stream, vad, transcriber)
                    else:
                        barge = self._speak_listening(tts, stream, vad, transcriber)
                    if barge is not None:
                        await self._send_barge_interrupt(ws, self._last_barge_spoken)
                    last_speech_time = self._now()

        except EOFError:
            raise  # offline file stream exhausted: let the harness stop the loop
        except Exception as exc:
            print(f"[session] WS error: {exc}")
            self.earcons.play("error")  # never silent after a wake
            return PipelineState.SLEEPING

    def _record_utterance(self, stream, vad) -> "np.ndarray | None":
        """Record until post-speech silence; return float32 audio or None."""
        seed, self._barge_seed = self._barge_seed, None
        frames: list[np.ndarray] = list(seed) if seed else []
        pre_roll: collections.deque = collections.deque(maxlen=PRE_ROLL_FRAMES)
        emitter = self.partial_emitter
        if emitter is not None:
            emitter.start()

        try:
            return self._record_loop(stream, vad, frames, pre_roll, emitter, speech_started=bool(seed))
        finally:
            if emitter is not None:
                emitter.finish()  # partial audio and words never outlive the utterance

    def _eou_frames(self) -> int:
        """VO-03: extra VAD frames to wait after a mid-clause transcript (0 = off / cap already reached)."""
        if not self.eou_extend_enabled:
            return 0
        return extension_frames(self.silence_cutoff_frames * VAD_FRAME_MS, self.eou_extend_ms, self.eou_extend_cap_ms)

    def _extend_utterance(self, stream, vad) -> "np.ndarray | None":
        """Wait up to ``_eou_frames()`` more frames for speech to resume; return the extra audio or None.

        Never waits when the recording already ended on the hard record cap. If speech resumes the normal
        silence cutoff applies again to the continuation.
        """
        if self._last_tail_silence_ms > self.silence_cutoff_frames * VAD_FRAME_MS:
            return None  # the recording did not end on the normal cutoff (hard cap): the user is long done
        budget = self._eou_frames()
        frames: list = []
        try:
            for _ in range(budget):
                raw, _ = stream.read(VAD_FRAME_SAMPLES)
                raw_bytes = bytes(raw)
                if vad.is_speech(raw_bytes, SAMPLE_RATE):
                    frames = [np.frombuffer(raw_bytes, dtype=np.int16).copy()]
                    return self._record_loop(stream, vad, frames, collections.deque(maxlen=PRE_ROLL_FRAMES),
                                             None, speech_started=True)
        except EOFError:
            return None  # offline stream ended: keep what we already have; the next record raises as usual
        return None

    def _maybe_extend(self, text: str, audio, stream, vad, transcriber):
        """VO-03: ``(text, audio)`` after an optional bounded extension; unchanged if nothing more was said."""
        more = self._extend_utterance(stream, vad)
        if more is None:
            return text, audio
        combined = np.concatenate([audio, more])
        print(f"[eou] mid-clause '{text}': speech resumed, re-transcribing {len(combined) / SAMPLE_RATE:.1f}s")
        return transcriber.transcribe(combined).strip(), combined

    def _record_loop(self, stream, vad, frames, pre_roll, emitter, speech_started: bool = False) -> "np.ndarray | None":
        silence_count = 0
        total = 0
        self._last_tail_silence_ms = 0
        while total < MAX_RECORD_FRAMES:
            raw, _ = stream.read(VAD_FRAME_SAMPLES)
            raw_bytes = bytes(raw)
            is_speech = vad.is_speech(raw_bytes, SAMPLE_RATE)
            total += 1
            if emitter is not None:
                emitter.feed(np.frombuffer(raw_bytes, dtype=np.int16), is_speech)

            if is_speech:
                if not speech_started:
                    frames.extend(pre_roll)
                    pre_roll.clear()
                speech_started = True
                silence_count = 0
                frames.append(np.frombuffer(raw_bytes, dtype=np.int16).copy())
            elif speech_started:
                silence_count += 1
                frames.append(np.frombuffer(raw_bytes, dtype=np.int16).copy())
                if silence_count >= self.silence_cutoff_frames:
                    self._last_tail_silence_ms = silence_count * VAD_FRAME_MS
                    break
            else:
                pre_roll.append(np.frombuffer(raw_bytes, dtype=np.int16).copy())
                if total > (5_000 // VAD_FRAME_MS):
                    # No speech in first 5 s — bail out.
                    break

        if total >= MAX_RECORD_FRAMES:
            self._last_tail_silence_ms = HARD_CAP_MS + 1  # hit the hard record cap: never extend
        if len(frames) < MIN_SPEECH_FRAMES:
            return None

        audio_i16 = np.concatenate(frames)
        return audio_i16.astype(np.float32) / 32_768.0

    async def _send_and_speak(self, text: str, tts: TTS, ws, *, already_sent: bool = False,
                              early: tuple = ()) -> bool:
        """Send text to hub over shared WS, stream response, speak aloud. Return success.

        ``already_sent``/``early``: the link sent the message and may have read frames ahead of its ack.
        """
        try:
            t_send = time.perf_counter()
            if not already_sent:
                await ws.send(json.dumps({"type": "message", "text": text, "origin": "voice"}))
            response_text = ""
            first_token = True
            finished = False

            async for raw_msg in _Chain(early, ws):
                msg = json.loads(raw_msg)
                mtype = msg.get("type")
                if mtype == "token":
                    if first_token:
                        ttft = (time.perf_counter() - t_send) * 1000
                        print(f"IRIS: [first token {ttft:.0f} ms] ", end="", flush=True)
                        first_token = False
                    token = msg["text"]
                    print(token, end="", flush=True)
                    response_text += token
                elif mtype == "confirm_required":
                    # Spoken requests that touch anything risky wait for an on-screen approval.
                    # Never approve by voice: a recording in the room could say "yes" too.
                    print("[hub] action needs approval on screen")
                    response_text += " That needs your approval on screen."
                elif mtype == "progress":
                    # NF-17: one short spoken line while a slow tool runs ("Checking your calendar.").
                    line = str(msg.get("text") or "").strip()
                    if line:
                        print(f"[progress] {line}")
                        tts.speak(line)
                elif mtype == "off_record":
                    self._mic["off"] = bool(msg.get("enabled"))
                elif mtype == "repair":
                    # NF-15: the hub answered a correction ("slower", "stop") without a model call.
                    action = msg.get("action")
                    factor = msg.get("rate_factor")
                    if isinstance(factor, (int, float)) and not isinstance(factor, bool) and factor > 0:
                        self._rate_factor = min(max(self._rate_factor * float(factor), 0.5), 2.0)
                        setter = getattr(tts, "set_rate", None)
                        if callable(setter):
                            setter(int(self.tts_rate * self._rate_factor))
                    if action == "stop":
                        stop = getattr(tts, "stop", None)
                        if callable(stop):
                            stop()
                        response_text = ""
                    elif action == "show" and msg.get("text"):
                        print(f"\n[show] {msg['text']}")
                elif mtype == "error":
                    err = str(msg.get("text", ""))
                    print(f"\n[hub error] {err}")
                    # Errors are spoken, never silence (NF-17).
                    self.earcons.play("error")
                    tts.speak("Sorry. " + (clean_for_speech(err)[:160] or "Something went wrong."))
                    return False
                elif mtype == "done":
                    total_ms = (time.perf_counter() - t_send) * 1000
                    print(f"\n[hub] total {total_ms:.0f} ms, {len(response_text)} chars")
                    finished = True
                    break

            if not finished and not response_text:
                # The socket ended mid-turn with nothing to say: an earcon, never silence.
                print("\n[voice] hub closed the turn without an answer")
                self.earcons.play("error")
                if self.link is not None:
                    self.link.mark_down()
                return False

            if response_text:
                response_text = self._adapt_output(response_text, tts)
                t_tts = time.perf_counter()
                tts.speak(response_text)
                print(f"[tts] synthesis queued ({(time.perf_counter() - t_tts) * 1000:.0f} ms to queue)")

            return True
        except Exception as exc:
            print(f"\n[voice] send error: {exc}")
            self.earcons.play("error")  # never silent after a wake
            if self.link is not None:
                self.link.mark_down()
            return False
