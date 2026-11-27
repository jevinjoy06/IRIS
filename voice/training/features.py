"""Clip construction + openWakeWord feature windows for training the "hey iris" classifier.

An openWakeWord custom model sees the last 16 embedding frames (96-d, 80 ms hop). Each
embedding looks at ~0.76 s of audio, so one classifier window covers ~2 s. We build 4.5 s
clips, run the frozen OWW feature extractor over the whole clip, and label each 16-frame
window by WHERE ITS END falls relative to the wake phrase:

    window ends in [word_end - 0.2 s, word_end + 0.4 s]    -> positive
    window ends before word_start + 0.3 s                    -> negative (no wake word yet)
    anything in between / after                              -> ignored (partial word or the
                                                                wake word is still in view)

Negative clips contribute all (sub-sampled) windows. This matches how the model is used in
the pipeline: the first chunk whose score crosses the threshold wakes the device.
"""
from __future__ import annotations

import numpy as np

from voice.training import corpus as C

SR = C.SAMPLE_RATE
CLIP_S = 4.5
CLIP_LEN = int(CLIP_S * SR)
WIN = 16
HOP = 8          # mel frames per embedding frame
MEL_CTX = 76     # mel frames per embedding
MEL_STRIDE = 160  # samples per mel frame

KIND_CODES = {"wake": 0, "confusable": 1, "sentence": 2, "noise": 3, "babble": 4, "sc": 5, "user_pos": 6, "user_neg": 7}


def n_windows(n_samples: int = CLIP_LEN) -> int:
    n_mel = (n_samples - 400) // MEL_STRIDE + 1
    n_emb = (n_mel - MEL_CTX) // HOP + 1
    return n_emb - WIN + 1


def window_end_samples(n_win: int) -> np.ndarray:
    """Approximate end sample (exclusive) of the audio that window j depends on."""
    j = np.arange(n_win)
    return ((j + WIN - 1) * HOP + MEL_CTX) * MEL_STRIDE + 400


def label_windows(n_win: int, start: int | None, end: int | None) -> np.ndarray:
    """int8 labels: 1 pos, 0 neg, -1 ignore. start/end None = no wake word in the clip."""
    ends = window_end_samples(n_win)
    if start is None or end is None:
        return np.zeros(n_win, np.int8)
    lab = np.full(n_win, -1, np.int8)
    lab[ends < start + int(0.3 * SR)] = 0
    lab[(ends >= end - int(0.2 * SR)) & (ends <= end + int(0.4 * SR))] = 1
    return lab


def _scaled(a: np.ndarray, rng: np.random.Generator) -> np.ndarray:
    return a * rng.uniform(0.3, 1.2)


def make_pos_clip(
    audio: np.ndarray, pool: list[np.ndarray], rng: np.random.Generator, noise: C.NoiseBank
) -> tuple[np.ndarray, int, int]:
    """Wake phrase placed late in the clip, optional speech before/after it, noise, reverb, gain."""
    sp = C.augment(C.trim(audio), rng, noise)
    sp = sp[: int(1.9 * SR)]
    start = int(rng.uniform(1.9, 2.5) * SR)
    end = start + len(sp)
    extra: list[tuple[int, np.ndarray]] = []
    if pool and rng.random() < 0.35:  # a command right after the wake phrase
        cmd = _scaled(C.augment(C.trim(pool[int(rng.integers(len(pool)))]), rng, noise), rng)
        extra.append((end + int(rng.uniform(0.15, 0.8) * SR), cmd))
    if pool and rng.random() < 0.25:  # chatter before it
        pre = _scaled(C.augment(C.trim(pool[int(rng.integers(len(pool)))]), rng, noise), rng)
        pre = pre[-int(max(0.3, (start / SR) - 0.4) * SR):]
        extra.append((start - int(rng.uniform(0.15, 0.8) * SR) - len(pre), pre))
    clip = C.place_in_clip(sp, CLIP_LEN, rng, noise, start=start, extra=extra)
    return clip, start, end


def make_neg_clip(
    audio: np.ndarray, pool: list[np.ndarray], rng: np.random.Generator, noise: C.NoiseBank
) -> tuple[np.ndarray, int]:
    """Negative utterance clip; also returns the sample where the main utterance ends (for
    sampling the hard windows that finish right at the end of e.g. "hey siri")."""
    sp = C.augment(C.trim(audio), rng, noise)[: int(4.0 * SR)]
    start = int(rng.uniform(0.2, max(0.3, min(2.8, CLIP_S - len(sp) / SR - 0.2))) * SR)
    extra = []
    if pool and rng.random() < 0.3:
        other = _scaled(C.augment(C.trim(pool[int(rng.integers(len(pool)))]), rng, noise), rng)
        extra.append((int(rng.uniform(0, CLIP_S - 1.0) * SR), other))
    return C.place_in_clip(sp, CLIP_LEN, rng, noise, start=start, extra=extra), min(CLIP_LEN, start + len(sp))


