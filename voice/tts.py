"""Kokoro ONNX TTS wrapper — speaks text in a daemon thread so it doesn't block.

Model files must be placed in voice/models/:
  kokoro-v1.0.onnx
  voices-v1.0.bin

Download from: https://github.com/thewh1teagle/kokoro-onnx/releases
"""
import re
import threading
import time
from pathlib import Path

import numpy as np
import sounddevice as sd


_DEFAULT_MODEL = Path(__file__).parent / "models" / "kokoro-v1.0.onnx"
_DEFAULT_VOICES = Path(__file__).parent / "models" / "voices-v1.0.bin"


_FENCE = re.compile(r"```.*?```", re.DOTALL)
_LINK = re.compile(r"\[([^\]]+)\]\([^)]*\)")
_URL = re.compile(r"https?://\S+")
_EMOJI = re.compile(r"[\U0001F000-\U0001FAFF\u2600-\u27BF\uFE00-\uFE0F\u200D\u2B00-\u2BFF]")


# R3-10b: owner-typed pronunciations ("say it like this"), {written: spoken}. Set by the hub's TTS (from its
# lexicon) or by a voice client that fetched them; applied as plain text substitution, so what Kokoro's G2P
# receives contains the owner's spoken form (testable without audio).
_PRONUNCIATIONS: dict[str, str] = {}
_pron_re: re.Pattern | None = None

_ONES = ["zero", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten", "eleven", "twelve",
         "thirteen", "fourteen", "fifteen", "sixteen", "seventeen", "eighteen", "nineteen"]
_TENS = {2: "twenty", 3: "thirty", 4: "forty", 5: "fifty", 6: "sixty", 7: "seventy", 8: "eighty", 9: "ninety"}
# Course codes: 2-5 capital letters then a 3- or 4-digit number ("MATH 2414", "CS101"). Not a year or a quantity.
_COURSE = re.compile(r"\b([A-Z]{2,5}) ?(\d{3,4})\b")


def set_pronunciations(mapping: dict | None) -> None:
    """Replace the pronunciation map. Keys and values must be non-empty short strings; anything else is dropped."""
    global _PRONUNCIATIONS, _pron_re
    clean = {k.strip(): " ".join(v.split()) for k, v in (mapping or {}).items()
             if isinstance(k, str) and isinstance(v, str) and k.strip() and v.strip() and len(k) <= 80 and len(v) <= 80}
    _PRONUNCIATIONS = clean
    keys = sorted(clean, key=len, reverse=True)
    _pron_re = re.compile(r"(?<![A-Za-z0-9])(" + "|".join(re.escape(k) for k in keys) + r")(?![A-Za-z0-9])", re.I) if keys else None


