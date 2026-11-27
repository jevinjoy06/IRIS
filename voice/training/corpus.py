"""Shared definitions for the "hey iris" wake-word corpus: texts, splits, augmentation.

Used by build_corpus.py (Kokoro synthesis), train_iris.py (feature building + training),
eval_iris.py (held-out evaluation) and scripts/voice_loopback.py.

Design decisions
----------------
* The wake phrase is "hey iris". The bare word "iris", "hi iris", "okay iris", "hey irish",
  "hey siri" ... are all NEGATIVES.
* Splits are by VOICE (and by noise FILE), never by clip, so held-out numbers are not leaky.
* Other assistants' wake phrases are generated from NAMES below so they stay hard negatives
  without the repo listing any other product's wake model as a feature.
"""
from __future__ import annotations

import json
import math
import re
import wave
from pathlib import Path

import numpy as np

SAMPLE_RATE = 16_000
VOICE_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = Path(__file__).resolve().parent / "data"
RAW_DIR = DATA_DIR / "raw"
USER_DIR = DATA_DIR / "user"
DATASETS_DIR = Path.home() / "tools" / "datasets"
SPEECH_COMMANDS_DIR = DATASETS_DIR / "speech_commands_v0.02"

# ---------------------------------------------------------------------------
# Voice split (by speaker). Deterministic and explicit so tests/evals can rely on it.
# 6 English + 4 non-English Kokoro voices (accented English) are held out.
# ---------------------------------------------------------------------------
HELDOUT_VOICES = [
    "af_sarah", "af_river", "am_eric", "am_onyx", "bf_alice", "bm_lewis",
    "ef_dora", "hm_psi", "jf_alpha", "zm_yunxi",
]
# Dev voices: used for epoch selection during training (never for the final report).
DEV_VOICES = ["af_bella", "am_michael", "bm_daniel", "pf_dora"]
ENGLISH_PREFIXES =("af_", "am_", "bf_", "bm_")


def is_english_voice(voice: str) -> bool:
    return voice.startswith(ENGLISH_PREFIXES)


# Noise files (Speech Commands _background_noise_) split by FILE.
HELDOUT_NOISE_FILES = ["exercise_bike.wav", "dude_miaowing.wav"]

# ---------------------------------------------------------------------------
# Texts
# ---------------------------------------------------------------------------
# Wake-phrase renditions. Each is the wake phrase ALONE; a command is appended later (in
# audio) so the end of the wake word is always known.
POSITIVE_TEXTS = [
    "hey iris", "Hey Iris.", "hey, iris", "Hey Iris!", "hey iris?", "Hey, Iris.",
    "okay hey iris", "hey Iris", "Hey iris...",
]

# Names for "hey <name>" confusables: other assistants and iris-like words.
CONFUSABLE_NAMES = [
    "siri", "google", "alexa", "cortana", "bixby", "computer", "marvin", "jarvis",
    "irish", "irises", "iran", "idris", "sirius", "virus", "curious", "paris", "mirror",
    "harris", "ira", "iris-scan", "lyris", "cirrus", "iris's", "arizona",
]
CONFUSABLE_TEXTS = (
    [f"hey {n}" for n in CONFUSABLE_NAMES]
    + [f"okay {n}" for n in ("google", "computer", "siri")]
    + [
        # "iris" without "hey": by design these must NOT wake.
        "iris", "Iris.", "iris?", "hi iris", "hello iris", "okay iris", "yo iris", "dear iris",
        "thank you iris", "goodbye iris", "iris what time is it", "iris set a timer",
        "hey", "hey there", "hey you", "hey hey", "hey is", "hey Mary", "hey Chris", "hey Eric",
        "hey Ellis", "hey Alice", "hey Dennis", "hey is this working", "hey I rest", "they iris",
        "hay iris", "hey, I'm tired", "hey it is", "a rice", "eyes", "irish coffee",
    ]
)

