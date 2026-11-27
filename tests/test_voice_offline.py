"""Offline voice tests: real Kokoro / webrtcvad / openWakeWord / Moonshine over
file-backed audio, driving the real Pipeline state machine. Everything here
skips cleanly when a model or dependency is absent (CI without the ~350 MB
Kokoro files, openWakeWord weights, or Moonshine weights).
"""
import asyncio
from unittest.mock import MagicMock

import numpy as np
import pytest

from voice import offline_eval as ev
from voice.offline import (
    FakeHub,
    FileStream,
    RecordingTTS,
    Scenario,
    ScriptedTranscriber,
    VirtualClock,
    resample_to_16k,
)
from voice.pipeline import Pipeline, is_stop_phrase
from voice.tts import TTS, clean_for_speech

STOP = ["stop", "goodbye", "that's all", "sleep", "nevermind iris"]


# ---------------------------------------------------------------- pure logic
class TestStopPhrase:
    @pytest.mark.parametrize("text", [
        "Stop.", "stop", "Goodbye!", "That's all.", "That’s all", "please stop listening",
        "okay goodbye iris", "Nevermind, Iris", "Sleep.",
    ])
    def test_matches(self, text):
        assert is_stop_phrase(text, STOP)

    @pytest.mark.parametrize("text", [
        "Start a stopwatch.", "how much sleep do I need tonight", "stop the music",
        "what is the stop loss on my order", "", "   ", "unstoppable",
    ])
    def test_does_not_match(self, text):
        assert not is_stop_phrase(text, STOP)


class TestCleanForSpeech:
    def test_markdown_stripped(self):
        assert clean_for_speech("**Bold** and `code` here") == "Bold and code here"

    def test_links_urls_emoji_headings(self):
        assert clean_for_speech("[docs](http://x.y) ok") == "docs ok"
        assert clean_for_speech("See https://example.com/a?b=1 now") == "See link now"
        assert clean_for_speech("Great job \U0001F600 done") == "Great job done"
        assert clean_for_speech("# Title\n- one\n- two") == "Title one two"

    def test_code_fence_replaced(self):
        assert "print" not in clean_for_speech("```py\nprint(1)\n```\ndone")


class TestWerHelpers:
    def test_number_normalization(self):
        assert ev.wer("Set a timer for ten minutes.", "Set a timer for 10 minutes.") == (0, 6)
        assert ev.wer("fifteen percent of two hundred and forty", "15% of 240") == (0, 6)

    def test_substitution_counted(self):
        assert ev.wer("open notepad", "open notebook") == (1, 2)


class TestFileStream:
    def test_read_advances_clock_and_eof(self):
        clock = VirtualClock(0.0)
        s = FileStream(np.zeros(1600, np.int16), clock)
        raw, over = s.read(800)
        assert len(raw) == 1600 and over is False
        assert clock.t == pytest.approx(0.05)
        s.read(800)
        with pytest.raises(EOFError):
            s.read(800)

    def test_inject_is_mic_backlog(self):
        s = FileStream(np.zeros(100, np.int16))
        s.inject(np.ones(40, np.int16))
        assert s.read_available == 40
        raw, _ = s.read(40)
        assert np.frombuffer(raw, np.int16).sum() == 40 and s.read_available == 0

    def test_resample(self):
        out = resample_to_16k(np.zeros(24000, np.float32), 24000)
        assert len(out) == 16000


class TestWaitAndFlush:
    def test_drains_backlog_after_tts(self):
        stream = FileStream(np.zeros(32000, np.int16))
        tts = RecordingTTS(stream=stream)
        tts.speak("Yes")  # injects 0.4 s of bleed
        Pipeline({})._wait_and_flush(tts, stream)
        assert stream.read_available == 0
        assert stream.discarded_samples == int(0.4 * 16000)

    def test_tolerates_mock_stream_and_tts(self):
        Pipeline({})._wait_and_flush(MagicMock(), MagicMock())


class TestTTSWaitIdle:
    def test_wait_idle_true_when_nothing_pending(self):
        assert TTS(model_path="/x", voices_path="/y").wait_idle(0.1) is True

    def test_stop_drops_queued_utterance(self, monkeypatch):
        import voice.tts as mod

        played = []
        monkeypatch.setattr(mod.sd, "play", lambda *a, **k: played.append(a))
        monkeypatch.setattr(mod.sd, "wait", lambda: None)
        monkeypatch.setattr(mod.sd, "stop", lambda: None)
        t = TTS(model_path="/x", voices_path="/y")
        t._kokoro = MagicMock()
        t._kokoro.create.return_value = (np.zeros(2400, np.float32), 24000)
        with t._play_lock:  # hold the "speaker" so the utterance queues
            t.speak("hello world")
            t.stop()
        assert t.wait_idle(2.0)
        assert played == []

    def test_unspeakable_text_is_skipped_without_raising(self):
        t = TTS(model_path="/x", voices_path="/y")
        t._kokoro = MagicMock()
        assert t.synthesize("") is None
        assert t.synthesize("...") is None
        assert t.synthesize("\U0001F600") is None
        t._kokoro.create.assert_not_called()


