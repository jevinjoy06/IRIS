#!/usr/bin/env python
"""Offline voice verification: reproduces every number in docs/voice/report.md.

    KERAS_BACKEND=torch python scripts/voice_loopback.py [--out docs/voice/results.json]
                                                         [--wav-dir DIR] [--skip-asr] [--skip-pipeline]

No microphone or speaker is used. Stages:
  1. TTS in isolation (voice.tts.TTS and hub.tts.synthesize_wav): latency, RTF, sanity
  2. ASR loopback: Kokoro -> Moonshine -> WER on 20 sentences
  3. Wake word (openWakeWord "hey iris" model) on TTS clips + false-accepts on other speech
  4. Pipeline state machine over file-backed audio against a local fake hub
Stages that lack their dependency are reported as SKIPPED, not failed.
"""
from __future__ import annotations

import argparse
import asyncio
import io
import json
import os
import statistics as st
import sys
import time
import wave
from pathlib import Path

os.environ.setdefault("KERAS_BACKEND", "torch")
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import numpy as np  # noqa: E402

from voice import offline_eval as ev  # noqa: E402
from voice.offline import Scenario  # noqa: E402


def _threshold() -> float:
    """Wake threshold under test: the one eval_iris.py recommended (else the 0.5 default)."""
    try:
        e = json.loads((ROOT / "docs" / "voice" / "wakeword_eval.json").read_text(encoding="utf-8"))
        return float(e["chosen_threshold"])
    except (OSError, ValueError, KeyError):
        return 0.5


THRESHOLD = _threshold()


def pct(xs, p):
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(round(p / 100 * (len(xs) - 1))))]


def write_wav(path: Path, pcm16: np.ndarray, sr: int) -> None:
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(pcm16.tobytes())


def stage_tts(wav_dir: Path) -> dict:
    from hub import tts as hub_tts
    from voice.tts import TTS

    out: dict = {"voice_tts": [], "hub_tts": []}
    tts = TTS(volume=1.0)
    t0 = time.perf_counter()
    tts._load()
    out["model_load_s"] = round(time.perf_counter() - t0, 2)
    tts.synthesize("Warm up.")
    for i, text in enumerate(ev.SENTENCES):
        t0 = time.perf_counter()
        res = tts.synthesize(text)
        lat = (time.perf_counter() - t0) * 1000
        assert res is not None, text
        samples, sr = res
        dur = len(samples) / sr
        write_wav(wav_dir / f"tts_{i:02d}.wav", (samples * 32767).astype(np.int16), sr)
        out["voice_tts"].append({
            "text": text, "latency_ms": round(lat), "duration_s": round(dur, 2),
            "rtf": round(lat / 1000 / dur, 3), "sample_rate": sr,
            "peak": round(float(np.abs(samples).max()), 3),
            "rms": round(float(np.sqrt(np.mean(samples ** 2))), 4),
            "nan": bool(np.isnan(samples).any()),
        })
    lat = [r["latency_ms"] for r in out["voice_tts"]]
    out["voice_tts_summary"] = {
        "latency_ms_median": round(st.median(lat)), "latency_ms_p95": pct(lat, 95),
        "rtf_median": round(st.median(r["rtf"] for r in out["voice_tts"]), 3),
        "silent_clips": sum(r["rms"] < 0.005 for r in out["voice_tts"]),
    }
    # hub/tts.py: WAV bytes for streaming to clients
    if hub_tts.available():
        for text in ev.SENTENCES[:5]:
            t0 = time.perf_counter()
            data = hub_tts.synthesize_wav(text)
            lat = (time.perf_counter() - t0) * 1000
            with wave.open(io.BytesIO(data)) as wf:
                frames = wf.readframes(wf.getnframes())
                pcm = np.frombuffer(frames, np.int16)
                out["hub_tts"].append({
                    "text": text, "latency_ms": round(lat), "bytes": len(data),
                    "sample_rate": wf.getframerate(), "channels": wf.getnchannels(),
                    "duration_s": round(wf.getnframes() / wf.getframerate(), 2),
                    "peak": int(np.abs(pcm).max())})
        edge = {}
        for label, text in {"empty": "", "whitespace": "   ", "punct_only": "...",
                            "emoji_only": "\U0001F600", "markdown": "**Bold** and `code` here",
                            "long_1500_chars": "This is a sentence. " * 75}.items():
            try:
                t0 = time.perf_counter()
                data = hub_tts.synthesize_wav(text)
                edge[label] = f"ok {len(data)} bytes in {time.perf_counter() - t0:.1f}s"
            except Exception as exc:  # noqa: BLE001 - recording behaviour
                edge[label] = f"raises {type(exc).__name__}: {str(exc)[:60]}"
        out["hub_tts_edge_cases"] = edge
    # voice/tts.py edge cases: must not raise
    out["voice_tts_edge_cases"] = {
        label: ("None (skipped)" if tts.synthesize(text) is None else "audio")
        for label, text in {"empty": "", "whitespace": "  ", "punct_only": "...",
                            "emoji_only": "\U0001F600"}.items()
    }
    return out