# Ordinary sentences, including the word "iris" mid-sentence in unrelated talk.
SENTENCE_TEXTS = [
    "my iris is blue", "The iris of the eye controls how much light gets in.",
    "She planted irises along the garden fence.", "Iris recognition is used on some phones.",
    "My sister's name is Iris and she lives in Denver.", "The iris flower blooms in late spring.",
    "I read a book about Iris Murdoch.", "Vincent van Gogh painted a famous picture of irises.",
    "The doctor looked closely at my iris.", "We named the cat Iris.",
    "Hey, can you pass me the salt?", "Hey, how is it going?", "Hey what's up?",
    "Hey, did you see the game last night?", "Hey, wait for me!", "Hey guys, come look at this.",
    "What time does the store close?", "I think it is going to rain this afternoon.",
    "Can you turn the music down a little?", "I need to pick up the kids at three.",
    "The meeting has been moved to Thursday morning.", "Did you remember to lock the front door?",
    "Let's order a pizza for dinner tonight.", "She said she would call me back tomorrow.",
    "I can't find my keys anywhere.", "The weather has been really nice this week.",
    "He walked down the street with his dog.", "Please send me the report by Friday.",
    "I'm going to the grocery store, do you need anything?", "That movie was much longer than I expected.",
    "We should probably leave in about ten minutes.", "The train to Boston leaves at six fifteen.",
    "I like my coffee with a little bit of milk.", "Our flight was delayed by two hours.",
    "My computer keeps freezing when I open too many tabs.", "Can you believe how expensive gas is?",
    "The kids are playing in the backyard.", "I forgot to pay the electric bill this month.",
    "Remember to water the plants before you leave.", "She is learning to play the violin.",
    "The new restaurant downtown is really good.", "Honestly, I have no idea what happened.",
    "Do you want to go for a walk later?", "It was the best birthday party I have ever been to.",
    "Turn off the lights in the kitchen.", "Open the window, it is getting hot in here.",
    "Set an alarm for seven in the morning.", "Play my favorite playlist.",
    "What is the capital of France?", "How tall is Mount Everest?", "Call mom.",
    "Add eggs and butter to the shopping list.", "Remind me to take out the trash tonight.",
    "What is on my calendar for tomorrow?", "Send a text to Alex saying I am on my way.",
    "Search for flights to Chicago next weekend.", "How do I get to the airport from here?",
    "Read me the news headlines.", "Tell me a joke.", "Pause the video for a second.",
    "Volume up.", "Skip this song.", "Stop the timer.", "Cancel that.", "Never mind.",
    "One two three four five six seven eight nine ten.", "Call 555 0142.",
    "My number is 4 1 5 9 2 6 5 3.", "Three plus five equals eight.", "Twenty twenty six.",
    "Everyone please take a seat and we will get started.", "Welcome back to the show, folks.",
    "Breaking news tonight from the capital.", "And now, the weather forecast for the weekend.",
    "Coming up next, a look at the stock market.", "This is a public service announcement.",
    "The quarterly results exceeded analyst expectations.", "He scored in the final minute of the match.",
    "Ladies and gentlemen, we are now boarding.", "Thanks for calling, please hold the line.",
    "Researchers say the findings could change how we treat the disease.",
    "I want to see a real iris, not a picture.", "Iris and I went to the market together.",
    "Is that an iris or a lily?", "The eye doctor dilated my pupils and checked my iris.",
    "Her middle name is Iris, after her grandmother.", "Isn't that the Greek goddess of the rainbow, Iris?",
    "Siri, what's the weather?", "Alexa, play some jazz.", "Okay Google, set a timer.",
    "Hey Siri, call my wife.", "Hey Google, what's the news?", "Cortana, open my calendar.",
    "Jarvis, run the diagnostics.", "Computer, end program.", "Marvin the paranoid android.",
    "Her irises were a startling shade of green.", "Mirror, mirror on the wall.",
    "I have a serious question about the schedule.", "It was a curious thing to say.",
    "The virus spread quickly through the network.", "We drove through Paris and then Iran.",
    "She was happy to see the lyrics on the screen.", "Are you coming to dinner or not?",
    "I will see you at the park around noon.", "That is a very interesting idea.",
]
# Texts held back from training so the loopback / unit tests use unseen sentences.
HELDOUT_SENTENCES = [
    "Open notepad.", "Set a timer for ten minutes.", "What is the weather like in Seattle tomorrow?",
    "Turn off the lights in the living room.", "The quick brown fox jumps over the lazy dog.",
    "How much memory is my computer using right now?", "What is the capital of Australia?",
    "Play some music by Taylor Swift.", "Create a new folder called project notes on the desktop.",
    "I need to buy iris bulbs for the garden this fall.", "Hey, are you free for lunch tomorrow?",
    "My friend Iris called me yesterday.", "Wake me up at six forty five tomorrow morning.",
    "Hey Siri, play something relaxing.", "Okay, that sounds like a plan.",
    "He said it was a serious problem.", "Take a screenshot and save it to my documents folder.",
    "Read me the last email from Michael.", "Start a stopwatch.", "Search the web for Italian restaurants.",
]

# Speaking speeds Kokoro is asked for (user spec: 0.85-1.2).
SPEEDS = (0.85, 0.95, 1.05, 1.12, 1.2)


