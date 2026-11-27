"""Evaluation of the integer keyword network + wake gate on held-out data.

  python eval_wake.py [--weights DIR] [--out report.json]

Everything uses the bit-exact fixed-point model (nnref.py, what the FPGA computes)
and the bit-exact gate (wakegate.py). Three views, all on the test split:

  window  : one decision per 640 ms window (precision / recall / false-accept rate)
  clip    : a 1 s clip "wakes" if the gate fires on any of its (<= 3) windows
  stream  : isolated-word clips concatenated into a continuous stream, windows every
            128 ms at all 8 frame phases, false wakes per hour of stream
            (speech clean, speech + background noise, pure background noise)

Caveat for the stream numbers: Speech Commands clips are single words padded to 1 s
with pauses and room tone, so "per hour of speech" means per hour of that kind of
audio, not of continuous conversation; the background-noise stream is only ~36 s
of unseen noise (the last 10 % of each file), so a zero there is a weak bound.
"""
import json
from pathlib import Path

import numpy as np

import frontend as fe
import nnref
from wakegate import DEFAULT_N_CONSEC, DEFAULT_REFRACT, gate_batch

HERE = Path(__file__).parent
FRAME_S = 256 / 16000.0          # nominal; the board runs 256 / 16276 Hz
WINDOW_STRIDE = fe.FRAMES_PER_SLOT   # a decision every 8 frames
NMAX_OFFSET = 62 - fe.FRAMES_PER_WINDOW   # 22: last full window of a 1 s clip


def load_model(wdir):
    wdir = Path(wdir)
    rep = json.load(open(wdir / "train_report.json"))
    return dict(
        w1=nnref.load_mem(wdir / "w1.mem", 16).reshape(40, 64),
        w2=nnref.load_mem(wdir / "w2.mem", 16).reshape(64, 2),
        b1=nnref.load_mem(wdir / "b1.mem", 32), b2=nnref.load_mem(wdir / "b2.mem", 32),
        sh=int(rep["SH1"]), keyword=rep["keyword"])


def int_scores(m, X, chunk=100000):
    """(M,40) -> (M,) logit1 - logit0 of the fixed-point network (wake if > 0)."""
    out = []
    for i in range(0, len(X), chunk):
        lg, _ = nnref.nn_int(X[i:i + chunk], m["w1"], m["b1"], m["w2"], m["b2"], m["sh"])
        out.append(lg[:, 1] - lg[:, 0])
    return np.concatenate(out) if out else np.zeros(0, np.int64)


def clip_windows(L, idx, offsets):
    """Frame logs L (N,62,8) -> windows (len(idx), len(offsets), 40) int16 for clips idx."""
    out = []
    for i in range(0, len(idx), 4000):
        out.append(fe.window_features(L[idx[i:i + 4000]], list(offsets)).astype(np.int16))
    return np.concatenate(out) if out else np.zeros((0, len(offsets), 40), np.int16)


def stream_windows(L):
    """Frame logs of a continuous stream (T,8) -> (T-39, 40) int16 window features for
    every window start t (equal to fe.window_features(L[None], [t]))."""
    L = np.asarray(L, dtype=np.int64)
    C = np.concatenate([np.zeros((1, fe.N_BANDS), np.int64), np.cumsum(L, axis=0)])
    slot = C[fe.FRAMES_PER_SLOT:] - C[:-fe.FRAMES_PER_SLOT]
    nw = len(L) - fe.FRAMES_PER_WINDOW + 1
    v = np.stack([slot[fe.FRAMES_PER_SLOT * s: fe.FRAMES_PER_SLOT * s + nw] for s in range(fe.SLOTS)], axis=1) >> 3
    v = v.reshape(nw, fe.N_FEATURES)
    mean = (v.sum(axis=1, keepdims=True) * fe.MEAN_MUL) >> 16
    return (v - mean).astype(np.int16)


def window_metrics(score, y, thr=0):
    pred = score > thr
    tp = int(((pred) & (y == 1)).sum()); fp = int(((pred) & (y == 0)).sum())
    fn = int((~pred & (y == 1)).sum()); tn = int((~pred & (y == 0)).sum())
    return dict(precision=tp / max(tp + fp, 1), recall=tp / max(tp + fn, 1),
                false_accept_rate=fp / max(fp + tn, 1), tp=tp, fp=fp, fn=fn, tn=tn)


