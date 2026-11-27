"""False-accept-reduction retrain of the 40->64->2 keyword MLP (same hardware budget).

  python train_fa.py --keyword marvin            # writes weights.pt, norm.npz, train_report.json
  python quantize.py                             # -> rtl/weights/*.mem (unchanged flow)

What changes vs train.py (baseline):
  * data: cache v2 (dataset_v2.py): noise-mixed copies in every split (train positives x4),
    background noise only from the split's own part of the noise files, wide-gain
    pure-background negatives;
  * hard-negative mining: after each round every training negative window is scored; windows
    above a high-percentile score (confusable words, loud noise) get a larger loss weight
    in later rounds; the words responsible are logged;
  * class weighting: positive weight = sqrt(neg/pos) * --pos-scale (the baseline fixed 1.0x);
  * threshold calibration on the validation split against the *gated* system: pick the lowest
    threshold whose false wakes per hour on the validation streams (speech + noisy speech,
    wake gate N=2/R=16) is <= --fa-per-hour, i.e. maximise gated recall at a stated false-wake
    budget. The threshold is later folded into b2 by quantize.py (float_threshold).
"""
import argparse
import json
import time
from pathlib import Path

import numpy as np
import torch
import torch.nn.functional as F

import dataset_v2 as d2
import frontend as fe
import wakeeval as we
from model import KeywordMLP
from wakegate import DEFAULT_N_CONSEC, DEFAULT_REFRACT, fires_sparse

HERE = Path(__file__).parent
NMAX = we.NMAX_OFFSET


def build_train(d, jitter=3):
    """Training windows (int16) with labels and the originating clip index.

    Positives are windows whose start is within +/- `jitter` frames of the position that
    centres the waveform-energy centroid. The baseline used 3 (7 offsets = about one
    128 ms decision per utterance); the wake gate needs >= 2 consecutive positive
    decisions per utterance, so a wider range (>= 8) teaches the net to stay positive
    while the keyword slides through the window."""
    L = d["logs"]
    sel = np.where(d["split"] == 0)[0]
    lab, src = d["label"][sel], d["src"][sel]
    pos, neg = sel[lab == 1], sel[lab == 0]
    X, y, cid = [], [], []
    ts = np.clip(np.round(d["centroid"][pos] - 20).astype(int)[:, None]
                 + np.arange(-jitter, jitter + 1)[None, :], 0, NMAX)
    for j in range(ts.shape[1]):
        for tv in np.unique(ts[:, j]):
            m = pos[ts[:, j] == tv]
            X.append(fe.window_features(L[m], [tv])[:, 0].astype(np.int16))
            y.append(np.ones(len(m), np.int8)); cid.append(m)
    for i in range(0, len(neg), 3000):
        idx = neg[i:i + 3000]
        noisy = d["src"][idx] == 1
        offs = list(range(NMAX + 1))
        W = we.clip_windows(L, idx, offs)                        # (n,23,40)
        keep = np.ones((len(idx), len(offs)), bool)
        keep[noisy, 1::2] = False                                # noisy copies: every 2nd offset
        X.append(W[keep]); y.append(np.zeros(int(keep.sum()), np.int8))
        cid.append(np.repeat(idx, len(offs)).reshape(len(idx), len(offs))[keep])
    return np.concatenate(X), np.concatenate(y), np.concatenate(cid)


class Scorer:
    def __init__(self, model, mu, sd):
        self.model, self.mu, self.sd = model, mu.astype(np.float32), sd.astype(np.float32)

    def __call__(self, X, chunk=400000):
        self.model.eval()
        out = []
        with torch.no_grad():
            for i in range(0, len(X), chunk):
                xb = torch.from_numpy((X[i:i + chunk].astype(np.float32) - self.mu) / self.sd)
                o = self.model(xb)
                out.append((o[:, 1] - o[:, 0]).numpy())
        return np.concatenate(out)


def build_val(d):
    """Validation material for threshold calibration (computed once)."""
    L, lab, sp, src = d["logs"], d["label"], d["split"], d["src"]
    sel = np.where(sp == 1)[0]
    v = {"streams": {}, "clips": {}}
    for name, s in (("speech_clean", 0), ("speech_noisy", 1)):
        idx = sel[(src[sel] == s) & (lab[sel] == 0)]
        S = we.speech_stream_logs(L, idx, np.random.RandomState(3))
        v["streams"][name] = we.stream_windows(S)
    for name, s in (("clean", 0), ("noisy", 1)):
        idx = sel[(src[sel] == s) & (lab[sel] == 1)]
        # 3 alignments -> (n*3, 3 windows) features, scored later
        rows = []
        for rep in range(3):
            rng = np.random.RandomState(10 + rep)
            t0 = rng.randint(0, 8, size=len(idx))
            Xs = []
            for step in range(3):
                t = t0 + 8 * step
                X = np.zeros((len(idx), 40), np.int16)
                ok = t <= NMAX
                for tv in np.unique(t[ok]):
                    m = np.where(ok & (t == tv))[0]
                    X[m] = fe.window_features(L[idx[m]], [tv])[:, 0]
                Xs.append((X, ok))
            rows.append(Xs)
        v["clips"][name] = rows
    nw = sel[(src[sel] != 1) & (lab[sel] == 0)]
    v["neg_windows"] = we.clip_windows(L, nw[::4], range(0, NMAX + 1, 2)).reshape(-1, 40)
    return v