def make_noise_clip(pool: list[np.ndarray], rng: np.random.Generator, noise: C.NoiseBank) -> tuple[np.ndarray, str]:
    """Speech-free (or babble / TV-like) clip."""
    r = rng.random()
    if r < 0.45 or not pool:  # plain background noise at random level
        x = noise.sample(CLIP_LEN, rng) * rng.uniform(0.02, 0.8)
        return x.astype(np.float32), "noise"
    # babble: 3-5 overlapping talkers = "TV in the next room"
    bab = np.zeros(CLIP_LEN, np.float32)
    for _ in range(int(rng.integers(3, 6))):
        a = C.augment(C.trim(pool[int(rng.integers(len(pool)))]), rng, noise)
        off = int(rng.integers(0, max(1, CLIP_LEN - len(a))))
        seg = a[: CLIP_LEN - off]
        bab[off: off + len(seg)] += seg * rng.uniform(0.3, 1.0)
    bab = C.mix_at_snr(bab, noise.sample(CLIP_LEN, rng), rng.uniform(5, 25))
    bab = bab / (np.max(np.abs(bab)) + 1e-9) * rng.uniform(0.05, 0.8)
    return bab.astype(np.float32), "babble"


def speech_commands_files(heldout: bool) -> list:
    """Speech Commands word clips: train = not in validation/testing lists; heldout = testing list."""
    root = C.SPEECH_COMMANDS_DIR
    if not root.exists():
        return []
    skip = set()
    test = set()
    for name, dest in (("validation_list.txt", skip), ("testing_list.txt", test)):
        f = root / name
        if f.exists():
            dest.update(f.read_text().split())
    files = []
    for d in sorted(root.iterdir()):
        if d.is_dir() and not d.name.startswith("_"):
            for p in sorted(d.glob("*.wav")):
                rel = f"{d.name}/{p.name}"
                if heldout and rel in test:
                    files.append(p)
                elif not heldout and rel not in test and rel not in skip:
                    files.append(p)
    return files


def make_sc_clip(files: list, rng: np.random.Generator, noise: C.NoiseBank) -> np.ndarray:
    clip = np.zeros(CLIP_LEN, np.float32)
    pos = int(rng.uniform(0.1, 0.8) * SR)
    ref = None
    while pos < CLIP_LEN - SR:
        w = C.read_wav_float(files[int(rng.integers(len(files)))])
        w = C.augment(C.trim(w), rng, noise, reverb_p=0.2)
        clip[pos: pos + len(w)] += w[: CLIP_LEN - pos] * rng.uniform(0.4, 1.0)
        ref = w if ref is None else ref
        pos += len(w) + int(rng.uniform(0.1, 0.9) * SR)
    clip = C.mix_at_snr(clip, noise.sample(CLIP_LEN, rng), rng.uniform(5, 25), ref=ref) if rng.random() < 0.7 else clip
    return (clip / (np.max(np.abs(clip)) + 1e-9) * rng.uniform(0.05, 0.9)).astype(np.float32)


class Embedder:
    """Frozen openWakeWord feature extractor (mel-spectrogram + embedding ONNX models)."""

    def __init__(self) -> None:
        from openwakeword.utils import AudioFeatures

        self.af = AudioFeatures(inference_framework="onnx")

    def windows(self, clips: list[np.ndarray]) -> np.ndarray:
        """float32 clips (N, CLIP_LEN) -> embeddings windows (N, n_win, WIN, 96) float16."""
        pcm = (np.clip(np.stack(clips), -1, 1) * 32767).astype(np.int16)
        emb = self.af.embed_clips(pcm, batch_size=32)  # (N, frames, 96)
        nw = emb.shape[1] - WIN + 1
        idx = np.arange(nw)[:, None] + np.arange(WIN)[None, :]
        return emb[:, idx, :].astype(np.float16)