def clip_pos_matrix(score_fn, L, idx, rng):
    """Streaming-style clip evaluation: random slot alignment t0 in 0..7, windows every
    8 frames (<= 3, only full windows). Returns (len(idx), 3) bool decisions."""
    t0 = rng.randint(0, 8, size=len(idx))
    pos = np.zeros((len(idx), 3), bool)
    for step in range(3):
        t = t0 + 8 * step
        ok = t <= NMAX_OFFSET
        for tv in np.unique(t[ok]):
            m = np.where(ok & (t == tv))[0]
            X = fe.window_features(L[idx[m]], [tv])[:, 0]
            pos[m, step] = score_fn(X) > 0
    return pos


def clip_metrics(pos, y, n_consec, refract):
    fired = gate_batch(pos, n_consec, refract).any(axis=1)
    return dict(recall=float(fired[y == 1].mean()) if (y == 1).any() else None,
                false_accept=float(fired[y == 0].mean()) if (y == 0).any() else None,
                n_pos=int((y == 1).sum()), n_neg=int((y == 0).sum()))


def stream_fires(pos_all, n_consec, refract):
    """pos_all: decisions for every window start t of a stream. Evaluate the 8 frame
    phases (decisions every 8 frames starting at phase p). Returns total fires."""
    rows = []
    n = min(len(pos_all[p::WINDOW_STRIDE]) for p in range(WINDOW_STRIDE))
    for p in range(WINDOW_STRIDE):
        rows.append(pos_all[p::WINDOW_STRIDE][:n])
    return int(gate_batch(np.stack(rows), n_consec, refract).sum()), n * WINDOW_STRIDE * WINDOW_STRIDE


def stream_false_wakes(score_all, configs, thr=0):
    """score_all: per-window scores of a stream. Returns {config: (fires/hour, fires, hours)}.
    hours = (frames covered per phase * 8 phases) * 16 ms."""
    pos_all = score_all > thr
    res = {}
    for n_c, r in configs:
        fires, frames = stream_fires(pos_all, n_c, r)
        hours = frames * FRAME_S / 3600.0
        res[f"N{n_c}_R{r}"] = dict(fires=fires, hours=round(hours, 3),
                                   per_hour=round(fires / hours, 2) if hours else None)
    return res


def speech_stream_logs(L, idx, rng):
    """Concatenate frame logs of clips idx (random order) into one (T,8) stream."""
    order = rng.permutation(len(idx))
    return np.concatenate([L[idx[i]] for i in order])


def noise_stream_logs(gains=(0.5, 1.0, 2.0, 4.0)):
    """Frame logs of the unseen test portion (last 10 %) of every background file."""
    import dataset as ds
    parts = []
    for n in ds.noise_clips():
        seg = n[int(len(n) * 0.9):]
        for g in gains:
            x = np.clip(np.round(seg * g), -32768, 32767).astype(np.int64)
            parts.append(fe.frame_logs(x)[0])
    return np.concatenate(parts)


def stream_recall(m, L, pos_idx, neg_idx, gates, rng):
    """Detection rate when the keyword clip sits between two random non-keyword clips
    (3 s stream, all 8 decision phases). Detected = the gate fires on a window that
    overlaps the keyword clip's frames. Unlike the 3-window `clip` view this lets the
    keyword slide through the window grid like it does on the board."""
    nf = L.shape[1]
    hits = {f"N{n}_R{r}": [0, 0] for n, r in gates}
    for ci in pos_idx:
        a, b = rng.choice(neg_idx, 2, replace=False)
        S = np.concatenate([L[a], L[ci], L[b]])
        sc = int_scores(m, stream_windows(S))
        pos = sc > 0
        for n_c, r in gates:
            rows = [pos[p::WINDOW_STRIDE] for p in range(WINDOW_STRIDE)]
            k = min(len(x) for x in rows)
            fire = gate_batch(np.stack([x[:k] for x in rows]), n_c, r)
            for p in range(WINDOW_STRIDE):
                t = p + WINDOW_STRIDE * np.nonzero(fire[p])[0]
                ok = bool(((t + fe.FRAMES_PER_WINDOW > nf) & (t < 2 * nf)).any())
                hits[f"N{n_c}_R{r}"][0] += ok
                hits[f"N{n_c}_R{r}"][1] += 1
    return {k: dict(recall=round(h / n, 4), trials=n) for k, (h, n) in hits.items()}


