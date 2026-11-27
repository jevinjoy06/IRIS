"""Held-out evaluation of the "hey iris" model through the REAL openWakeWord streaming path.

    python voice/training/eval_iris.py                 # full evaluation (a few minutes)
    python voice/training/eval_iris.py --quick         # 3 held-out voices, shorter streams

Held out = voices the model never trained on (corpus.HELDOUT_VOICES), noise FILES it never
saw (corpus.HELDOUT_NOISE_FILES) and the Speech Commands *testing* list.

* Recall: held-out voices say "hey iris" (all texts x speeds) in 4 conditions: clean,
  noisy (10 dB SNR), reverberant, and followed by a command. Per-voice and per-condition.
* False accepts per hour: held-out voices read confusables / ordinary sentences / "iris"
  mid-sentence back to back; held-out noise files; babble ("TV"); Speech Commands words.
  Everything is streamed in 1280-sample chunks exactly as voice/pipeline.py does and wakes
  are counted with a 2 s refractory period.
* Threshold sweep and a recommended wake_word_threshold.

Caveat (also in docs/voice/wakeword.md): these are synthetic voices. Real-human performance
must be checked with test_wake_word.py and your own recordings.
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

from voice.training import corpus as C  # noqa: E402

SR = C.SAMPLE_RATE
CHUNK = 1280
REFRACTORY_CHUNKS = 25  # 2 s
THRESHOLDS = [0.3, 0.4, 0.5, 0.6, 0.7, 0.8, 0.9]


def make_model(path: str):
    from openwakeword.model import Model

    return Model(wakeword_models=[path], inference_framework="onnx")


def stream_scores(model, key: str, audio: np.ndarray) -> np.ndarray:
    """Score per 1280-sample chunk, as the pipeline's _sleeping_loop feeds it (fresh state)."""
    model.reset()
    pcm = (np.clip(audio, -1, 1) * 32767).astype(np.int16)
    n = len(pcm) // CHUNK
    out = np.zeros(n, np.float32)
    for i in range(n):
        model.predict(pcm[i * CHUNK:(i + 1) * CHUNK])
        out[i] = model.prediction_buffer[key][-1]
    return out


def _events(scores: np.ndarray, thr: float) -> list[int]:
    """Wake events: first chunk above thr, then ignore REFRACTORY_CHUNKS chunks (device resets)."""
    ev: list[int] = []
    i = 0
    while i < len(scores):
        if scores[i] > thr:
            ev.append(i)
            i += REFRACTORY_CHUNKS
        else:
            i += 1
    return ev


def lead(noise: C.NoiseBank, rng, seconds: float, level: float) -> np.ndarray:
    return (noise.sample(int(seconds * SR), rng) * level).astype(np.float32)


def positive_clips(items: list[dict], rng, noise: C.NoiseBank, cmd_pool: list[np.ndarray]):
    """(voice, condition, text, audio) for every held-out wake item and condition."""
    for it in items:
        sp = C.trim(it["audio"])
        sp = sp / (np.max(np.abs(sp)) + 1e-9) * 0.5
        for cond in ("clean", "noise10dB", "reverb", "then_command"):
            x = sp
            if cond == "reverb":
                x = C.apply_reverb(sp, rng)
            body = np.concatenate([np.zeros(int(1.2 * SR), np.float32), x, np.zeros(int(0.8 * SR), np.float32)])
            if cond == "then_command" and cmd_pool:
                cmd = C.trim(cmd_pool[int(rng.integers(len(cmd_pool)))])
                body = np.concatenate([body[: -int(0.8 * SR)], np.zeros(int(0.3 * SR), np.float32),
                                       cmd / (np.max(np.abs(cmd)) + 1e-9) * 0.4, np.zeros(SR, np.float32)])
            if cond == "noise10dB":
                body = C.mix_at_snr(body, noise.sample(len(body), rng), 10.0, ref=sp)
            else:
                body = body + lead(noise, rng, len(body) / SR, 0.003)
            yield it["voice"], cond, it["text"], body.astype(np.float32)


def negative_stream(items: list[dict], rng, noise: C.NoiseBank) -> tuple[np.ndarray, list[tuple[int, int, str]]]:
    """Back-to-back negatives with 0.4-1.5 s gaps and light 20 dB noise; returns audio + item spans."""
    order = rng.permutation(len(items))
    parts, spans, pos = [], [], 0
    for k in order:
        it = items[int(k)]
        sp = C.trim(it["audio"])
        sp = sp / (np.max(np.abs(sp)) + 1e-9) * rng.uniform(0.2, 0.7)
        gap = np.zeros(int(rng.uniform(0.4, 1.5) * SR), np.float32)
        parts += [gap, sp]
        spans.append((pos + len(gap), pos + len(gap) + len(sp), f"{it['voice']}: {it['text']}"))
        pos += len(gap) + len(sp)
    x = np.concatenate(parts)
    x = C.mix_at_snr(x, noise.sample(len(x), rng), 20.0)
    return x.astype(np.float32), spans