def calibrate(scorer, v, fa_per_hour, gate=(DEFAULT_N_CONSEC, DEFAULT_REFRACT)):
    """Lowest threshold meeting the val false-wake budget; returns (thr, details)."""
    s_streams = {k: scorer(X) for k, X in v["streams"].items()}
    s_clips = {k: [[(scorer(X), ok) for X, ok in rep] for rep in rows] for k, rows in v["clips"].items()}
    neg_s = scorer(v["neg_windows"])
    cand = np.unique(np.quantile(neg_s, 1 - np.logspace(-4.3, -1.3, 45)))
    best = None
    table = []
    for thr in cand:
        fa = []
        for k, s in s_streams.items():
            pos_all = s > thr
            fires, hours = 0, 0.0
            for p in range(we.WINDOW_STRIDE):
                idx = np.nonzero(pos_all[p::we.WINDOW_STRIDE])[0]
                fires += fires_sparse(idx, *gate)
                hours += (len(pos_all[p::we.WINDOW_STRIDE]) * 8 * we.FRAME_S) / 3600.0
            fa.append(fires / hours)
        rec = []
        for k, reps in s_clips.items():
            r = []
            for rep in reps:
                pos = np.stack([(sc > thr) & ok for sc, ok in rep], axis=1)
                r.append(we.clip_metrics(pos, np.ones(len(pos), int), *gate)["recall"])
            rec.append(float(np.mean(r)))
        fa_mean, rec_mean = float(np.mean(fa)), float(np.mean(rec))
        table.append(dict(thr=float(thr), fa_per_hour=round(fa_mean, 2), gated_recall=round(rec_mean, 4)))
        if fa_mean <= fa_per_hour and (best is None or rec_mean > best[1]):
            best = (float(thr), rec_mean, fa_mean)
    if best is None:                       # budget unreachable: take the strictest threshold
        best = (float(cand[-1]), table[-1]["gated_recall"], table[-1]["fa_per_hour"])
    return best, table