GATES = [(1, 0), (DEFAULT_N_CONSEC, DEFAULT_REFRACT)]


def evaluate(m, d, split=2, seed=5, gates=GATES, with_noise_stream=True):
    """Full evaluation on cache v2 `d` (see dataset_v2). Returns a JSON-able dict."""
    rng = np.random.RandomState(seed)
    L = d["logs"]
    lab, sp, src = d["label"], d["split"], d["src"]
    sel = np.where(sp == split)[0]
    out = dict(split=split)
    score_fn = lambda X: int_scores(m, X)

    # ---- per-window (positives: centroid +/- 3 frames; negatives: all 23 offsets)
    def win_eval(mask):
        idx = sel[mask]
        yl = lab[idx]
        pidx, nidx = idx[yl == 1], idx[yl == 0]
        sc, ys = [], []
        if len(pidx):
            ts = np.clip(np.round(d["centroid"][pidx] - 20).astype(int)[:, None] + np.arange(-3, 4)[None, :], 0, NMAX_OFFSET)
            for j in range(ts.shape[1]):
                for tv in np.unique(ts[:, j]):
                    mm = pidx[ts[:, j] == tv]
                    sc.append(score_fn(fe.window_features(L[mm], [tv])[:, 0])); ys.append(np.ones(len(mm), np.int64))
        for i in range(0, len(nidx), 3000):
            X = clip_windows(L, nidx[i:i + 3000], range(NMAX_OFFSET + 1)).reshape(-1, 40)
            sc.append(score_fn(X)); ys.append(np.zeros(len(X), np.int64))
        return window_metrics(np.concatenate(sc), np.concatenate(ys))

    out["window"] = {"clean": win_eval(src[sel] == 0), "noisy": win_eval(src[sel] == 1),
                     "background": win_eval(src[sel] == 2), "all": win_eval(np.ones(len(sel), bool))}

    # ---- per-clip
    out["clip"] = {}
    for name, mask in (("clean", src[sel] == 0), ("noisy", src[sel] == 1)):
        idx = sel[mask]
        pos = clip_pos_matrix(score_fn, L, idx, np.random.RandomState(seed))
        y = lab[idx]
        out["clip"][name] = {f"N{n_c}_R{r}": clip_metrics(pos, y, n_c, r) for n_c, r in gates}

    # ---- keyword embedded in a stream (all decision phases)
    out["stream_recall"] = {}
    for name, srcv in (("clean", 0), ("noisy", 1)):
        pidx = sel[(src[sel] == srcv) & (lab[sel] == 1)]
        nidx = sel[(src[sel] == srcv) & (lab[sel] == 0)]
        out["stream_recall"][name] = stream_recall(m, L, pidx, nidx, gates, np.random.RandomState(seed))

    # ---- continuous streams
    out["stream"] = {}
    for name, srcv in (("speech_clean", 0), ("speech_noisy", 1)):
        idx = sel[(src[sel] == srcv) & (lab[sel] == 0)]
        agg = {f"N{n_c}_R{r}": [0, 0.0] for n_c, r in gates}
        for rep in range(2):                       # two different clip orderings
            S = speech_stream_logs(L, idx, np.random.RandomState(seed + rep))
            sc = int_scores(m, stream_windows(S))
            for k, v in stream_false_wakes(sc, gates).items():
                agg[k][0] += v["fires"]; agg[k][1] += v["hours"]
        out["stream"][name] = {k: dict(fires=f, hours=round(h, 2), per_hour=round(f / h, 2)) for k, (f, h) in agg.items()}
    if with_noise_stream:
        sc = int_scores(m, stream_windows(noise_stream_logs()))
        out["stream"]["background_noise"] = stream_false_wakes(sc, gates)
    return out
