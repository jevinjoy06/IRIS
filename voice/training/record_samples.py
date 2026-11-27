"""Record your own "hey iris" samples (and a few negatives) for personalised training.

    python voice/training/record_samples.py                    # 25 positives + 12 negatives
    python voice/training/record_samples.py -p 40 -n 20
    python voice/training/record_samples.py --list-devices
    python voice/training/record_samples.py --device 3

Each take: prompt -> 3-2-1 countdown -> 2.5 s recording -> silence trimming -> saved as a
16 kHz mono WAV in voice/training/data/user/{positive,negative}/ (gitignored). Takes with no
clear speech, or that are clipped, are re-prompted automatically. Then:

    python voice/training/train_iris.py --include-user

See docs/voice/wakeword.md for the whole 10-minute flow.
"""
from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

from voice.training import corpus as C  # noqa: E402

SR = C.SAMPLE_RATE
TAKE_SECONDS = 2.5
KEEP_PAD_S = 0.15
MIN_SPEECH_S = 0.35
CLIP_LEVEL = 0.98

# How to say the wake phrase, cycled so the data covers the ways you'll really say it.
POSITIVE_STYLES = [
    "normal voice", "a bit faster", "slowly and clearly", "quietly", "from across the room (louder)",
    "like you're half-asleep", "cheerful", "straight after clearing your throat", "tired / low energy",
    "casually, like talking to a friend",
]
NEGATIVE_PROMPTS = [
    "iris", "hey siri", "hi iris", "my iris is blue", "hey, what's up", "okay google",
    "turn off the lights", "what time is it", "hey Chris", "I need to buy iris bulbs",
    "hello computer", "alexa play some music", "that is so serious", "hey there",
    "(say any normal sentence)", "(clear your throat, then say 'hey')",
]


def trim_recording(x: np.ndarray) -> tuple[np.ndarray | None, str]:
    """Trim leading/trailing silence. Returns (clip or None, problem message)."""
    x = np.asarray(x, dtype=np.float32)
    if len(x) == 0 or float(np.max(np.abs(x))) < 0.01:
        return None, "no sound picked up (mic muted or too quiet)"
    if float(np.max(np.abs(x))) >= CLIP_LEVEL:
        return None, "clipped (too loud) - move back from the mic"
    s0, e0 = C.speech_bounds(x, rel_db=-30.0, pad_s=0.0)
    if (e0 - s0) / SR < MIN_SPEECH_S:
        return None, "too short - say the whole phrase"
    s, e = C.speech_bounds(x, rel_db=-30.0, pad_s=KEEP_PAD_S)
    return x[s:e], ""


def next_index(folder: Path, prefix: str) -> int:
    nums = [int(p.stem.rsplit("_", 1)[1]) for p in folder.glob(f"{prefix}_*.wav") if p.stem.rsplit("_", 1)[1].isdigit()]
    return max(nums, default=-1) + 1


def record_take(sd, device, seconds: float = TAKE_SECONDS) -> np.ndarray:
    rec = sd.rec(int(seconds * SR), samplerate=SR, channels=1, dtype="float32", device=device)
    sd.wait()
    return rec[:, 0]


def countdown(n: int = 3) -> None:
    for i in range(n, 0, -1):
        print(f"   {i}...", end="", flush=True)
        time.sleep(0.6)
    print("  SPEAK!", flush=True)


def session(sd, device, label: str, count: int, prompts: list[str], folder: Path) -> int:
    folder.mkdir(parents=True, exist_ok=True)
    saved = 0
    idx = next_index(folder, f"user_{label[:3]}")
    attempt = 0
    while saved < count:
        prompt = prompts[saved % len(prompts)]
        phrase = f'say "hey iris" - {prompt}' if label == "positive" else f"say: {prompt}"
        print(f"\n[{label} {saved + 1}/{count}] {phrase}")
        input("   press Enter when ready (Ctrl+C to stop) ")
        countdown()
        clip, problem = trim_recording(record_take(sd, device))
        if clip is None:
            attempt += 1
            print(f"   discarded: {problem}. Try again.")
            if attempt >= 5:
                print("   5 failed takes in a row - check your microphone (--list-devices / --device).")
                return saved
            continue
        attempt = 0
        C.write_wav(folder / f"user_{label[:3]}_{idx:03d}.wav", clip)
        print(f"   saved ({len(clip) / SR:.2f} s of speech)")
        idx += 1
        saved += 1
    return saved


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("-p", "--positives", type=int, default=25, help="number of 'hey iris' takes")
    ap.add_argument("-n", "--negatives", type=int, default=12, help="number of negative takes")
    ap.add_argument("--device", default=None, help="sounddevice input device (index or name)")
    ap.add_argument("--list-devices", action="store_true")
    args = ap.parse_args()

    try:
        import sounddevice as sd
    except ImportError:
        sys.exit("sounddevice not installed: python -m pip install sounddevice")
    if args.list_devices:
        print(sd.query_devices())
        return 0
    device = int(args.device) if args.device and args.device.isdigit() else args.device

    print('IRIS wake-word recorder. Sit where you normally talk to the assistant.\n'
          'Positives are "hey iris" said in different ways; negatives are things that must NOT wake it.')
    try:
        n_pos = session(sd, device, "positive", args.positives, POSITIVE_STYLES, C.USER_DIR / "positive")
        n_neg = session(sd, device, "negative", args.negatives, NEGATIVE_PROMPTS, C.USER_DIR / "negative") if args.negatives else 0
    except (KeyboardInterrupt, EOFError):
        print("\nstopped early - the takes saved so far are kept.")
        return 0
    print(f"\nDone: {n_pos} positive and {n_neg} negative takes in {C.USER_DIR}")
    print("Next: python voice/training/train_iris.py --include-user")
    return 0


if __name__ == "__main__":
    sys.exit(main())