# ---------------------------------------------- real models over file audio
def _real_deps():
    import webrtcvad

    if isinstance(webrtcvad, MagicMock):
        pytest.skip("webrtcvad not installed")
    if not ev.models_available():
        pytest.skip("Kokoro model files not present in voice/models/")
    try:
        ev.make_oww()
    except Exception as exc:  # noqa: BLE001 - missing package or model weights
        pytest.skip(f"hey-iris model (voice/models/iris.onnx) or openWakeWord unavailable: {exc}")


@pytest.fixture(scope="module")
def clips():
    _real_deps()
    names = {
        "wake": "Hey Iris.", "cmd": "Set a timer for ten minutes.", "stop": "Goodbye.",
        "stopwatch": "Start a stopwatch.", "other": "What is the capital of Australia?",
        "yes": "Yes",
    }
    return {k: ev.synth16k(v) for k, v in names.items()}


class TestTTSReal:
    def test_synth_sane(self, clips):
        a = clips["cmd"]
        assert 1.0 < len(a) / 16000 < 4.0
        assert float(np.sqrt(np.mean(a ** 2))) > 0.01  # not silent
        assert not np.isnan(a).any()

    def test_voice_tts_sample_rate_and_scaling(self):
        _real_deps()
        t = ev.get_tts()
        samples, sr = t.synthesize("Hello there.")
        assert sr == 24000 and samples.dtype == np.float32
        assert np.abs(samples).max() <= 1.0

    def test_hub_tts_wav_valid(self):
        _real_deps()
        import io
        import wave

        from hub import tts as hub_tts

        with wave.open(io.BytesIO(hub_tts.synthesize_wav("Open notepad."))) as wf:
            assert wf.getnchannels() == 1 and wf.getsampwidth() == 2 and wf.getframerate() == 24000
            assert wf.getnframes() > 12000


class TestWakeWordReal:
    def test_wake_phrase_detected_and_other_speech_not(self, clips):
        def peak(a):
            m = ev.make_oww()
            pcm = (a * 32767).astype(np.int16)
            pcm = np.concatenate([np.zeros(16000, np.int16), pcm, np.zeros(16000, np.int16)])
            return max(m.predict(pcm[i:i + 1280])["iris"] for i in range(0, len(pcm) - 1280, 1280))

        assert peak(clips["wake"]) > 0.5
        assert peak(clips["other"]) < 0.5


def _run(scn, texts, **kw):
    return asyncio.run(ev.run_scenario(scn, ScriptedTranscriber(texts), **kw))


