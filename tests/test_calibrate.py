"""R2-12 W3 voice check: synthetic wav, fake scorer, no mic, no model."""
import json
import wave

import numpy as np
import pytest

from voice import calibrate as C

SR = C.SAMPLE_RATE


def _tone(seconds, amp, freq=300.0):
    t = np.arange(int(SR * seconds)) / SR
    return (amp * 32767 * np.sin(2 * np.pi * freq * t)).astype(np.int16)


def _noise(seconds, amp, seed=1):
    rng = np.random.default_rng(seed)
    return (rng.standard_normal(int(SR * seconds)) * amp * 32767).astype(np.int16)


def _write_wav(path, samples):
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(SR)
        w.writeframes(samples.tobytes())


def test_dbfs_and_noise_floor():
    quiet = _noise(2.0, 0.003)
    loud = _tone(2.0, 0.5)
    a = C.analyze(np.concatenate([quiet, loud]), scorer=lambda f: 0.0)
    assert -60 < a["noise_floor_dbfs"] < -40
    assert a["peak_dbfs"] > -8
    assert a["speech_dbfs"] > a["noise_floor_dbfs"] + 20
    assert a["level"] == "ok"


def test_silent_and_clipping_levels():
    assert C.analyze(np.zeros(SR * 2, dtype=np.int16), scorer=lambda f: 0.0)["level"] == "silent"
    assert C.analyze(_tone(2.0, 1.0), scorer=lambda f: 0.0)["level"] == "clipping"
    assert C.analyze(_tone(2.0, 0.002), scorer=lambda f: 0.0)["level"] == "too_quiet"


def test_wake_scoring_and_suggested_threshold():
    samples = np.concatenate([_noise(3.0, 0.004), _tone(1.0, 0.4), _noise(3.0, 0.004)])
    n = len(samples) // C.CHUNK
    hot = {n // 2 + i for i in range(-2, 3)}
    state = {"i": -1}

    def scorer(frame):
        state["i"] += 1
        return 0.9 if state["i"] in hot else 0.02
    a = C.analyze(samples, scorer=scorer, current_threshold=0.5)
    assert a["wake_peak"] == pytest.approx(0.9)
    assert a["wake_heard"] is True
    assert 0.3 <= a["suggested_threshold"] <= 0.8
    assert a["suggested_threshold"] > a["noise_score_max"] + 0.1 or a["suggested_threshold"] == 0.8


def test_no_wake_heard_keeps_threshold_and_says_so():
    a = C.analyze(_noise(3.0, 0.004), scorer=lambda f: 0.03, current_threshold=0.55)
    assert a["wake_heard"] is False
    assert a["suggested_threshold"] == 0.55
    assert any("wake" in t.lower() for t in a["advice"])


def test_scorer_failure_is_reported_not_raised():
    def boom(frame):
        raise RuntimeError("model missing")
    a = C.analyze(_noise(1.0, 0.004), scorer=boom)
    assert a["wake_error"] and a["wake_peak"] is None


def test_read_wav_roundtrip_and_rejects_bad(tmp_path):
    p = tmp_path / "x.wav"
    _write_wav(p, _tone(1.0, 0.2))
    assert len(C.read_wav(p)) == SR
    with pytest.raises(ValueError):
        C.read_wav(tmp_path / "missing.wav")
    bad = tmp_path / "stereo.wav"
    with wave.open(str(bad), "wb") as w:
        w.setnchannels(2)
        w.setsampwidth(2)
        w.setframerate(SR)
        w.writeframes(b"\x00" * 400)
    with pytest.raises(ValueError):
        C.read_wav(bad)


def test_cli_wav_json_output(tmp_path, capsys):
    p = tmp_path / "x.wav"
    _write_wav(p, np.concatenate([_noise(1.0, 0.003), _tone(1.0, 0.4)]))
    rc = C.main(["--wav", str(p), "--json", "--no-wake"])
    out = json.loads(capsys.readouterr().out)
    assert rc == 0 and out["ok"] is True and "noise_floor_dbfs" in out
    assert "samples" not in out  # no audio ever leaves the analysis


def test_agent_voice_check_action(monkeypatch):
    import asyncio
    import sys
    from pathlib import Path

    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "clients" / "laptop"))
    import agent

    argv = agent.voice_check_argv("; rm -rf /")
    assert argv[-1] == "10" and argv[1].endswith("calibrate.py") and "--json" in argv
    assert agent.voice_check_argv(500)[-1] == "10" and agent.voice_check_argv(12)[-1] == "12"

    async def fake(seconds):
        return {"ok": True, "level": "ok"}
    monkeypatch.setattr(agent, "run_voice_check", fake)
    sent = []

    class WS:
        async def send(self, d):
            sent.append(json.loads(d))
    asyncio.run(agent.handle_message(WS(), json.dumps({"type": "voice_check", "request_id": "v1"})))
    assert sent == [{"ok": True, "level": "ok", "type": "exec_result", "request_id": "v1"}]
    asyncio.run(agent.handle_message(WS(), json.dumps({"type": "voice_check"})))
    assert len(sent) == 1


def test_capture_seconds_capped():
    assert C.clamp_seconds(500) == C.MAX_SECONDS
    assert C.clamp_seconds("x") == C.DEFAULT_SECONDS
    assert C.clamp_seconds(0) == C.DEFAULT_SECONDS