def collect(
    embedder: Embedder,
    clips: list[np.ndarray],
    labels: list[np.ndarray],
    kinds: list[int],
    weights: list[float],
    rng: np.random.Generator,
    max_neg_windows: int,
    focus: list[int | None] | None = None,
) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    """Embed clips, keep labelled windows. Returns X (M,16,96) f16, y (M,) u8, w (M,) f32, kind (M,) u8."""
    xs, ys, ws, ks = [], [], [], []
    for s in range(0, len(clips), 64):
        W = embedder.windows(clips[s: s + 64])
        for i in range(W.shape[0]):
            lab = labels[s + i]
            if len(lab) != W.shape[1]:
                lab = np.resize(lab, W.shape[1])
            pos = np.nonzero(lab == 1)[0]
            neg = np.nonzero(lab == 0)[0]
            f_end = focus[s + i] if focus else None
            if len(neg) > max_neg_windows and f_end is not None:
                # most of the budget goes to windows finishing at the end of the utterance:
                # those are the ones that look like a completed "hey iris"
                ends = window_end_samples(W.shape[1])[neg]
                near = neg[(ends >= f_end - int(0.4 * SR)) & (ends <= f_end + int(0.5 * SR))]
                far = np.setdiff1d(neg, near)
                k_near = min(len(near), (max_neg_windows * 2) // 3)
                pick = list(rng.choice(near, k_near, replace=False)) if k_near else []
                rest = max_neg_windows - len(pick)
                if rest > 0 and len(far):
                    pick += list(rng.choice(far, min(rest, len(far)), replace=False))
                neg = np.array(sorted(pick), dtype=int)
            elif len(neg) > max_neg_windows:
                neg = rng.choice(neg, max_neg_windows, replace=False)
            keep = np.concatenate([pos, neg]).astype(int)
            if len(keep) == 0:
                continue
            xs.append(W[i, keep])
            ys.append(lab[keep].astype(np.uint8))
            ws.append(np.full(len(keep), weights[s + i], np.float32))
            ks.append(np.full(len(keep), kinds[s + i], np.uint8))
    if not xs:
        return (np.empty((0, WIN, 96), np.float16), np.empty(0, np.uint8), np.empty(0, np.float32), np.empty(0, np.uint8))
    return np.concatenate(xs), np.concatenate(ys), np.concatenate(ws), np.concatenate(ks)


def build_items(
    items: list[dict],
    *,
    n_pos_aug: int,
    n_neg_aug: int,
    seed: int,
    noise: C.NoiseBank,
    embedder: Embedder,
    weight_fn=lambda it: 1.0,
    max_neg_windows: int = 9,
) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    """Items = dicts with audio (float32), label ('pos'/'neg'), kind. Same-set negatives are the
    pool for before/after speech."""
    rng = np.random.default_rng(seed)
    pool = [it["audio"] for it in items if it["label"] == "neg" and it["kind"] in ("sentence", "user_neg")]
    clips, labels, kinds, weights, focus = [], [], [], [], []
    nw = n_windows()
    for it in items:
        if it["label"] == "pos":
            for _ in range(n_pos_aug):
                clip, st, en = make_pos_clip(it["audio"], pool, rng, noise)
                clips.append(clip)
                labels.append(label_windows(nw, st, en))
                kinds.append(KIND_CODES.get(it["kind"], 0))
                weights.append(weight_fn(it))
                focus.append(None)
        else:
            for _ in range(n_neg_aug):
                clip, f_end = make_neg_clip(it["audio"], pool, rng, noise)
                clips.append(clip)
                focus.append(f_end)
                labels.append(label_windows(nw, None, None))
                kinds.append(KIND_CODES.get(it["kind"], 2))
                weights.append(weight_fn(it) * (3.0 if it["kind"] == "confusable" else 1.5 if it["kind"] == "sentence" else 1.0))
    return collect(embedder, clips, labels, kinds, weights, rng, max_neg_windows, focus)


def build_background(
    pool: list[np.ndarray],
    sc_files: list,
    *,
    n_noise: int,
    n_sc: int,
    seed: int,
    noise: C.NoiseBank,
    embedder: Embedder,
    max_neg_windows: int = 8,
):
    """Speech-free noise, babble/TV-like and Speech Commands negatives."""
    rng = np.random.default_rng(seed)
    clips, labels, kinds, weights = [], [], [], []
    nw = n_windows()
    for _ in range(n_noise):
        clip, kind = make_noise_clip(pool, rng, noise)
        clips.append(clip)
        labels.append(label_windows(nw, None, None))
        kinds.append(KIND_CODES[kind])
        weights.append(1.0)
    if sc_files:
        for _ in range(n_sc):
            clips.append(make_sc_clip(sc_files, rng, noise))
            labels.append(label_windows(nw, None, None))
            kinds.append(KIND_CODES["sc"])
            weights.append(1.0)
    return collect(embedder, clips, labels, kinds, weights, rng, max_neg_windows)
