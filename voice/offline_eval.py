"""Shared helpers for offline voice evaluation (loopback WER, pipeline scenarios).

Imported by ``scripts/voice_loopback.py`` and ``tests/test_voice_offline.py``.
"""
from __future__ import annotations

import re
import time
from pathlib import Path

import numpy as np

from voice.offline import (
    FakeHub,
    FileStream,
    RecordingTTS,
    Scenario,
    SpyTranscriber,
    VirtualClock,
    resample_to_16k,
    run_pipeline,
    to_pcm16,
)

MODELS_DIR = Path(__file__).parent / "models"

# (text) - includes numbers, names, commands.
SENTENCES: list[str] = [
    "Open notepad.",
    "Set a timer for ten minutes.",
    "What is the weather like in Seattle tomorrow?",
    "Remind me to call Dr. Patel at three thirty.",
    "Turn off the lights in the living room.",
    "What is fifteen percent of two hundred and forty?",
    "Play some music by Taylor Swift.",
    "How much memory is my computer using right now?",
    "Send a message to Jennifer saying I will be late.",
    "Search the web for the best Italian restaurants nearby.",
    "What time is my meeting with Alexander on Friday?",
    "Create a new folder called project notes on the desktop.",
    "Read me the last email from Michael.",
    "Start a stopwatch.",
    "How do you spell necessary?",
    "Add milk, eggs and bread to my shopping list.",
    "The quick brown fox jumps over the lazy dog.",
    "What is the capital of Australia?",
    "Wake me up at six forty five tomorrow morning.",
    "Take a screenshot and save it to my documents folder.",
]

_ONES = ("zero one two three four five six seven eight nine ten eleven twelve thirteen "
         "fourteen fifteen sixteen seventeen eighteen nineteen").split()
_TENS = "_ _ twenty thirty forty fifty sixty seventy eighty ninety".split()


def number_to_words(n: int) -> str:
    if n < 20:
        return _ONES[n]
    if n < 100:
        return _TENS[n // 10] + ("" if n % 10 == 0 else " " + _ONES[n % 10])
    if n < 1000:
        rest = "" if n % 100 == 0 else " and " + number_to_words(n % 100)
        return _ONES[n // 100] + " hundred" + rest
    if n < 1_000_000:
        rest = "" if n % 1000 == 0 else " " + number_to_words(n % 1000)
        return number_to_words(n // 1000) + " thousand" + rest
    return str(n)


def normalize_text(text: str, numbers: bool = True) -> list[str]:
    """Lowercase, strip punctuation; optionally spell out digits ('10' -> 'ten')."""
    text = text.lower().replace("’", "'").replace("%", " percent ")
    text = re.sub(r"(\d+):(\d+)", r"\1 \2", text)
    text = re.sub(r"(?<=\d),(?=\d{3})", "", text)
    text = re.sub(r"[^a-z0-9'\s]", " ", text)
    words: list[str] = []
    for w in text.split():
        if numbers and w.isdigit():
            words.extend(number_to_words(int(w)).replace(" and ", " ").split())
        else:
            words.append(w)
    # "dr" / "doctor" and friends are legitimate spoken-form variants.
    aliases = {"doctor": "dr", "okay": "ok"}
    return [aliases.get(w, w) for w in words if w != "and"]


def edit_distance(ref: list[str], hyp: list[str]) -> int:
    prev = list(range(len(hyp) + 1))
    for i, r in enumerate(ref, 1):
        cur = [i]
        for j, h in enumerate(hyp, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (r != h)))
        prev = cur
    return prev[-1]


def wer(ref: str, hyp: str, numbers: bool = True) -> tuple[int, int]:
    """Return (word errors, reference word count)."""
    r, h = normalize_text(ref, numbers), normalize_text(hyp, numbers)
    return edit_distance(r, h), len(r)


def models_available() -> bool:
    return (MODELS_DIR / "kokoro-v1.0.onnx").exists() and (MODELS_DIR / "voices-v1.0.bin").exists()


_tts = None


def get_tts(voice: str = "af_heart"):
    """Shared voice.tts.TTS (volume 1.0) for offline synthesis."""
    global _tts
    from voice.tts import TTS

    if _tts is None:
        _tts = TTS(volume=1.0, voice=voice)
    return _tts


def synth16k(text: str, voice: str = "af_heart") -> np.ndarray:
    """Kokoro -> float32 16 kHz mono. Raises if nothing speakable."""
    tts = get_tts()
    tts._voice = voice
    out = tts.synthesize(text)
    if out is None:
        raise ValueError(f"nothing to synthesize for {text!r}")
    samples, sr = out
    return resample_to_16k(samples, sr)


def make_vad(aggressiveness: int = 3):
    import webrtcvad

    return webrtcvad.Vad(aggressiveness)


def wake_model_available() -> bool:
    """True if the trained "hey iris" model (voice/models/iris.onnx) is present."""
    from voice.pipeline import DEFAULT_WAKE_MODEL

    return DEFAULT_WAKE_MODEL.is_file()


def make_oww(model: str | None = None):
    """openWakeWord Model for the "hey iris" model; raises if the file is missing."""
    from openwakeword.model import Model

    from voice.pipeline import resolve_wake_model

    path = resolve_wake_model(model)
    if not path.is_file():
        raise FileNotFoundError(f"No wake-word model found at {path} - see docs/voice/wakeword.md")
    return Model(wakeword_models=[str(path)], inference_framework="onnx")


def make_pipeline(hub_url: str, clock: VirtualClock, **cfg):
    from voice.pipeline import Pipeline

    base = {"hub_url": hub_url, "wake_word_model": "voice/models/iris.onnx",
            "stop_phrases": ["stop", "goodbye", "that's all", "sleep", "nevermind iris"],
            "active_session_timeout_seconds": 30}
    base.update(cfg)
    p = Pipeline(base)
    p.clock = clock
    return p


async def run_scenario(scn: Scenario, transcriber, *, reply=lambda t: f"You said {t}.",
                       send_audio: bool = False, echo: dict | None = None, **cfg) -> dict:
    """Run the real Pipeline over a recording against a local FakeHub."""
    clock = VirtualClock()
    stream = FileStream(scn.build(), clock)
    tts = RecordingTTS(stream=stream, echo={k: to_pcm16(v) for k, v in (echo or {}).items()}, realtime=True)
    oww, vad = make_oww(), make_vad()
    spy = SpyTranscriber(transcriber) if not hasattr(transcriber, "clips") else transcriber
    t0 = time.perf_counter()
    async with FakeHub(reply=reply, send_audio=send_audio) as hub:
        pipeline = make_pipeline(hub.url, clock, **cfg)
        await run_pipeline(pipeline, stream, oww, vad, spy, tts)
    return {
        "hub_messages": hub.messages,
        "connections": hub.connections,
        "tts": tts.events,
        "tts_texts": tts.texts,
        "clips_s": [len(c) / 16000 for c in spy.clips],
        "transcripts": getattr(spy, "results", None),
        "asr_ms": getattr(spy, "latencies_ms", None),
        "audio_s": stream.elapsed_s,
        "wall_s": time.perf_counter() - t0,
        "discarded_s": stream.discarded_samples / 16000,
        "stream": stream,
    }
