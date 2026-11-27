"""
Live "hey iris" wake-word test - no hub required.

Streams your microphone through the wake-word model and prints a live score meter:

    mic [######----------]  score 0.912 [#########################-----]  thr 0.50  wakes 3   <<< HEY IRIS

Say "hey iris" and the score bar should jump past the threshold marker ('|'). Say other
things ("iris", "hey siri", normal conversation) and it should stay near zero.

Usage:
    python voice/training/test_wake_word.py [--threshold 0.5] [--model path/to/other.onnx]
                                            [--device N] [--list-devices]

The model defaults to wake_word_model in voice/config.json (else voice/models/iris.onnx).
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

from voice.pipeline import DEFAULT_WAKE_MODEL, resolve_wake_model, wake_model_key  # noqa: E402

VOICE_DIR = ROOT / "voice"
CHUNK = 1280  # 80 ms at 16 kHz (OWW's native chunk size)
SAMPLE_RATE = 16_000
REFRACTORY_CHUNKS = 25  # don't count one utterance twice (2 s)


def load_config() -> dict:
    cfg_path = VOICE_DIR / "config.json"
    if cfg_path.exists():
        try:
            return json.loads(cfg_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            print(f"[warn] could not read {cfg_path}: {exc} - using defaults")
    return {}


def resolve_model_path(model_val: str | None) -> str:
    """Same resolution as the pipeline (independent of the current directory)."""
    return str(resolve_wake_model(model_val))


def bar(value: float, width: int = 30, mark: float | None = None) -> str:
    """[####------] with an optional '|' marking the threshold."""
    value = min(max(value, 0.0), 1.0)
    filled = int(round(value * width))
    cells = ["#" if i < filled else "-" for i in range(width)]
    if mark is not None:
        cells[min(width - 1, int(mark * width))] = "|" if cells[min(width - 1, int(mark * width))] == "-" else "#"
    return "[" + "".join(cells) + "]"


def main() -> None:
    parser = argparse.ArgumentParser(description="Live 'hey iris' wake-word test")
    parser.add_argument("--threshold", type=float, default=None, help="detection threshold (default: config.json)")
    parser.add_argument("--model", default=None, help="model path (default: config.json wake_word_model)")
    parser.add_argument("--device", default=None, help="sounddevice input device (index or name)")
    parser.add_argument("--list-devices", action="store_true")
    args = parser.parse_args()

    try:
        import sounddevice as sd
    except ImportError:
        sys.exit("sounddevice not installed: python -m pip install sounddevice")
    if args.list_devices:
        print(sd.query_devices())
        return

    cfg = load_config()
    threshold = args.threshold if args.threshold is not None else cfg.get("wake_word_threshold", 0.5)
    model_path = resolve_model_path(args.model or cfg.get("wake_word_model"))
    if not Path(model_path).is_file():
        sys.exit(
            f"No wake-word model found at {model_path} - copy your trained iris.onnx into "
            "voice/models/ or run: python voice/training/train_iris.py (see docs/voice/wakeword.md)"
        )
    model_key = wake_model_key(model_path)
    device = int(args.device) if args.device and str(args.device).isdigit() else args.device

    print(f"Model : {model_path}")
    print(f"Key   : {model_key}")
    print(f"Thresh: {threshold}   (default model: {DEFAULT_WAKE_MODEL})")
    try:
        from openwakeword.model import Model

        oww = Model(wakeword_models=[model_path], inference_framework="onnx")
    except Exception as exc:  # noqa: BLE001 - surface any load failure with context
        sys.exit(f"Failed to load wake-word model {model_path}: {exc}")

    print('\nListening... say "hey iris"  (Ctrl+C to quit)\n')
    state = {"wakes": 0, "last": -10 ** 9, "n": 0, "peak": 0.0}
    buf = np.zeros(0, dtype=np.int16)

    def callback(indata, frames, time_info, status):
        nonlocal buf
        if status:
            print(f"\n[audio] {status}", file=sys.stderr)
        chunk_i16 = np.clip(indata[:, 0] * 32767, -32768, 32767).astype(np.int16)
        buf = np.concatenate([buf, chunk_i16])
        while len(buf) >= CHUNK:
            frame, buf = buf[:CHUNK], buf[CHUNK:]
            oww.predict(frame)
            scores = oww.prediction_buffer.get(model_key, [0.0])
            score = float(scores[-1]) if scores else 0.0
            level = float(np.sqrt(np.mean((frame.astype(np.float32) / 32768.0) ** 2)))
            state["n"] += 1
            state["peak"] = max(state["peak"] * 0.97, score)
            hit = score >= threshold and state["n"] - state["last"] >= REFRACTORY_CHUNKS
            if hit:
                state["wakes"] += 1
                state["last"] = state["n"]
            flag = "   <<< HEY IRIS" if score >= threshold else ""
            print(
                f"\r mic {bar(min(1.0, level * 8), 12)}  score {score:5.3f} {bar(score, 26, threshold)}  "
                f"thr {threshold:.2f}  wakes {state['wakes']}{flag:<16}",
                end="", flush=True,
            )

    try:
        with sd.InputStream(samplerate=SAMPLE_RATE, channels=1, dtype="float32",
                            blocksize=CHUNK, callback=callback, device=device):
            while True:
                sd.sleep(100)
    except KeyboardInterrupt:
        print(f"\n\nStopped. Wakes: {state['wakes']}")
    except Exception as exc:  # noqa: BLE001 - e.g. no input device
        sys.exit(f"\nMicrophone error: {exc}  (try --list-devices / --device N)")


if __name__ == "__main__":
    main()
