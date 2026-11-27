"""R2-12 W3 voice check: mic level, noise floor and wake score over ~10 s, plus a suggested wake threshold.

Uses the same frame size, score lookup and model resolution as ``voice/training/test_wake_word.py``. Only numbers
leave this module (levels, scores, advice); the audio itself is analysed in memory and never written or returned.
``analyze`` is pure (samples + an injectable scorer) so tests use a synthetic wav and no mic or model.

    python voice/calibrate.py [--seconds 10] [--device N] [--json] [--wav file.wav] [--no-wake]
"""
from __future__ import annotations

import argparse
import json
import sys
import wave
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

SAMPLE_RATE = 16_000
CHUNK = 1280            # 80 ms, OWW's native chunk (matches test_wake_word.py)
DEFAULT_SECONDS = 10
MAX_SECONDS = 30
DEFAULT_THRESHOLD = 0.5
_FLOOR_DB = -96.0
HEARD_SCORE = 0.2       # a wake peak below this means the phrase was not detected


def clamp_seconds(v: object) -> float:
    if isinstance(v, bool) or not isinstance(v, (int, float)) or v != v or v <= 0:
        return float(DEFAULT_SECONDS)
    return float(min(v, MAX_SECONDS))


def _dbfs(x: float) -> float:
    return round(20.0 * np.log10(x), 1) if x > 1e-5 else _FLOOR_DB


def read_wav(path) -> np.ndarray:
    """Mono 16-bit PCM wav -> int16 samples (any rate is accepted only at 16 kHz)."""
    try:
        with wave.open(str(path), "rb") as w:
            if w.getnchannels() != 1 or w.getsampwidth() != 2 or w.getframerate() != SAMPLE_RATE:
                raise ValueError("wav must be mono 16-bit at 16 kHz")
            return np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16)
    except (OSError, EOFError, wave.Error) as e:
        raise ValueError(f"could not read wav: {e}") from e


def analyze(samples: np.ndarray, *, scorer=None, current_threshold: float = DEFAULT_THRESHOLD) -> dict:
    """Levels, noise floor and wake scores from int16 mono samples. Never raises on scorer failure."""
    x = np.asarray(samples, dtype=np.int16)
    n = len(x) // CHUNK
    frames = [x[i * CHUNK:(i + 1) * CHUNK] for i in range(n)]
    rms = np.array([float(np.sqrt(np.mean((f.astype(np.float32) / 32768.0) ** 2))) for f in frames]) \
        if frames else np.zeros(0)
    peak = float(np.max(np.abs(x.astype(np.float32))) / 32768.0) if len(x) else 0.0
    floor_db = _dbfs(float(np.percentile(rms, 10))) if len(rms) else _FLOOR_DB
    speech_db = _dbfs(float(np.percentile(rms, 95))) if len(rms) else _FLOOR_DB
    peak_db = _dbfs(peak)
    if peak_db <= -80:
        level = "silent"
    elif peak >= 0.98:
        level = "clipping"
    elif speech_db < -45:
        level = "too_quiet"
    else:
        level = "ok"

    out: dict = {"ok": True, "seconds": round(len(x) / SAMPLE_RATE, 1), "noise_floor_dbfs": floor_db,
                 "speech_dbfs": speech_db, "peak_dbfs": peak_db, "level": level, "wake_peak": None,
                 "wake_heard": False, "noise_score_max": None, "wake_error": "",
                 "current_threshold": current_threshold, "suggested_threshold": current_threshold, "advice": []}
    advice = out["advice"]
    if level == "silent":
        advice.append("No sound reached the microphone. Check it is not muted and the right input is selected.")
    elif level == "too_quiet":
        advice.append("The microphone is very quiet. Raise the input volume or move closer.")
    elif level == "clipping":
        advice.append("The microphone is clipping. Lower the input volume.")
    if floor_db > -40:
        advice.append("The room is noisy. Expect more missed or false wakes.")

    if scorer is not None:
        scores: list[float] = []
        try:
            scores = [float(scorer(f)) for f in frames]
        except Exception as e:  # noqa: BLE001 - report, the level check still stands
            out["wake_error"] = str(e)[:160]
        if scores:
            quiet_cut = floor_db + 10.0
            noise_scores = [s for s, r in zip(scores, rms) if _dbfs(float(r)) <= quiet_cut]
            out["wake_peak"] = round(max(scores), 3)
            out["noise_score_max"] = round(max(noise_scores), 3) if noise_scores else 0.0
            out["wake_heard"] = out["wake_peak"] >= HEARD_SCORE
            if out["wake_heard"]:
                t = min(0.8, max(0.3, out["wake_peak"] * 0.6, out["noise_score_max"] + 0.1))
                out["suggested_threshold"] = round(t, 2)
            else:
                advice.append("The wake word was not heard. Say 'hey iris' clearly during the check and try again.")
        elif out["wake_error"]:
            advice.append("The wake-word model could not be scored; levels were still checked.")
    return out


def _default_scorer():
    """Same model loading and score lookup as voice/training/test_wake_word.py."""
    from openwakeword.model import Model

    from voice.pipeline import resolve_wake_model, wake_model_key
    cfg_path = ROOT / "voice" / "config.json"
    cfg: dict = {}
    if cfg_path.exists():
        try:
            cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            cfg = {}
    path = str(resolve_wake_model(cfg.get("wake_word_model")))
    if not Path(path).is_file():
        raise RuntimeError(f"no wake-word model at {path}")
    key = wake_model_key(path)
    oww = Model(wakeword_models=[path], inference_framework="onnx")

    def score(frame):
        oww.predict(frame)
        s = oww.prediction_buffer.get(key, [0.0])
        return float(s[-1]) if s else 0.0
    return score, float(cfg.get("wake_word_threshold", DEFAULT_THRESHOLD))


def record(seconds: float, device=None) -> np.ndarray:
    import sounddevice as sd
    data = sd.rec(int(seconds * SAMPLE_RATE), samplerate=SAMPLE_RATE, channels=1, dtype="float32", device=device)
    sd.wait()
    return np.clip(data[:, 0] * 32767, -32768, 32767).astype(np.int16)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="IRIS voice check")
    ap.add_argument("--seconds", type=float, default=DEFAULT_SECONDS)
    ap.add_argument("--device", default=None)
    ap.add_argument("--wav", default=None, help="analyse a 16 kHz mono wav instead of the mic")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--no-wake", action="store_true", help="levels only; skip the wake-word model")
    a = ap.parse_args(argv)

    scorer, threshold, werr = None, DEFAULT_THRESHOLD, ""
    if not a.no_wake:
        try:
            scorer, threshold = _default_scorer()
        except Exception as e:  # noqa: BLE001 - levels still useful without the model
            werr = str(e)[:160]
    try:
        if a.wav:
            samples = read_wav(a.wav)
        else:
            dev = int(a.device) if a.device and str(a.device).isdigit() else a.device
            samples = record(clamp_seconds(a.seconds), dev)
    except Exception as e:  # noqa: BLE001 - no mic / bad wav
        res = {"ok": False, "error": f"could not get audio: {e}"[:200]}
        print(json.dumps(res) if a.json else res["error"])
        return 1
    res = analyze(samples, scorer=scorer, current_threshold=threshold)
    if werr:
        res["wake_error"] = werr
    print(json.dumps(res) if a.json else "\n".join(f"{k}: {v}" for k, v in res.items()))
    return 0


if __name__ == "__main__":
    sys.exit(main())