# ---------------------------------------------------------------------------
# Audio helpers
# ---------------------------------------------------------------------------
def read_wav_float(path: Path) -> np.ndarray:
    """Any PCM16 WAV -> float32 mono 16 kHz."""
    with wave.open(str(path), "rb") as wf:
        sr, ch, sw = wf.getframerate(), wf.getnchannels(), wf.getsampwidth()
        raw = wf.readframes(wf.getnframes())
    if sw != 2:
        raise ValueError(f"{path}: only 16-bit PCM WAV supported")
    x = np.frombuffer(raw, np.int16).astype(np.float32) / 32768.0
    if ch > 1:
        x = x.reshape(-1, ch).mean(axis=1)
    if sr != SAMPLE_RATE:
        from scipy.signal import resample_poly

        g = math.gcd(SAMPLE_RATE, sr)
        x = resample_poly(x, SAMPLE_RATE // g, sr // g).astype(np.float32)
    return x


def write_wav(path: Path, x: np.ndarray) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    pcm = (np.clip(x, -1, 1) * 32767).astype(np.int16)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(SAMPLE_RATE)
        wf.writeframes(pcm.tobytes())


def speech_bounds(x: np.ndarray, rel_db: float = -38.0, pad_s: float = 0.03) -> tuple[int, int]:
    """(start, end) sample indices of the speech in ``x`` by a smoothed energy envelope."""
    if len(x) == 0:
        return 0, 0
    win = 160
    n = len(x) // win
    if n == 0:
        return 0, len(x)
    env = np.sqrt(np.mean(x[: n * win].reshape(n, win) ** 2, axis=1) + 1e-12)
    thr = max(env.max() * 10 ** (rel_db / 20), 1e-4)
    idx = np.nonzero(env > thr)[0]
    if len(idx) == 0:
        return 0, len(x)
    pad = int(pad_s * SAMPLE_RATE)
    return max(0, idx[0] * win - pad), min(len(x), (idx[-1] + 1) * win + pad)


def trim(x: np.ndarray) -> np.ndarray:
    s, e = speech_bounds(x)
    return x[s:e]


# ---------------------------------------------------------------------------
# Augmentation
# ---------------------------------------------------------------------------
def colored_noise(n: int, rng: np.random.Generator, beta: float | None = None) -> np.ndarray:
    """1/f^beta noise (beta 0 = white, 1 = pink, 2 = brown), unit RMS."""
    beta = rng.uniform(0.0, 2.0) if beta is None else beta
    spec = np.fft.rfft(rng.standard_normal(n))
    f = np.arange(len(spec), dtype=np.float64)
    f[0] = 1.0
    spec = spec / f ** (beta / 2)
    x = np.fft.irfft(spec, n).astype(np.float32)
    return x / (np.sqrt(np.mean(x ** 2)) + 1e-9)


def synthetic_rir(rng: np.random.Generator) -> np.ndarray:
    """Exponentially decaying noise impulse response, RT60 0.1-0.9 s, direct path first."""
    rt60 = rng.uniform(0.1, 0.9)
    n = int(rt60 * SAMPLE_RATE)
    t = np.arange(n) / SAMPLE_RATE
    h = rng.standard_normal(n) * np.exp(-6.9 * t / rt60)
    # air absorption: progressively lowpass the tail
    from scipy.signal import butter, lfilter

    b, a = butter(1, rng.uniform(0.25, 0.8))
    h = lfilter(b, a, h)
    h[0] = 0.0
    direct = rng.uniform(1.0, 3.0) * np.sqrt(np.sum(h ** 2) + 1e-9)
    h = h.astype(np.float32)
    h[int(rng.integers(0, 40))] += direct
    return h / (np.sqrt(np.sum(h ** 2)) + 1e-9)


def apply_reverb(x: np.ndarray, rng: np.random.Generator) -> np.ndarray:
    from scipy.signal import fftconvolve

    y = fftconvolve(x, synthetic_rir(rng))[: len(x)].astype(np.float32)
    return y * (np.sqrt(np.mean(x ** 2) + 1e-12) / np.sqrt(np.mean(y ** 2) + 1e-12))


def pitch_shift(x: np.ndarray, semitones: float) -> np.ndarray:
    """Cheap pitch (and tempo) change by resampling; |semitones| <= ~2."""
    if abs(semitones) < 0.05:
        return x
    from scipy.signal import resample_poly

    ratio = 2 ** (semitones / 12)
    up, down = int(round(ratio * 100)), 100
    g = math.gcd(up, down)
    return resample_poly(x, down // g, up // g).astype(np.float32)


def random_eq(x: np.ndarray, rng: np.random.Generator) -> np.ndarray:
    """Random band-limit, imitating cheap-microphone / laptop frequency responses."""
    from scipy.signal import butter, lfilter

    if rng.random() < 0.5:
        b, a = butter(2, rng.uniform(80, 400) / (SAMPLE_RATE / 2), "high")
        x = lfilter(b, a, x)
    if rng.random() < 0.5:
        b, a = butter(2, rng.uniform(3000, 7500) / (SAMPLE_RATE / 2), "low")
        x = lfilter(b, a, x)
    return x.astype(np.float32)


def mix_at_snr(speech: np.ndarray, noise: np.ndarray, snr_db: float, ref: np.ndarray | None = None) -> np.ndarray:
    """Add ``noise`` so that RMS(ref or speech) / RMS(noise) = snr_db."""
    ref = speech if ref is None else ref
    active = ref[np.abs(ref) > 1e-4] if np.any(np.abs(ref) > 1e-4) else ref
    sp = np.sqrt(np.mean(active ** 2) + 1e-12)
    npow = np.sqrt(np.mean(noise ** 2) + 1e-12)
    return speech + noise * (sp / (npow * 10 ** (snr_db / 20)))


class NoiseBank:
    """Background noise sources: Speech Commands noise files (split by file) or synthetic."""

    def __init__(self, heldout: bool = False) -> None:
        self.files: dict[str, np.ndarray] = {}
        nd = SPEECH_COMMANDS_DIR / "_background_noise_"
        if nd.exists():
            for p in sorted(nd.glob("*.wav")):
                is_held = p.name in HELDOUT_NOISE_FILES
                if is_held == heldout:
                    try:
                        self.files[p.name] = read_wav_float(p)
                    except Exception as exc:  # noqa: BLE001 - skip unreadable noise, keep going
                        print(f"[noise] skipped {p.name}: {exc}")
        self.heldout = heldout

    def sample(self, n: int, rng: np.random.Generator) -> np.ndarray:
        """n samples of noise, unit RMS."""
        if self.files and rng.random() < 0.65:
            name = list(self.files)[int(rng.integers(len(self.files)))]
            src = self.files[name]
            if len(src) <= n:
                src = np.tile(src, n // len(src) + 1)
            off = int(rng.integers(0, len(src) - n + 1))
            seg = src[off: off + n]
            return (seg / (np.sqrt(np.mean(seg ** 2)) + 1e-9)).astype(np.float32)
        return colored_noise(n, rng)


def augment(
    speech: np.ndarray,
    rng: np.random.Generator,
    noise: NoiseBank,
    *,
    snr_range: tuple[float, float] = (0.0, 20.0),
    reverb_p: float = 0.5,
    pitch_semitones: float = 1.5,
) -> np.ndarray:
    """Dry mono speech -> pitch/EQ/reverb/gain-varied speech (noise is added by the caller
    after placement so SNR is measured against the speech only)."""
    x = pitch_shift(speech, rng.uniform(-pitch_semitones, pitch_semitones))
    if rng.random() < 0.3:
        x = random_eq(x, rng)
    if rng.random() < reverb_p:
        x = apply_reverb(x, rng)
    return x


def place_in_clip(
    speech: np.ndarray,
    clip_len: int,
    rng: np.random.Generator,
    noise: NoiseBank,
    *,
    start: int,
    snr_range: tuple[float, float] = (0.0, 20.0),
    noise_p: float = 0.9,
    peak_range: tuple[float, float] = (0.04, 0.9),
    extra: list[tuple[int, np.ndarray]] | None = None,
) -> np.ndarray:
    """Put ``speech`` at ``start`` in a clip of ``clip_len`` samples, add noise at a random SNR,
    then scale to a random peak level. ``extra`` = additional (start, audio) speech to overlay
    (command words after the wake phrase, speech before it)."""
    clip = np.zeros(clip_len, np.float32)
    for s, a in [(start, speech)] + list(extra or []):
        if s >= clip_len:
            continue
        seg = a[: clip_len - s] if s >= 0 else a[-s:]
        s0 = max(s, 0)
        clip[s0: s0 + len(seg)] += seg[: clip_len - s0]
    if rng.random() < noise_p:
        nz = noise.sample(clip_len, rng)
        clip = mix_at_snr(clip, nz, rng.uniform(*snr_range), ref=speech)
    else:  # near-silent floor so the model isn't only ever shown noisy "silence"
        clip = clip + rng.standard_normal(clip_len).astype(np.float32) * rng.uniform(0, 3e-4)
    peak = np.max(np.abs(clip)) + 1e-9
    clip = clip * (rng.uniform(*peak_range) / peak)
    return clip.astype(np.float32)


# ---------------------------------------------------------------------------
# Raw corpus (Kokoro utterances, produced by build_corpus.py)
# ---------------------------------------------------------------------------
def load_raw(voices: list[str] | None = None) -> list[dict]:
    """All raw synthesized utterances: dicts with audio(float32), voice, label, text, speed."""
    items: list[dict] = []
    for p in sorted(RAW_DIR.glob("*.npz")):
        voice = p.stem
        if voices is not None and voice not in voices:
            continue
        z = np.load(p, allow_pickle=False)
        meta = json.loads(str(z["meta"]))
        for i, m in enumerate(meta):
            items.append({**m, "voice": voice, "audio": z[f"a{i}"].astype(np.float32) / 32768.0})
    return items


def slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", text.lower()).strip("_")