def stage_asr(model: str) -> dict:
    from voice.transcribe import Transcriber

    tr = Transcriber(model_name=model)
    t0 = time.perf_counter()
    tr.warmup()
    out: dict = {"model": model, "load_s": round(time.perf_counter() - t0, 2), "rows": []}
    clips = {t: ev.synth16k(t) for t in ev.SENTENCES}
    tr.transcribe(next(iter(clips.values())))  # warm
    errs = errs_raw = words = 0
    for text, audio in clips.items():
        t0 = time.perf_counter()
        hyp = tr.transcribe(audio).strip()
        lat = (time.perf_counter() - t0) * 1000
        e, n = ev.wer(text, hyp, numbers=True)
        e_raw, _ = ev.wer(text, hyp, numbers=False)
        errs += e
        errs_raw += e_raw
        words += n
        out["rows"].append({"ref": text, "hyp": hyp, "errors": e, "words": n,
                            "latency_ms": round(lat), "audio_s": round(len(audio) / 16000, 2)})
    lat = [r["latency_ms"] for r in out["rows"]]
    rtf = [r["latency_ms"] / 1000 / r["audio_s"] for r in out["rows"]]
    # Does the hub's TTS read markdown/emoji symbols aloud? Round-trip it.
    probes = {}
    for label, text in {"markdown": "**Bold** and `code` here", "emoji": "Great job \U0001F600 done",
                        "url": "See https://example.com/a?b=1 now"}.items():
        probes[label] = {"text": text, "heard": tr.transcribe(ev.synth16k(text)).strip()}
    out["symbol_probes"] = probes
    # Robustness: other voices and white noise (synthetic, so still optimistic vs a real room).
    rng = np.random.default_rng(0)
    cond = {}
    for label, voice, snr in [("voice_bm_george", "bm_george", None), ("voice_af_bella", "af_bella", None),
                              ("af_heart_snr_10dB", "af_heart", 10), ("af_heart_snr_0dB", "af_heart", 0)]:
        e = n = 0
        for text in ev.SENTENCES:
            a = ev.synth16k(text, voice)
            if snr is not None:
                sig = float(np.sqrt(np.mean(a ** 2)))
                a = (a + rng.normal(0, sig / (10 ** (snr / 20)), a.shape)).astype(np.float32)
            ee, nn = ev.wer(text, tr.transcribe(a))
            e += ee
            n += nn
        cond[label] = {"wer": round(e / n, 4), "word_errors": e, "words": n}
    ev.get_tts()._voice = "af_heart"
    out["robustness"] = cond
    out["summary"] = {
        "wer": round(errs / words, 4), "wer_no_number_normalization": round(errs_raw / words, 4),
        "word_errors": errs, "words": words,
        "perfect_sentences": sum(r["errors"] == 0 for r in out["rows"]),
        "latency_ms_median": round(st.median(lat)), "latency_ms_p95": pct(lat, 95),
        "rtf_median": round(st.median(rtf), 3),
    }
    return out


