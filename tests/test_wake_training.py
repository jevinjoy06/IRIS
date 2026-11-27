"""Unit tests for the "hey iris" wake-word training helpers (no Kokoro, no mic, no model needed)."""
import numpy as np
import pytest

from voice.training import corpus as C
from voice.training import features as F
from voice.training import record_samples as R
from voice.training import test_wake_word as TW

SR = 16000


def tone(seconds, amp=0.3, f=300.0):
    t = np.arange(int(seconds * SR)) / SR
    return (amp * np.sin(2 * np.pi * f * t)).astype(np.float32)


class TestCorpus:
    def test_voice_splits_are_disjoint(self):
        assert not set(C.HELDOUT_VOICES) & set(C.DEV_VOICES)
        assert len(C.HELDOUT_VOICES) >= 8 and any(C.is_english_voice(v) for v in C.HELDOUT_VOICES)

    def test_iris_alone_is_negative_and_hey_iris_positive(self):
        pos = {t.lower().strip(" .!?,") for t in C.POSITIVE_TEXTS}
        assert all("iris" in t for t in pos)
        for neg in ("iris", "hi iris", "hey siri", "hey irish", "my iris is blue"):
            assert any(neg == t.lower().strip(" .!?") for t in C.CONFUSABLE_TEXTS + C.SENTENCE_TEXTS), neg

    def test_speech_bounds_and_trim(self):
        x = np.concatenate([np.zeros(SR), tone(0.5), np.zeros(SR)])
        s, e = C.speech_bounds(x)
        assert abs(s - SR) < 1600 and abs(e - 1.5 * SR) < 1600
        assert 0.5 <= len(C.trim(x)) / SR < 0.6

    def test_augmentation_shapes_and_levels(self):
        rng = np.random.default_rng(0)
        noise = C.NoiseBank(heldout=False)
        sp = C.augment(tone(1.0), rng, noise, reverb_p=1.0)
        assert sp.dtype == np.float32 and 0.8 * SR < len(sp) < 1.3 * SR
        clip = C.place_in_clip(sp, 4 * SR, rng, noise, start=SR)
        assert len(clip) == 4 * SR and 0.03 < np.max(np.abs(clip)) <= 0.9 + 1e-6
        assert not np.isnan(clip).any()

    def test_mix_at_snr(self):
        rng = np.random.default_rng(1)
        s = tone(1.0)
        n = C.colored_noise(len(s), rng, 0.0)
        m = C.mix_at_snr(s, n, 10.0)
        added = m - s
        snr = 20 * np.log10(np.sqrt(np.mean(s ** 2)) / np.sqrt(np.mean(added ** 2)))
        assert snr == pytest.approx(10.0, abs=0.2)


class TestFeatureWindows:
    def test_window_count_matches_openwakeword(self):
        oww = pytest.importorskip("openwakeword")
        if not hasattr(oww, "__file__"):  # conftest stubs it with a MagicMock when not installed
            pytest.skip("real openwakeword not installed")
        emb = F.Embedder()
        try:
            w = emb.windows([np.zeros(F.CLIP_LEN, np.float32)])
        except Exception as exc:  # noqa: BLE001 - feature models not downloaded
            pytest.skip(f"openWakeWord feature models unavailable: {exc}")
        assert w.shape[1] == F.n_windows() and w.shape[2:] == (16, 96)

    def test_label_windows(self):
        n = F.n_windows()
        assert (F.label_windows(n, None, None) == 0).all()
        lab = F.label_windows(n, 2 * SR, 3 * SR)
        ends = F.window_end_samples(n)
        assert set(np.unique(lab)) <= {-1, 0, 1} and (lab == 1).any()
        assert (ends[lab == 1] >= 3 * SR - 0.2 * SR - 1).all() and (ends[lab == 1] <= 3 * SR + 0.4 * SR + 1).all()
        assert (lab[ends < 2 * SR] <= 0).all()

    def test_pos_clip_layout(self):
        rng = np.random.default_rng(3)
        clip, st, en = F.make_pos_clip(tone(0.9), [tone(1.5)], rng, C.NoiseBank(heldout=False))
        assert len(clip) == F.CLIP_LEN and 1.9 * SR <= st < en <= F.CLIP_LEN


class TestRecordSamples:
    def test_silence_rejected(self):
        clip, why = R.trim_recording(np.zeros(SR))
        assert clip is None and "no sound" in why

    def test_clipping_rejected(self):
        clip, why = R.trim_recording(tone(1.0, amp=1.0))
        assert clip is None and "clipped" in why

    def test_trim_keeps_speech_with_padding(self):
        x = np.concatenate([np.zeros(SR), tone(0.6), np.zeros(SR)])
        clip, why = R.trim_recording(x)
        assert why == "" and 0.6 <= len(clip) / SR <= 1.0

    def test_too_short_rejected(self):
        clip, why = R.trim_recording(np.concatenate([np.zeros(SR), tone(0.05), np.zeros(SR)]))
        assert clip is None and "short" in why

    def test_next_index_and_session(self, tmp_path):
        class FakeSD:
            def rec(self, n, **kw):
                return np.concatenate([np.zeros(SR), tone(0.6), np.zeros(n - SR - int(0.6 * SR))]).reshape(-1, 1)

            def wait(self):
                pass

        import builtins
        import time

        orig_input, orig_sleep = builtins.input, time.sleep
        builtins.input, time.sleep = (lambda *_: ""), (lambda *_: None)
        try:
            saved = R.session(FakeSD(), None, "positive", 3, R.POSITIVE_STYLES, tmp_path)
        finally:
            builtins.input, time.sleep = orig_input, orig_sleep
        assert saved == 3 and len(list(tmp_path.glob("user_pos_*.wav"))) == 3
        assert R.next_index(tmp_path, "user_pos") == 3
        assert C.read_wav_float(next(tmp_path.glob("*.wav"))).size > 0


class TestMeter:
    def test_bar_marks_threshold(self):
        b = TW.bar(0.2, 10, 0.5)
        assert b.startswith("[##") and "|" in b and len(b) == 12
        assert TW.bar(1.0, 10).count("#") == 10

    def test_model_path_resolution(self):
        from voice.pipeline import DEFAULT_WAKE_MODEL

        assert TW.resolve_model_path(None) == str(DEFAULT_WAKE_MODEL)
