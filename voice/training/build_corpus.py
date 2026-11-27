"""Synthesize the dry "hey iris" utterance corpus with Kokoro (every available voice).

Writes one ``voice/training/data/raw/<voice>.npz`` per voice (gitignored): trimmed 16 kHz
int16 utterances plus metadata (text, speed, label, kind). Reverb, noise and gain are applied
later by train_iris.py so every epoch of augmentation can differ.

    python voice/training/build_corpus.py                 # all voices, 4 worker processes
    python voice/training/build_corpus.py --voices 6      # quick smoke test
    python voice/training/build_corpus.py --jobs 8

Needs voice/models/kokoro-v1.0.onnx + voices-v1.0.bin (see voice/tts.py). Resumable: voices
that already have an npz are skipped (use --force to rebuild).
"""
from __future__ import annotations

import argparse
import json
import sys
import time
import zlib
from concurrent.futures import ProcessPoolExecutor, as_completed
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

from voice.training import corpus as C  # noqa: E402


def _jobs_for(voice: str) -> list[tuple[str, str, str, float]]:
    """(label, kind, text, speed) synthesis jobs for one voice."""
    rng = np.random.default_rng(zlib.crc32(voice.encode()))
    jobs: list[tuple[str, str, str, float]] = []
    for t in C.POSITIVE_TEXTS:
        for s in C.SPEEDS:
            jobs.append(("pos", "wake", t, s))
    for t in C.CONFUSABLE_TEXTS:
        for s in rng.choice(C.SPEEDS, size=2, replace=False):
            jobs.append(("neg", "confusable", t, float(s)))
    for t in C.SENTENCE_TEXTS:
        jobs.append(("neg", "sentence", t, float(rng.choice(C.SPEEDS))))
    if voice in C.HELDOUT_VOICES:
        for t in C.HELDOUT_SENTENCES:
            jobs.append(("neg", "heldout_sentence", t, 1.0))
    return jobs


def build_voice(voice: str, force: bool = False) -> tuple[str, int, float]:
    out = C.RAW_DIR / f"{voice}.npz"
    if out.exists() and not force:
        return voice, -1, 0.0
    from voice.offline import resample_to_16k
    from voice.tts import TTS

    t0 = time.time()
    tts = TTS(volume=1.0, voice=voice)
    arrays: dict[str, np.ndarray] = {}
    meta: list[dict] = []
    for label, kind, text, speed in _jobs_for(voice):
        tts._speed = speed
        res = tts.synthesize(text)
        if res is None:
            continue
        audio = C.trim(resample_to_16k(*res))
        if len(audio) < 1600:
            continue
        peak = float(np.max(np.abs(audio))) + 1e-9
        audio = audio / peak * 0.9  # level is randomised again at augmentation time
        arrays[f"a{len(meta)}"] = (audio * 32767).astype(np.int16)
        meta.append({"label": label, "kind": kind, "text": text, "speed": speed})
    C.RAW_DIR.mkdir(parents=True, exist_ok=True)
    tmp = out.with_suffix(".tmp.npz")
    np.savez(tmp, meta=json.dumps(meta), **arrays)
    tmp.replace(out)
    return voice, len(meta), time.time() - t0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--voices", type=int, default=0, help="limit to the first N voices (0 = all)")
    ap.add_argument("--jobs", type=int, default=4, help="parallel worker processes")
    ap.add_argument("--force", action="store_true", help="rebuild voices that already exist")
    args = ap.parse_args()

    from voice.offline_eval import models_available

    if not models_available():
        sys.exit("Kokoro model files missing in voice/models/ (kokoro-v1.0.onnx, voices-v1.0.bin); see voice/tts.py")
    from voice.tts import TTS

    t = TTS()
    t._load()
    voices = sorted(t._kokoro.get_voices())
    if args.voices:
        # always include a few held-out voices so smoke tests exercise the split
        held = [v for v in voices if v in C.HELDOUT_VOICES][:2]
        voices = sorted(set(voices[: args.voices] + held))
    print(f"synthesizing {len(voices)} voices with {args.jobs} workers -> {C.RAW_DIR}")
    done = 0
    with ProcessPoolExecutor(max_workers=args.jobs) as ex:
        futs = [ex.submit(build_voice, v, args.force) for v in voices]
        for f in as_completed(futs):
            voice, n, secs = f.result()
            done += 1
            msg = "exists, skipped" if n < 0 else f"{n} utterances in {secs:.0f}s"
            print(f"[{done}/{len(voices)}] {voice}: {msg}", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