def stage_wake() -> dict:
    """"hey iris" model on held-out Kokoro voices (never trained on) + the held-out eval summary."""
    from voice.training import corpus as C

    if not ev.wake_model_available():
        return {"skipped": "voice/models/iris.onnx not present (see docs/voice/wakeword.md)"}
    out: dict = {"model": "voice/models/iris.onnx (custom 'hey iris' openWakeWord model)",
                 "note": "synthetic held-out voices only; real-voice behaviour needs a mic test"}
    voices = [v for v in C.HELDOUT_VOICES if C.is_english_voice(v)]
    phrases = ["Hey Iris.", "Hey, Iris!", "hey iris what time is it"]
    hits = total = 0
    peaks = []
    for v in voices:
        for ph in phrases:
            a = np.concatenate([np.zeros(16000, np.float32), ev.synth16k(ph, v), np.zeros(16000, np.float32)])
            m = ev.make_oww()
            pcm = ev.to_pcm16(a)
            peak = max(m.predict(pcm[i:i + 1280])["iris"] for i in range(0, len(pcm) - 1280, 1280))
            peaks.append(float(peak))
            hits += peak > THRESHOLD
            total += 1
    out["wake_phrase"] = {"voices": voices, "clips": total, f"detected_at_{THRESHOLD}": hits,
                          "min_peak": round(min(peaks), 3), "median_peak": round(st.median(peaks), 3)}
    # non-wake speech (incl. "iris" alone / mid-sentence / other assistants): fresh model per clip
    fa_peaks, texts = [], []
    for v in voices:
        for text in C.HELDOUT_SENTENCES + ["Iris.", "Hi iris.", "Hey Siri.", "Hey irish."]:
            a = ev.synth16k(text, v)
            pcm = (np.clip(a, -1, 1) * 32767).astype(np.int16)
            m = ev.make_oww()
            fa_peaks.append(max(m.predict(pcm[i:i + 1280])["iris"] for i in range(0, len(pcm) - 1280, 1280)))
            texts.append(text)
    out["non_wake_speech"] = {"clips": len(fa_peaks), f"false_accepts_at_{THRESHOLD}": sum(p > THRESHOLD for p in fa_peaks),
                              "max_peak": round(float(max(fa_peaks)), 3),
                              "worst": texts[int(np.argmax(fa_peaks))]}
    ej = ROOT / "docs" / "voice" / "wakeword_eval.json"
    if ej.exists():
        e = json.loads(ej.read_text(encoding="utf-8"))
        out["heldout_eval"] = {k: e.get(k) for k in ("chosen_threshold", "at_chosen", "per_voice_recall_at_chosen",
                                                      "negative_audio_hours", "recall_clips")}
    return out


async def stage_pipeline(model: str, real_asr: bool) -> dict:
    from voice.offline import ScriptedTranscriber

    def mk_transcriber(scripted):
        if real_asr:
            from voice.transcribe import Transcriber
            tr = Transcriber(model_name=model)
            tr.warmup()
            return tr
        return ScriptedTranscriber(scripted)

    wake = ev.synth16k("Hey Iris.", "af_sarah")  # held-out voice
    cmd = ev.synth16k("Set a timer for ten minutes.")
    pause_cmd = np.concatenate([ev.synth16k("What is the weather"), np.zeros(int(0.4 * 16000), np.float32),
                                ev.synth16k("in Seattle tomorrow?")])
    stop = ev.synth16k("Goodbye.")
    stopwatch = ev.synth16k("Start a stopwatch.")
    other = ev.synth16k("What is the capital of Australia?")
    yes_echo = ev.synth16k("Yes")
    res: dict = {"asr": "Moonshine " + model if real_asr else "scripted (ASR stubbed)"}

    # 1. wake -> command -> stop
    s = Scenario().silence(2).audio(wake, "wake").silence(0.8).audio(cmd, "cmd").silence(1.5).audio(stop, "stop").silence(1.5)
    r = await ev.run_scenario(s, mk_transcriber(["Set a timer for ten minutes.", "Goodbye."]))
    res["wake_command_stop"] = _brief(r, s)
    # 2. no wake word: speech without wake phrase
    s = Scenario().silence(1).audio(other).silence(1).audio(cmd).silence(2)
    r = await ev.run_scenario(s, mk_transcriber([]))
    res["no_wake_word"] = _brief(r, s)
    # 3. sleep timeout
    s = Scenario().silence(1).audio(wake).silence(0.8).audio(cmd).silence(45)
    r = await ev.run_scenario(s, mk_transcriber(["Set a timer for ten minutes."]))
    res["sleep_timeout_30s"] = _brief(r, s)
    # 4. end-of-speech: short intra-utterance pause stays one utterance
    s = Scenario().silence(1).audio(wake).silence(0.8).audio(pause_cmd, "cmd").silence(1.5).audio(stop).silence(1)
    r = await ev.run_scenario(s, mk_transcriber(["What is the weather in Seattle tomorrow?", "Goodbye."]))
    res["intra_utterance_pause_0.4s"] = _brief(r, s)
    # 5. stopwatch must not be treated as stop phrase
    s = Scenario().silence(1).audio(wake).silence(0.8).audio(stopwatch).silence(1.5).audio(stop).silence(1)
    r = await ev.run_scenario(s, mk_transcriber(["Start a stopwatch.", "Goodbye."]))
    res["stopwatch_not_stop_phrase"] = _brief(r, s)
    # 6. IRIS hearing its own "Yes" (speaker bleed) right after wake
    echo = {"Yes": yes_echo, "Goodbye": ev.synth16k("Goodbye")}
    s = Scenario().silence(1).audio(wake).silence(1).audio(cmd).silence(3).audio(stop).silence(1)
    r = await ev.run_scenario(s, mk_transcriber(["Set a timer for ten minutes.", "Goodbye."]), echo=echo)
    res["self_echo_guard_on"] = _brief(r, s)
    from voice.pipeline import Pipeline
    orig = Pipeline._wait_and_flush
    Pipeline._wait_and_flush = staticmethod(lambda tts, stream: None)  # emulate the old behaviour
    try:
        r = await ev.run_scenario(s, mk_transcriber(["yes", "Set a timer for ten minutes.", "Goodbye."]), echo=echo)
    finally:
        Pipeline._wait_and_flush = staticmethod(orig)
    res["self_echo_guard_off_old_behaviour"] = _brief(r, s)
    return res


