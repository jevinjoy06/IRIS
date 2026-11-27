"""
Synthesize a multi-voice "iris" wake-word corpus with Kokoro ONNX (no mic needed).

Why this exists: generate_data.py uses pyttsx3 (a handful of SAPI voices). Kokoro ships
50+ voices and speed control, which gives far more speaker variety for the same effort,
and the output format below feeds both consumers:

  * voice/training/train_iris.py (openWakeWord model): reads data/positive + data/negative
    (2 s clips) - use --clip-seconds 2 --out voice/training/data
  * hardware/ml (FPGA 40->64->2 classifier): Speech Commands-style 1 s clips in a
    folder per word - use --clip-seconds 1 --layout words --out <IRIS_DATASETS>/iris_words

Usage (from the repo root, KERAS_BACKEND irrelevant):
    python voice/training/generate_kokoro_data.py --out voice/training/data --clip-seconds 2
    python voice/training/generate_kokoro_data.py --layout words --clip-seconds 1 \
        --out ~/tools/datasets/iris_words

Model files: voice/models/kokoro-v1.0.onnx + voices-v1.0.bin (see voice/tts.py).
Output is synthetic speech only: it is a bootstrap, not a substitute for real recordings
(`generate_data.py --record N`) of the actual user and room.
"""
import argparse
import sys
import wave
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

SAMPLE_RATE = 16_000
POSITIVE_TEXTS = ["iris", "Iris.", "Iris!", "iris?", "hey iris"]
# Phonetically close or common words that must NOT wake the device.
NEGATIVE_TEXTS = [
    "virus", "sirius", "lyric", "lyrics", "wrist", "serious", "curious", "various", "paris",
    "area", "idris", "iran", "irish", "irises", "iris-scan", "cirrus", "mirror", "hero",
    "hey", "hello", "okay", "computer", "jarvis", "alexa", "siri", "cortana", "marvin",
    "yes", "no", "stop", "play", "pause", "next", "back", "what time is it", "how are you",
]
SPEEDS = (0.85, 1.0, 1.15)


def to_clip(audio: np.ndarray, seconds: float, rng: np.random.RandomState) -> np.ndarray:
    n = int(SAMPLE_RATE * seconds)
    out = np.zeros(n, np.float32)
    audio = audio[:n]
    off = rng.randint(0, max(1, n - len(audio) + 1))
    out[off:off + len(audio)] = audio
    return out


def save_wav(path: Path, x: np.ndarray) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    pcm = (np.clip(x, -1, 1) * 32767).astype(np.int16)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(SAMPLE_RATE)
        wf.writeframes(pcm.tobytes())


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out", required=True)
    ap.add_argument("--clip-seconds", type=float, default=2.0)
    ap.add_argument("--layout", choices=["posneg", "words"], default="posneg",
                    help="posneg: positive/ negative/ ; words: <word>/ folders (Speech Commands style)")
    ap.add_argument("--voices", type=int, default=0, help="limit to the first N voices (0 = all)")
    args = ap.parse_args()

    from voice.offline import resample_to_16k
    from voice.tts import TTS

    tts = TTS(volume=1.0)
    tts._load()
    voices = sorted(tts._kokoro.get_voices())
    if args.voices:
        voices = voices[:args.voices]
    rng = np.random.RandomState(0)
    out = Path(args.out)
    count = 0
    for label, texts in (("positive", POSITIVE_TEXTS), ("negative", NEGATIVE_TEXTS)):
        for voice in voices:
            tts._voice = voice
            for text in texts:
                for speed in SPEEDS:
                    tts._speed = speed
                    res = tts.synthesize(text)
                    if res is None:
                        continue
                    audio = resample_to_16k(*res)
                    clip = to_clip(audio, args.clip_seconds, rng)
                    word = text.strip(" .!?").replace(" ", "_").lower()
                    if args.layout == "words":
                        folder = out / ("iris" if label == "positive" and word == "iris" else word)
                    else:
                        folder = out / label
                    save_wav(folder / f"{word}_{voice}_{speed}.wav", clip)
                    count += 1
    print(f"wrote {count} clips for {len(voices)} voices -> {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