def noise_streams(noise: C.NoiseBank, rng, seconds_each: float, pool: list[np.ndarray]) -> dict[str, np.ndarray]:
    from voice.training import features as F

    out: dict[str, np.ndarray] = {}
    n = int(seconds_each * SR)
    for name, src in noise.files.items():  # held-out noise files, tiled, with slow level changes
        x = np.tile(src, n // len(src) + 1)[:n]
        env = 0.3 + 0.7 * np.abs(np.sin(np.linspace(0, 40, n)))
        out[f"file:{name}"] = (x / (np.sqrt(np.mean(x ** 2)) + 1e-9) * 0.1 * env).astype(np.float32)
    for b, nm in ((0.0, "white"), (1.0, "pink"), (2.0, "brown")):
        out[f"synthetic_{nm}"] = (C.colored_noise(n, rng, b) * 0.1).astype(np.float32)
    bab = np.zeros(n, np.float32)  # TV-like babble: 4 overlapping talkers, continuous
    for _ in range(4):
        pos = 0
        while pos < n:
            a = C.trim(pool[int(rng.integers(len(pool)))])
            a = a / (np.max(np.abs(a)) + 1e-9) * rng.uniform(0.1, 0.4)
            seg = a[: n - pos]
            bab[pos: pos + len(seg)] += seg
            pos += len(a) + int(rng.uniform(0.0, 0.6) * SR)
    out["babble_tv"] = C.mix_at_snr(bab, noise.sample(n, rng), 15.0).astype(np.float32)
    files = F.speech_commands_files(heldout=True)
    if files:
        sel = rng.permutation(len(files))[:700]
        parts = []
        for k in sel:
            w = C.trim(C.read_wav_float(files[int(k)]))
            parts += [w / (np.max(np.abs(w)) + 1e-9) * rng.uniform(0.2, 0.7), np.zeros(int(rng.uniform(0.3, 1.0) * SR), np.float32)]
        out["speech_commands_test_words"] = np.concatenate(parts).astype(np.float32)
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--model", default=str(ROOT / "voice" / "models" / "iris.onnx"))
    ap.add_argument("--out", default=str(ROOT / "docs" / "voice" / "wakeword_eval.json"))
    ap.add_argument("--quick", action="store_true")
    ap.add_argument("--max-fa-per-hour", type=float, default=4.0,
                    help="recommended threshold = lowest one whose 'realistic' false accepts/hour (ordinary talk + "
                         "noise/babble, on this deliberately hard held-out mix) stays below this")
    ap.add_argument("--noise-seconds", type=float, default=300.0, help="length of each noise stream")
    args = ap.parse_args()

    model_path = Path(args.model)
    if not model_path.is_file():
        sys.exit(f"No wake-word model found at {model_path} - run: python voice/training/train_iris.py")
    key = model_path.stem
    voices = list(C.HELDOUT_VOICES)[:3] if args.quick else list(C.HELDOUT_VOICES)
    items = C.load_raw(voices)
    if not items:
        sys.exit("No held-out raw utterances found. Run: python voice/training/build_corpus.py")
    rng = np.random.default_rng(2024)
    noise = C.NoiseBank(heldout=True)
    model = make_model(str(model_path))
    t0 = time.time()

    pos_items = [i for i in items if i["label"] == "pos"]
    neg_items = [i for i in items if i["label"] == "neg"]
    cmd_pool = [i["audio"] for i in neg_items if i["kind"] == "sentence"]
    if args.quick:
        pos_items = pos_items[::3]

    # ---- recall ----------------------------------------------------------------
    rec: list[tuple[str, str, str, float]] = []
    for voice, cond, text, audio in positive_clips(pos_items, rng, noise, cmd_pool):
        rec.append((voice, cond, text, float(stream_scores(model, key, audio).max())))
    print(f"recall clips: {len(rec)} ({time.time() - t0:.0f}s)")

    # ---- false accepts ----------------------------------------------------------
    streams: dict[str, tuple[np.ndarray, list]] = {}
    groups: dict[str, list[dict]] = {}
    for it in neg_items:  # "confusable" = near-misses (hey siri, hi iris ...); "ordinary" = normal talk
        g = "confusable" if it["kind"] == "confusable" else "ordinary"
        groups.setdefault(f"{g}:{it['voice']}", []).append(it)
    for name, its in groups.items():
        streams[f"speech_{name}"] = negative_stream(its, rng, noise)
    for name, x in noise_streams(noise, rng, 60.0 if args.quick else args.noise_seconds, cmd_pool or [np.zeros(SR, np.float32)]).items():
        streams[f"noise:{name}"] = (x, [])
    stream_scores_by_name: dict[str, np.ndarray] = {}
    seconds = {"confusable": 0.0, "ordinary": 0.0, "noise": 0.0}
    grp = lambda n: "confusable" if n.startswith("speech_confusable") else "ordinary" if n.startswith("speech_ordinary") else "noise"  # noqa: E731
    for name, (x, _) in streams.items():
        stream_scores_by_name[name] = stream_scores(model, key, x)
        seconds[grp(name)] += len(x) / SR
    print("false-accept streams (hours): " + ", ".join(f"{k} {v / 3600:.2f}" for k, v in seconds.items()) + f" ({time.time() - t0:.0f}s)")

    # ---- metrics ----------------------------------------------------------------
    conds = sorted({r[1] for r in rec})
    sweep = []
    for thr in THRESHOLDS:
        row: dict = {"threshold": thr, "recall": round(float(np.mean([r[3] > thr for r in rec])), 4)}
        for c in conds:
            row[f"recall_{c}"] = round(float(np.mean([r[3] > thr for r in rec if r[1] == c])), 4)
        row["recall_english_voices"] = round(float(np.mean([r[3] > thr for r in rec if C.is_english_voice(r[0])])), 4)
        ev = {g: sum(len(_events(s, thr)) for n, s in stream_scores_by_name.items() if grp(n) == g) for g in seconds}
        for g, c in ev.items():
            row[f"false_accepts_{g}"] = c
            row[f"fa_per_hour_{g}"] = round(c / (seconds[g] / 3600), 2)
        # realistic day-to-day rate: ordinary talk + noise/babble/TV/Speech Commands (no near-miss phrases)
        row["fa_per_hour_realistic"] = round((ev["ordinary"] + ev["noise"]) / ((seconds["ordinary"] + seconds["noise"]) / 3600), 2)
        sweep.append(row)

    ok = [r for r in sweep if r["fa_per_hour_realistic"] <= args.max_fa_per_hour]
    chosen = (min(ok, key=lambda r: r["threshold"]) if ok else max(sweep, key=lambda r: r["threshold"]))["threshold"]
    ch = next(r for r in sweep if r["threshold"] == chosen)
    per_voice = {}
    for v in voices:
        rs = [r[3] > chosen for r in rec if r[0] == v]
        if rs:
            per_voice[v] = {"recall": round(float(np.mean(rs)), 3), "clips": len(rs)}
    firing = []
    for n, (x, spans) in streams.items():
        for e in _events(stream_scores_by_name[n], chosen):
            t = e * CHUNK
            what = next((s[2] for s in spans if s[0] - SR <= t <= s[1] + SR), "")
            firing.append({"stream": n, "at_s": round(t / SR, 1), "during": what})
    missed = sorted([(r[0], r[1], r[2], round(r[3], 3)) for r in rec if r[3] <= chosen])[:40]

    result = {
        "model": str(model_path.name), "key": key, "wake_phrase": "hey iris",
        "held_out_voices": voices, "held_out_noise_files": list(noise.files),
        "recall_clips": len(rec),
        "negative_audio_hours": {k: round(v / 3600, 3) for k, v in seconds.items()},
        "chosen_threshold": chosen, "at_chosen": ch, "per_voice_recall_at_chosen": per_voice,
        "threshold_sweep": sweep, "false_accepts_at_chosen": firing[:60], "missed_at_chosen_sample": missed,
        "note": "synthetic held-out voices (Kokoro); not a substitute for real-human testing",
    }
    Path(args.out).parent.mkdir(parents=True, exist_ok=True)
    Path(args.out).write_text(json.dumps(result, indent=2), encoding="utf-8")

    print("\nthr   recall  clean  noise  reverb cmd   | false accepts per hour: ordinary  confusable  noise/other  realistic")
    for r in sweep:
        print(f"{r['threshold']:.1f}   {r['recall']:.3f}   {r['recall_clean']:.3f}  {r['recall_noise10dB']:.3f}  "
              f"{r['recall_reverb']:.3f}  {r['recall_then_command']:.3f}  | {r['fa_per_hour_ordinary']:>22} "
              f"{r['fa_per_hour_confusable']:>11} {r['fa_per_hour_noise']:>12} {r['fa_per_hour_realistic']:>10}")
    print(f"\nrecommended wake_word_threshold = {chosen}")
    print("per-voice recall:", {v: d['recall'] for v, d in per_voice.items()})
    print(f"false accepts at {chosen}: {len(firing)}", *[f"\n   {f['stream']} @ {f['at_s']}s {f['during']}" for f in firing[:15]])
    print(f"wrote {args.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