def stage_vad_pause_sweep() -> dict:
    """How long an intra-sentence pause splits one utterance in two (webrtcvad)."""
    from voice.offline import FileStream, VirtualClock

    a = ev.synth16k("What is the weather")
    b = ev.synth16k("in Seattle tomorrow?")
    out: dict = {}
    for cutoff_ms in (600, 800, 1000):
        row = {}
        for pause in (0.2, 0.4, 0.6, 0.8, 1.0, 1.2):
            pcm = Scenario().silence(0.5).audio(a).silence(pause).audio(b).silence(2.0).build()
            stream = FileStream(pcm, VirtualClock())
            p = ev.make_pipeline("ws://unused", stream.clock, vad_silence_ms=cutoff_ms)
            vad = ev.make_vad()
            n = 0
            try:
                while True:
                    if p._record_utterance(stream, vad) is not None:
                        n += 1
            except EOFError:
                pass
            row[f"pause_{pause}s"] = n
        out[f"silence_cutoff_{cutoff_ms}ms_utterances"] = row
    return out


def _brief(r: dict, s: Scenario) -> dict:
    return {"hub_messages": r["hub_messages"], "tts": [t for _, t in r["tts"]],
            "clip_durations_s": [round(x, 2) for x in r["clips_s"]],
            "transcripts": r["transcripts"], "asr_ms": [round(x) for x in (r["asr_ms"] or [])],
            "audio_s": round(r["audio_s"], 1), "wall_s": round(r["wall_s"], 1),
            "marks_s": {k: round(v, 2) for k, v in s.marks.items()}}


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out", default=str(ROOT / "docs" / "voice" / "results.json"))
    ap.add_argument("--wav-dir", default=None, help="keep synthesized WAVs here (default: temp dir)")
    ap.add_argument("--asr-model", default="moonshine/base")
    ap.add_argument("--skip-asr", action="store_true")
    ap.add_argument("--skip-pipeline", action="store_true")
    args = ap.parse_args()

    import tempfile
    wav_dir = Path(args.wav_dir) if args.wav_dir else Path(tempfile.mkdtemp(prefix="iris_voice_"))
    wav_dir.mkdir(parents=True, exist_ok=True)
    report: dict = {"python": sys.version.split()[0], "wav_dir": str(wav_dir)}

    if not ev.models_available():
        print("SKIPPED: Kokoro model files missing in voice/models/ (kokoro-v1.0.onnx, voices-v1.0.bin)")
        report["skipped"] = "kokoro models missing"
    else:
        stages = [("tts", lambda: stage_tts(wav_dir)), ("wake", stage_wake)]
        if not args.skip_asr:
            stages.append(("asr", lambda: stage_asr(args.asr_model)))
        for name, fn in stages:
            try:
                report[name] = fn()
                print(f"[{name}] done")
            except (ImportError, FileNotFoundError) as exc:
                report[name] = {"skipped": f"missing dependency: {exc}"}
                print(f"[{name}] SKIPPED ({exc})")
        if not args.skip_pipeline:
            try:
                report["vad_pause_sweep"] = stage_vad_pause_sweep()
            except (ImportError, FileNotFoundError) as exc:
                report["vad_pause_sweep"] = {"skipped": f"missing dependency: {exc}"}
            for real in (False, True):
                key = "pipeline_real_asr" if real else "pipeline_scripted_asr"
                if real and args.skip_asr:
                    continue
                try:
                    report[key] = asyncio.run(stage_pipeline(args.asr_model, real))
                    print(f"[{key}] done")
                except (ImportError, FileNotFoundError) as exc:
                    report[key] = {"skipped": f"missing dependency: {exc}"}
                    print(f"[{key}] SKIPPED ({exc})")

    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, indent=2, default=lambda o: o.item() if hasattr(o, "item") else str(o)), encoding="utf-8")
    print(f"wrote {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
