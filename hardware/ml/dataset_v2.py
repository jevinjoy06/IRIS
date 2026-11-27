"""v2 feature cache for the false-accept-reduction retrain.

Differences from dataset.build_cache (kept for the baseline):
  * every clip keeps a word id, so mined hard negatives can be reported by word;
  * noise-mixed copies exist in ALL splits (train positives x4, everything else x1,
    SNR 0-20 dB) so validation/test can measure recall and false accepts in noise;
  * background noise is only ever drawn from the split's own part of each
    `_background_noise_` file (first 80 % train, next 10 % val, last 10 % test);
    the baseline mixed from the whole file, leaking test noise into training;
  * pure-background windows use a wide random gain (0.1x to 4x).

Cache: <IRIS_DATASETS>/iris_cache/cache2_<keyword>.npz (outside the repo).
src: 0 clean clip, 1 noise-mixed copy, 2 pure background / near-silence.
"""
from pathlib import Path

import numpy as np

import dataset as ds
import frontend as fe

CLIP = ds.CLIP
NFRAMES = ds.NFRAMES


def noise_parts(noise):
    """{split: [int64 arrays]} - 80/10/10 % of each background file."""
    parts = {0: [], 1: [], 2: []}
    for n in noise:
        a, b = int(len(n) * 0.8), int(len(n) * 0.9)
        parts[0].append(n[:a])
        parts[1].append(n[a:b])
        parts[2].append(n[b:])
    return parts


def mix_noise(x, seg_list, rng, snr_lo=0.0, snr_hi=20.0):
    n = seg_list[rng.randint(len(seg_list))]
    o = rng.randint(0, len(n) - CLIP)
    nz = n[o:o + CLIP].astype(np.float64)
    snr = rng.uniform(snr_lo, snr_hi)
    sp_ = np.sqrt(np.mean(x.astype(np.float64) ** 2) + 1e-9)
    npw = np.sqrt(np.mean(nz ** 2) + 1e-9)
    g = sp_ / (npw * 10 ** (snr / 20))
    return np.clip(np.round(x + g * nz), -32768, 32767).astype(np.int64)


def extra_clips(extra_dir):
    """Speech Commands-style extra corpus: <extra_dir>/<word>/<word>_<voice>_<speed>.wav
    (voice/training/generate_kokoro_data.py --layout words). The split is a hash of the
    voice so no speaker appears in two splits: 80 % train / 10 % val / 10 % test."""
    import zlib
    out = []
    for w in sorted(Path(extra_dir).glob("*/*.wav")):
        voice = w.stem.split("_")[1] if w.stem.count("_") >= 2 else w.stem
        h = zlib.crc32(voice.encode()) % 10
        out.append((w, w.parent.name, "train" if h < 8 else "val" if h == 8 else "test"))
    return out


def build_cache_v2(keyword, seed=0, pos_noisy_copies=4, force=False, extra_dir=None):
    ds.CACHE.mkdir(parents=True, exist_ok=True)
    tag = "" if not extra_dir else "_x" + Path(extra_dir).name
    path = ds.CACHE / f"cache2_{keyword}{tag}.npz"
    if path.exists() and not force:
        return dict(np.load(path))
    rng = np.random.RandomState(seed)
    items = [(ds.SC_DIR / rel, w, s) for rel, w, s in ds.list_clips()]
    if extra_dir:
        items += extra_clips(extra_dir)
    words = sorted({w for _, w, _ in items})
    wid = {w: i for i, w in enumerate(words)}
    noise = ds.noise_clips()
    parts = noise_parts(noise)
    spl = {"train": 0, "val": 1, "test": 2}
    out = {k: [] for k in ("logs", "label", "split", "centroid", "src", "word")}

    def add(batch, lab, sp, src, wd):
        arr = np.stack(batch)
        L = fe.frame_logs(arr).astype(np.int16)
        e = (arr[:, :NFRAMES * fe.HOP].reshape(len(arr), NFRAMES, fe.HOP).astype(np.float64) ** 2).sum(2)
        c = (e * np.arange(NFRAMES)).sum(1) / np.maximum(e.sum(1), 1)
        out["logs"].append(L)
        out["label"].append(np.array(lab, np.int8))
        out["split"].append(np.full(len(arr), sp, np.int8))
        out["centroid"].append(c)
        out["src"].append(np.full(len(arr), src, np.int8))
        out["word"].append(np.array(wd, np.int16))

    clean = {0: ([], [], []), 1: ([], [], []), 2: ([], [], [])}
    noisy = {0: ([], [], []), 1: ([], [], []), 2: ([], [], [])}
    B = 4000

    def flush(sp, force_=False):
        for store, src in ((clean, 0), (noisy, 1)):
            x, lab, wd = store[sp]
            if x and (force_ or len(x) >= B):
                add(x, lab, sp, src, wd)
                store[sp] = ([], [], [])

    for k, (rel, word, sp_name) in enumerate(items):
        sp = spl[sp_name]
        x = ds._read(rel)
        lab = 1 if word == keyword else 0
        clean[sp][0].append(x); clean[sp][1].append(lab); clean[sp][2].append(wid[word])
        for _ in range(pos_noisy_copies if (sp == 0 and lab) else 1):
            noisy[sp][0].append(mix_noise(x, parts[sp], rng))
            noisy[sp][1].append(lab); noisy[sp][2].append(wid[word])
        flush(sp)
        if k % 10000 == 0:
            print(k, "/", len(items), flush=True)
    for sp in (0, 1, 2):
        flush(sp, True)
    for sp, cnt in ((0, 400), (1, 60), (2, 60)):
        for seg in parts[sp]:
            batch = []
            for _ in range(cnt):
                o = rng.randint(0, len(seg) - CLIP)
                g = np.exp(rng.uniform(np.log(0.1), np.log(4.0)))
                batch.append(np.clip(np.round(seg[o:o + CLIP] * g), -32768, 32767).astype(np.int64))
            add(batch, [0] * len(batch), sp, 2, [-1] * len(batch))
    for sp, cnt in ((0, 100), (1, 20), (2, 20)):
        batch = [np.round(rng.randn(CLIP) * rng.uniform(0, 20)).astype(np.int64) for _ in range(cnt)]
        add(batch, [0] * cnt, sp, 2, [-1] * cnt)
    d = {k: np.concatenate(v) for k, v in out.items()}
    d["words"] = np.array(words)
    np.savez(path, **d)
    return d


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("--keyword", default="marvin")
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--extra-dir", default=None, help="extra word folders (e.g. a Kokoro 'iris' corpus)")
    a = ap.parse_args()
    dd = build_cache_v2(a.keyword, force=a.force, extra_dir=a.extra_dir)
    print({k: v.shape for k, v in dd.items()})