class TestPipelineOffline:
    def test_wake_command_stop(self, clips):
        s = (Scenario().silence(2).audio(clips["wake"]).silence(1).audio(clips["cmd"])
             .silence(3).audio(clips["stop"]).silence(1.5))
        r = _run(s, ["Set a timer for ten minutes.", "Goodbye."])
        assert r["hub_messages"] == ["Set a timer for ten minutes."]
        assert r["tts_texts"][0] == "Yes"
        assert r["tts_texts"][1].startswith("You said Set a timer")  # hub reply spoken
        assert r["tts_texts"][-1] == "Goodbye"
        assert r["connections"] == 1
        # End-of-speech: clip = speech + ~0.6 s VAD tail + <=90 ms pre-roll
        cmd_s = len(clips["cmd"]) / 16000
        assert cmd_s <= r["clips_s"][0] <= cmd_s + 0.9

    def test_no_wake_word_means_no_session(self, clips):
        # Only unrelated, non-conversational speech here: the user's wake model is deliberately trained to fire on
        # addressing/command-style phrases too (so "Set a timer..." can wake it), so this test must not use those.
        s = Scenario().silence(1).audio(clips["other"]).silence(2)
        r = _run(s, [])
        assert r["hub_messages"] == [] and r["tts_texts"] == [] and r["connections"] == 0

    def test_sleep_timeout_after_30s(self, clips):
        s = Scenario().silence(1).audio(clips["wake"]).silence(1).audio(clips["cmd"]).silence(45)
        r = _run(s, ["Set a timer for ten minutes."])
        assert r["tts_texts"][-1] == "Okay, going back to sleep"
        t_sleep = r["tts"][-1][0]
        t_reply = r["tts"][-2][0]
        assert 29.0 < t_sleep - t_reply < 38.0  # virtual clock: ~30 s after the reply

    def test_configured_timeout_respected(self, clips):
        s = Scenario().silence(1).audio(clips["wake"]).silence(40)
        r = _run(s, [], active_session_timeout_seconds=10)
        assert r["tts_texts"][-1] == "Okay, going back to sleep"
        assert r["tts"][-1][0] - r["tts"][0][0] < 20

    def test_stopwatch_is_a_command_not_a_stop_phrase(self, clips):
        s = (Scenario().silence(1).audio(clips["wake"]).silence(1).audio(clips["stopwatch"])
             .silence(3).audio(clips["stop"]).silence(1.5))
        r = _run(s, ["Start a stopwatch.", "Goodbye."])
        assert r["hub_messages"] == ["Start a stopwatch."]
        assert r["tts_texts"][-1] == "Goodbye"

    def test_self_echo_is_not_sent_to_hub(self, clips):
        echo = {"Yes": clips["yes"]}
        s = Scenario().silence(1).audio(clips["wake"]).silence(1).audio(clips["cmd"]).silence(3).audio(clips["stop"]).silence(1.5)
        r = _run(s, ["Set a timer for ten minutes.", "Goodbye."], echo=echo)
        assert r["hub_messages"] == ["Set a timer for ten minutes."]

    def test_self_echo_regression_without_guard(self, clips, monkeypatch):
        """Documents the bug the guard fixes: without it IRIS transcribes its own 'Yes'."""
        monkeypatch.setattr(Pipeline, "_wait_and_flush", staticmethod(lambda tts, stream: None))
        echo = {"Yes": clips["yes"]}
        s = Scenario().silence(1).audio(clips["wake"]).silence(1).audio(clips["cmd"]).silence(3).audio(clips["stop"]).silence(1.5)
        r = _run(s, ["yes", "Set a timer for ten minutes.", "Goodbye."], echo=echo)
        assert r["hub_messages"][0] == "yes"

    def test_hub_audio_message_after_done_is_ignored(self, clips):
        s = (Scenario().silence(1).audio(clips["wake"]).silence(1).audio(clips["cmd"])
             .silence(3).audio(clips["stop"]).silence(1.5))
        r = _run(s, ["Set a timer for ten minutes.", "Goodbye."], send_audio=True)
        assert r["hub_messages"] == ["Set a timer for ten minutes."]
        assert r["tts_texts"][-1] == "Goodbye"

    def test_second_wake_after_sleep(self, clips):
        """OWW is reset on re-entering sleep, so a stale wake score can't re-trigger and
        a second real wake phrase works."""
        s = (Scenario().silence(1).audio(clips["wake"]).silence(1).audio(clips["stop"]).silence(3)
             .audio(clips["wake"]).silence(1).audio(clips["cmd"]).silence(3).audio(clips["stop"]).silence(1.5))
        r = _run(s, ["Goodbye.", "Set a timer for ten minutes.", "Goodbye."])
        assert r["connections"] == 2
        assert r["hub_messages"] == ["Set a timer for ten minutes."]


class TestPipelineRealAsr:
    def test_full_loop_with_moonshine(self, clips):
        from voice.transcribe import Transcriber

        tr = Transcriber()
        try:
            tr.warmup()
        except Exception as exc:  # noqa: BLE001 - missing keras/moonshine/weights
            pytest.skip(f"Moonshine unavailable: {exc}")
        s = (Scenario().silence(1).audio(clips["wake"]).silence(1).audio(clips["cmd"])
             .silence(3).audio(clips["stop"]).silence(1.5))
        r = asyncio.run(ev.run_scenario(s, tr))
        assert len(r["hub_messages"]) == 1
        wer_err, n = ev.wer("Set a timer for ten minutes.", r["hub_messages"][0])
        assert wer_err == 0, r["hub_messages"]
        assert r["tts_texts"][-1] == "Goodbye"


class TestFakeHubProtocol:
    def test_token_done_roundtrip(self):
        import json

        from websockets.asyncio.client import connect

        async def go():
            async with FakeHub(reply=lambda t: "ok then") as hub:
                async with connect(hub.url) as ws:
                    await ws.send(json.dumps({"type": "message", "text": "hi"}))
                    types = []
                    while True:
                        m = json.loads(await ws.recv())
                        types.append(m["type"])
                        if m["type"] == "done":
                            return types, hub.messages

        types, msgs = asyncio.run(go())
        assert types[-1] == "done" and "token" in types and msgs == ["hi"]
