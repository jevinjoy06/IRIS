"""Google Speech Commands v2 loader -> cached frame-log features (hardware front-end).

Dataset lives OUTSIDE the repo (default ~/tools/datasets/speech_commands_v0.02)
and is never committed. `python dataset.py --download` fetches + extracts it (~2.3 GB).
"""
import argparse
import os
import tarfile
import urllib.request
from pathlib import Path

import numpy as np
import soundfile as sf

import frontend as fe

URL = "http://download.tensorflow.org/data/speech_commands_v0.02.tar.gz"
DATA_ROOT = Path(os.environ.get("IRIS_DATASETS", str(Path.home() / "tools" / "datasets")))
SC_DIR = DATA_ROOT / "speech_commands_v0.02"
CACHE = DATA_ROOT / "iris_cache"
CLIP = 16000
NFRAMES = CLIP // fe.HOP        # 62


def download():
    DATA_ROOT.mkdir(parents=True, exist_ok=True)
    tgz = DATA_ROOT / "speech_commands_v0.02.tar.gz"
    if not tgz.exists():
        print("downloading", URL)
        urllib.request.urlretrieve(URL, tgz)
    if not SC_DIR.exists():
        SC_DIR.mkdir()
        with tarfile.open(tgz) as t:
            t.extractall(SC_DIR)


def _read(path):
    x, sr = sf.read(str(path), dtype="int16")
    assert sr == 16000, path
    out = np.zeros(CLIP, dtype=np.int64)
    out[:min(CLIP, len(x))] = x[:CLIP]
    return out


def split_lists():
    val = set((SC_DIR / "validation_list.txt").read_text().split())
    test = set((SC_DIR / "testing_list.txt").read_text().split())
    return val, test


def list_clips():
    val, test = split_lists()
    items = []
    for d in sorted(p for p in SC_DIR.iterdir() if p.is_dir() and not p.name.startswith("_")):
        for w in sorted(d.glob("*.wav")):
            rel = f"{d.name}/{w.name}"
            sp = "val" if rel in val else "test" if rel in test else "train"
            items.append((rel, d.name, sp))
    return items


def noise_clips():
    out = []
    for w in sorted((SC_DIR / "_background_noise_").glob("*.wav")):
        x, _ = sf.read(str(w), dtype="int16")
        out.append(x.astype(np.int64))
    return out