def load_pronunciations(hub_url: str, token: str | None, *, opener=None, timeout: float = 3.0) -> bool:
    """Voice client: fetch the owner's pronunciations from the hub and install them. Never raises: with no hub (or
    an old hub) the built-in course-code rule still applies. True when a map was installed."""
    import json
    import urllib.request
    from urllib.parse import urlsplit
    try:
        u = urlsplit(hub_url)
        base = f"{'https' if u.scheme in ('wss', 'https') else 'http'}://{u.netloc}"
        req = urllib.request.Request(base + "/api/lexicon/pronunciations",
                                     headers={"Authorization": f"Bearer {token}"} if token else {})
        with (opener or urllib.request.urlopen)(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        set_pronunciations(data.get("pronunciations") if isinstance(data, dict) else None)
        return True
    except Exception as exc:  # noqa: BLE001 - pronunciations are a nicety
        print(f"[tts] pronunciations not loaded: {exc}")
        return False


def _two_digits(n: int) -> str:
    if n < 20:
        return _ONES[n]
    return _TENS[n // 10] + ("-" + _ONES[n % 10] if n % 10 else "")


def _course_number(digits: str) -> str:
    """"2414" -> "twenty-four fourteen"; "2401" -> "twenty-four oh one"; "1300" -> "thirteen hundred";
    "2000" -> "two thousand"; "101" -> "one oh one"."""
    if len(digits) == 4:
        if digits[1:] == "000":
            return _ONES[int(digits[0])] + " thousand"
        hi, lo = int(digits[:2]), int(digits[2:])
        if lo == 0:
            return _two_digits(hi) + " hundred"
        return _two_digits(hi) + " " + (("oh " + _ONES[lo]) if lo < 10 else _two_digits(lo))
    return " ".join("oh" if d == "0" else _ONES[int(d)] for d in digits)


def apply_lexicon(text: str) -> str:
    """Owner pronunciations first (exact term, case-insensitive), then the course-code reading rule."""
    if _pron_re is not None:
        text = _pron_re.sub(lambda m: _PRONUNCIATIONS.get(m.group(1)) or next(
            (v for k, v in _PRONUNCIATIONS.items() if k.lower() == m.group(1).lower()), m.group(1)), text)
    return _COURSE.sub(lambda m: f"{m.group(1)} {_course_number(m.group(2))}", text)


def clean_for_speech(text: str) -> str:
    """Strip markup an LLM reply carries that Kokoro would read out literally
    (measured: '**Bold**' -> 'asterisk historic bold asterisk', emoji -> 'grinning
    face', URLs garbled). Returns '' if nothing speakable is left."""
    text = _FENCE.sub(" code block. ", text)
    text = _LINK.sub(r"\1", text)
    text = _URL.sub("link", text)
    text = _EMOJI.sub("", text)
    text = re.sub(r"^\s{0,3}#{1,6}\s*", "", text, flags=re.MULTILINE)  # headings
    text = re.sub(r"^\s*[-*+]\s+", "", text, flags=re.MULTILINE)  # bullets
    text = re.sub(r"[*_`~|>]+", "", text)  # emphasis / code / table / quote marks
    text = apply_lexicon(text)
    return re.sub(r"\s+", " ", text).strip()


class TTS:
    """Text-to-speech wrapper using Kokoro ONNX.

    Speaks text asynchronously in a background thread so audio playback
    doesn't block the voice pipeline or VAD recording.
    """

    def __init__(
        self,
        rate: int = 175,
        volume: float = 0.9,
        voice: str = "af_heart",
        model_path: str | None = None,
        voices_path: str | None = None,
    ) -> None:
        self._speed = rate / 175.0  # 175 WPM baseline → 1.0x
        self._volume = volume
        self._voice = voice
        self._model_path = str(model_path or _DEFAULT_MODEL)
        self._voices_path = str(voices_path or _DEFAULT_VOICES)
        self._kokoro = None
        self._lock = threading.Lock()
        self._gen_lock = threading.Lock()
        self._play_lock = threading.Lock()
        self._idle = threading.Condition()
        self._pending = 0
        self._generation = 0
        # P02b barge-in: what is playing right now (16 kHz reference for the echo floor) and how much was spoken.
        self._now: dict | None = None
        self._spoken_done = 0

    def _load(self) -> None:
        """Lazy-load Kokoro model on first use."""
        if self._kokoro is not None:
            return
        from kokoro_onnx import Kokoro  # type: ignore
        self._kokoro = Kokoro(self._model_path, self._voices_path)

    def synthesize(self, text: str):
        """Synthesize text to (float32 samples, sample_rate), or None if the
        text has nothing speakable (empty, punctuation/emoji only).

        Blocking and playback-free, so it can be used offline (tests, loopback
        measurements) without an audio device.
        """
        text = clean_for_speech(text or "")
        if not re.search(r"[A-Za-z0-9]", text):
            return None
        with self._lock:
            self._load()
            try:
                samples, sample_rate = self._kokoro.create(
                    text,
                    voice=self._voice,
                    speed=self._speed,
                    lang="en-us",
                )
            except ValueError as exc:
                # kokoro raises ValueError("Nothing to synthesize") when the
                # phonemizer yields no phonemes (e.g. "...", emoji-only text).
                print(f"[tts] skipped unspeakable text: {exc}")
                return None
        samples = np.clip(np.asarray(samples, dtype=np.float32) * self._volume, -1.0, 1.0)
        return samples, sample_rate

    def set_rate(self, rate: int) -> None:
        """Change speaking speed for later utterances (175 = 1.0x), e.g. after "slower"."""
        self._speed = min(max(rate, 80), 400) / 175.0

    def set_volume(self, volume: float) -> None:
        """Change playback gain (0..1) for later utterances (adaptive output: quiet hours, room noise)."""
        self._volume = min(max(float(volume), 0.0), 1.0)

    def speak(self, text: str) -> None:
        """Speak text. Returns immediately; audio plays in background thread."""
        with self._gen_lock:
            gen = self._generation
        with self._idle:
            self._pending += 1

        def _run():
            try:
                # One utterance at a time: sd.play() cuts off whatever is playing.
                with self._play_lock:
                    with self._gen_lock:
                        if gen != self._generation:
                            return  # stop() arrived while this was queued
                    result = self.synthesize(text)
                    if result is None:
                        return
                    with self._gen_lock:
                        if gen != self._generation:
                            return  # stop() arrived while synthesizing
                    samples, sample_rate = result
                    chars = len(clean_for_speech(text or ""))
                    self._begin_playback(samples, sample_rate, chars)
                    try:
                        sd.play(samples, sample_rate)
                        sd.wait()
                    finally:
                        self._end_playback()
            except Exception as exc:  # audio device / model errors must not kill the thread silently
                print(f"[tts] speak failed: {exc}")
            finally:
                with self._idle:
                    self._pending -= 1
                    self._idle.notify_all()

        threading.Thread(target=_run, daemon=True).start()

    # ---- P02b: playback reference for the barge detector (the pipeline never sees the audio device) -------------
    def _begin_playback(self, samples, sample_rate: int, chars: int) -> None:
        a = np.asarray(samples, dtype=np.float32)
        if sample_rate != 16_000 and len(a):
            n16 = max(1, int(round(len(a) * 16_000 / sample_rate)))
            a = np.interp(np.linspace(0, len(a) - 1, n16), np.arange(len(a)), a).astype(np.float32)
        self._now = {"pb": a, "t0": time.monotonic(), "chars": int(chars)}

    def _end_playback(self) -> None:
        now, self._now = self._now, None
        if now is not None:
            with self._idle:
                self._spoken_done += now["chars"]

    def is_speaking(self) -> bool:
        """True while any utterance is queued, synthesizing or playing."""
        with self._idle:
            return self._pending > 0

    def playback_frame(self, n: int = 320) -> np.ndarray:
        """The ``n`` 16 kHz samples IRIS is emitting right now (zeros when nothing is playing)."""
        now = self._now
        out = np.zeros(n, dtype=np.float32)
        if now is None:
            return out
        pos = int((time.monotonic() - now["t0"]) * 16_000)
        seg = now["pb"][pos:pos + n]
        out[:len(seg)] = seg
        return out

    def reset_spoken(self) -> None:
        """Call when a new reply starts: ``spoken_chars`` counts from here."""
        with self._idle:
            self._spoken_done = 0

    def spoken_chars(self) -> int:
        """Characters (of the speakable text) that have actually been played since ``reset_spoken``."""
        with self._idle:
            done = self._spoken_done
        now = self._now
        if now is not None and len(now["pb"]):
            frac = min(1.0, max(0.0, (time.monotonic() - now["t0"]) * 16_000 / len(now["pb"])))
            done += int(now["chars"] * frac)
        return done

    def wait_idle(self, timeout: float | None = None) -> bool:
        """Block until every queued utterance has finished (or been dropped).

        The pipeline uses this so it never records its own voice. Returns False
        on timeout.
        """
        with self._idle:
            return self._idle.wait_for(lambda: self._pending == 0, timeout)

    def stop(self) -> None:
        """Stop any ongoing speech and drop utterances still queued/synthesizing."""
        with self._gen_lock:
            self._generation += 1
        sd.stop()
