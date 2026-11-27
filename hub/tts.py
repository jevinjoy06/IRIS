"""Server-side TTS synthesis using Kokoro ONNX.

Unlike voice/tts.py (which plays audio locally for the standalone voice
pipeline), this returns WAV bytes so the hub can stream synthesized speech to
any connected client over the WebSocket — one shared voice for every client
(desktop, laptop, dashboard) instead of each device needing its own copy of
the ~350MB model.
"""
import io
import re
import threading
import wave
from pathlib import Path

_MODEL = Path(__file__).parent.parent / "voice" / "models" / "kokoro-v1.0.onnx"
_VOICES = Path(__file__).parent.parent / "voice" / "models" / "voices-v1.0.bin"

_kokoro = None
_load_lock = threading.Lock()
MAX_CHARS = 1500


def available() -> bool:
    return _MODEL.exists() and _VOICES.exists()


def _load():
    global _kokoro
    with _load_lock:
        if _kokoro is None:
            from kokoro_onnx import Kokoro  # type: ignore
            _kokoro = Kokoro(str(_MODEL), str(_VOICES))
        return _kokoro


def synthesize_wav(text: str, voice: str = "af_heart", speed: float = 1.0) -> bytes:
    """Synthesize text to 16-bit PCM WAV bytes. Blocking — call via an executor.

    Markup/emoji/URLs are stripped first and the text is capped at MAX_CHARS.
    Nothing speakable -> b"" (callers skip sending empty audio).
    """
    from voice.tts import clean_for_speech, set_pronunciations
    try:  # R3-10b: the owner's "say it like this" entries; a lexicon fault must never silence a reply
        from hub import lexicon
        set_pronunciations(lexicon.pronunciations())
    except Exception as exc:  # noqa: BLE001
        print(f"[tts] pronunciations unavailable: {exc}", flush=True)
    text = clean_for_speech(text or "")[:MAX_CHARS]
    if not re.search(r"[A-Za-z0-9]", text):
        return b""
    import numpy as np  # lazy: numpy is a voice dep, not needed by the hub unless TTS is used
    kokoro = _load()
    samples, sample_rate = kokoro.create(text, voice=voice, speed=speed, lang="en-us")
    pcm = (np.clip(samples, -1.0, 1.0) * 32767).astype(np.int16)

    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(pcm.tobytes())
    return buf.getvalue()