def train_one(Xtr, ytr, cid, d, hp, dev="cpu", log=print):
    torch.manual_seed(hp["seed"])
    rng = np.random.RandomState(hp["seed"])
    mu = Xtr.astype(np.float32).mean(0)
    sd = Xtr.astype(np.float32).std(0) + 1e-3
    model = KeywordMLP(40, 64, 2)
    n_pos, n_neg = int((ytr == 1).sum()), int((ytr == 0).sum())
    pw = float(np.sqrt(n_neg / max(n_pos, 1)) * hp["pos_scale"])
    hw = np.ones(len(ytr), np.float32)
    words = d["words"]
    mined = []
    scorer = Scorer(model, mu, sd)
    neg_idx = np.where(ytr == 0)[0]
    for rnd in range(hp["rounds"]):
        lr = hp["lr"] * (0.6 ** rnd)
        epochs = hp["epochs"] if rnd == 0 else hp["epochs_mine"]
        opt = torch.optim.Adam(model.parameters(), lr=lr, weight_decay=1e-5)
        sched = torch.optim.lr_scheduler.CosineAnnealingLR(opt, epochs)
        wt = np.where(ytr == 1, pw, hw).astype(np.float32)
        t0 = time.time()
        for ep in range(epochs):
            model.train()
            perm = rng.permutation(len(ytr))
            tot = 0.0
            for i in range(0, len(perm), 4096):
                b = perm[i:i + 4096]
                xb = torch.from_numpy((Xtr[b].astype(np.float32) - mu) / sd)
                xb = xb + 0.05 * torch.randn_like(xb)
                yb = torch.from_numpy(ytr[b].astype(np.int64))
                w = torch.from_numpy(wt[b])
                loss = (F.cross_entropy(model(xb), yb, reduction="none") * w).sum() / w.sum()
                opt.zero_grad(); loss.backward(); opt.step(); tot += loss.item()
            sched.step()
        log(f"  round {rnd}: {epochs} epochs, {time.time() - t0:.0f}s, last loss {tot / (len(perm) / 4096):.4f}")
        if rnd < hp["rounds"] - 1:
            s_neg = scorer(Xtr[neg_idx])
            thr_m = np.quantile(s_neg, 1 - hp["mine_frac"])
            hard = neg_idx[s_neg > thr_m]
            hw[hard] = np.maximum(hw[hard], hp["hard_weight"])
            cnt = {}
            for c in cid[hard]:
                w_ = int(d["word"][c])
                name = "<background>" if w_ < 0 else str(words[w_])
                cnt[name] = cnt.get(name, 0) + 1
            top = sorted(cnt.items(), key=lambda kv: -kv[1])[:12]
            mined.append(dict(round=rnd, windows=int(len(hard)), score_thr=float(thr_m), top_words=top))
            log(f"  mined {len(hard)} windows (score > {thr_m:.2f}); top: {top[:8]}")
    return model, mu, sd, pw, mined


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--keyword", default="marvin")
    ap.add_argument("--epochs", type=int, default=30)
    ap.add_argument("--epochs-mine", type=int, default=15)
    ap.add_argument("--rounds", type=int, default=3)
    ap.add_argument("--lr", type=float, default=3e-3)
    ap.add_argument("--pos-jitter", type=int, nargs="+", default=[8],
                    help="positive window start jitter in frames around the centred position")
    ap.add_argument("--pos-scale", type=float, nargs="+", default=[0.5])
    ap.add_argument("--hard-weight", type=float, nargs="+", default=[6.0])
    ap.add_argument("--mine-frac", type=float, default=0.01, help="top fraction of negative windows mined each round")
    ap.add_argument("--fa-per-hour", type=float, default=3.0, help="val false-wake budget for threshold calibration")
    ap.add_argument("--seed", type=int, default=0)
    ap.add_argument("--no-save", action="store_true")
    ap.add_argument("--extra-dir", default=None,
                    help="extra word folders, e.g. a Kokoro 'iris' corpus (see docs/hardware/iris_wakeword.md)")
    a = ap.parse_args()

    d = d2.build_cache_v2(a.keyword, extra_dir=a.extra_dir)
    val = build_val(d)
    best = None
    runs = []
    for jit in a.pos_jitter:
        print(f"building training windows (pos jitter {jit}) ...", flush=True)
        Xtr, ytr, cid = build_train(d, jit)
        print("train windows", Xtr.shape, "pos frac", float(ytr.mean()), flush=True)
        for ps in a.pos_scale:
            for hwt in a.hard_weight:
                hp = dict(seed=a.seed, epochs=a.epochs, epochs_mine=a.epochs_mine, rounds=a.rounds, lr=a.lr,
                          pos_jitter=jit, pos_scale=ps, hard_weight=hwt, mine_frac=a.mine_frac)
                print(f"== run pos_jitter={jit} pos_scale={ps} hard_weight={hwt}", flush=True)
                model, mu, sd, pw, mined = train_one(Xtr, ytr, cid, d, hp)
                scorer = Scorer(model, mu, sd)
                (thr, rec, fa), table = calibrate(scorer, val, a.fa_per_hour)
                print(f"   val: thr {thr:.3f} gated recall {rec:.3f} @ {fa:.2f} false wakes/h", flush=True)
                runs.append(dict(hp=hp, pos_weight=pw, thr=thr, val_gated_recall=rec, val_fa_per_hour=fa))
                if best is None or rec > best["rec"]:
                    best = dict(rec=rec, fa=fa, thr=thr, model=model, mu=mu, sd=sd, hp=hp, pw=pw,
                                mined=mined, table=table)
    print("best:", best["hp"], "val gated recall", round(best["rec"], 4), "fa/h", round(best["fa"], 2))
    if a.no_save:
        return
    torch.save({k: v.clone() for k, v in best["model"].state_dict().items()}, HERE / "weights.pt")
    np.savez(HERE / "norm.npz", mu=best["mu"].astype(np.float64), sd=best["sd"].astype(np.float64))
    rep = dict(keyword=a.keyword, float_threshold=best["thr"], device="cpu", trainer="train_fa.py",
               extra_dir=a.extra_dir,
               hparams=best["hp"], pos_weight=best["pw"], fa_per_hour_budget=a.fa_per_hour,
               val_gated_recall=best["rec"], val_false_wakes_per_hour=best["fa"],
               gate=dict(n_consec=DEFAULT_N_CONSEC, refract=DEFAULT_REFRACT),
               mining=best["mined"], sweep=runs, val_threshold_table=best["table"])
    json.dump(rep, open(HERE / "train_report.json", "w"), indent=2)
    print("saved weights.pt, norm.npz, train_report.json -> now run quantize.py")


if __name__ == "__main__":
    main()