def build_cache(keyword, seed=0):
    """Compute frame logs for every clip (+ noise-mixed copies of train clips).

    Saves npz: logs (N,62,8) int16, label (N,), split (N,) 0/1/2, centroid (N,) frame
    centroid of waveform energy, src (N,) 0 clean / 1 noise-mixed / 2 pure background.
    """
    CACHE.mkdir(parents=True, exist_ok=True)
    path = CACHE / f"cache_{keyword}.npz"
    if path.exists():
        return dict(np.load(path))
    rng = np.random.RandomState(seed)
    items = list_clips()
    noise = noise_clips()
    logs, label, split, cent, src = [], [], [], [], []
    spl = {"train": 0, "val": 1, "test": 2}

    def add(batch, lab, sp, sr):
        arr = np.stack(batch)
        L = fe.frame_logs(arr).astype(np.int16)
        e = (arr[:, :NFRAMES * fe.HOP].reshape(len(arr), NFRAMES, fe.HOP).astype(np.float64) ** 2).sum(2)
        c = (e * np.arange(NFRAMES)).sum(1) / np.maximum(e.sum(1), 1)
        logs.append(L); label.extend(lab); split.extend([sp] * len(arr))
        cent.append(c); src.extend([sr] * len(arr))

    def mix(x):
        n = noise[rng.randint(len(noise))]
        o = rng.randint(0, len(n) - CLIP)
        nz = n[o:o + CLIP].astype(np.float64)
        snr = rng.uniform(5, 25)
        sp_ = np.sqrt(np.mean(x.astype(np.float64) ** 2) + 1e-9)
        npw = np.sqrt(np.mean(nz ** 2) + 1e-9)
        g = sp_ / (npw * 10 ** (snr / 20))
        return np.clip(np.round(x + g * nz), -32768, 32767).astype(np.int64)

    B = 4000
    cur, lab_, sp_ = [], [], []
    cur_n, lab_n = [], []
    def flush(force=False):
        nonlocal cur, lab_, sp_, cur_n, lab_n
        if cur and (force or len(cur) >= B):
            for s in set(sp_):
                idx = [i for i, v in enumerate(sp_) if v == s]
                add([cur[i] for i in idx], [lab_[i] for i in idx], s, 0)
            cur, lab_, sp_ = [], [], []
        if cur_n and (force or len(cur_n) >= B):
            add(cur_n, lab_n, 0, 1)
            cur_n, lab_n = [], []

    for k, (rel, word, sp) in enumerate(items):
        x = _read(SC_DIR / rel)
        lab = 1 if word == keyword else 0
        cur.append(x); lab_.append(lab); sp_.append(spl[sp])
        if sp == "train":
            # noise-mixed copy: all positives x3, 20% of negatives x1
            for _ in range(3 if lab else (1 if rng.rand() < 0.2 else 0)):
                cur_n.append(mix(x)); lab_n.append(lab)
        flush()
        if k % 10000 == 0:
            print(k, "/", len(items), flush=True)
    flush(True)
    # pure background / silence negatives (all splits: train from 80%, val/test the rest of each file)
    for fi, n in enumerate(noise):
        cut = int(len(n) * 0.8)
        segs = {0: n[:cut], 1: n[cut:int(len(n) * 0.9)], 2: n[int(len(n) * 0.9):]}
        for s, seg in segs.items():
            batch = []
            for _ in range(150 if s == 0 else 40):
                o = rng.randint(0, len(seg) - CLIP)
                g = rng.uniform(0.2, 2.0)
                batch.append(np.clip(np.round(seg[o:o + CLIP] * g), -32768, 32767).astype(np.int64))
            add(batch, [0] * len(batch), s, 2)
    # digital-silence-ish + tiny-noise negatives
    for s, cnt in ((0, 100), (1, 20), (2, 20)):
        batch = [np.round(rng.randn(CLIP) * rng.uniform(0, 20)).astype(np.int64) for _ in range(cnt)]
        add(batch, [0] * cnt, s, 2)
    d = dict(logs=np.concatenate(logs), label=np.array(label, dtype=np.int8),
             split=np.array(split, dtype=np.int8), centroid=np.concatenate(cent),
             src=np.array(src, dtype=np.int8))
    np.savez(path, **d)
    return d


def window_set(d, split, pos_jitter=3, neg_offsets=None, rng=None):
    """Build (X int64 (M,40), y) for a split.
    positives: windows centred on the energy centroid +/- pos_jitter frames
    negatives: all (or a random subset of) offsets 0..22."""
    rng = rng or np.random.RandomState(1)
    nmax = NFRAMES - fe.FRAMES_PER_WINDOW
    sel = np.where(d["split"] == split)[0]
    X, y, ci = [], [], []
    L = d["logs"]
    pos = sel[d["label"][sel] == 1]
    neg = sel[d["label"][sel] == 0]
    for t_off in range(-pos_jitter, pos_jitter + 1):
        t = np.clip(np.round(d["centroid"][pos] - 20).astype(int) + t_off, 0, nmax)
        for tv in np.unique(t):
            m = pos[t == tv]
            X.append(fe.window_features(L[m], [tv])[:, 0]); y.append(np.ones(len(m), np.int64)); ci.append(m)
    offs = list(range(nmax + 1)) if neg_offsets is None else neg_offsets
    for tv in offs:
        X.append(fe.window_features(L[neg], [tv])[:, 0]); y.append(np.zeros(len(neg), np.int64)); ci.append(neg)
    return np.concatenate(X), np.concatenate(y), np.concatenate(ci)


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--download", action="store_true")
    ap.add_argument("--keyword", default="marvin")
    a = ap.parse_args()
    if a.download:
        download()
    d = build_cache(a.keyword)
    print({k: v.shape for k, v in d.items()})
