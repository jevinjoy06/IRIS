"""Train the 40->64->2 keyword MLP on hardware front-end features.

  python train.py --keyword marvin
Writes weights.pt + norm.npz (mean/std of the integer features) and reports
held-out metrics. Then run quantize.py.
"""
import argparse
import json
from pathlib import Path

import numpy as np
import torch
import torch.nn as nn

import dataset as ds
import frontend as fe
from model import KeywordMLP

HERE = Path(__file__).parent


def metrics(score, y, thr):
    pred = score > thr
    tp = int(((pred == 1) & (y == 1)).sum()); fp = int(((pred == 1) & (y == 0)).sum())
    fn = int(((pred == 0) & (y == 1)).sum()); tn = int(((pred == 0) & (y == 0)).sum())
    return dict(acc=(tp + tn) / len(y), precision=tp / max(tp + fp, 1), recall=tp / max(tp + fn, 1),
                false_accept_rate=fp / max(fp + tn, 1), tp=tp, fp=fp, fn=fn, tn=tn)


def clip_level(d, split, scorefn, thr, rng, nmax=22):
    """Streaming-style: random slot alignment, windows every 8 frames; clip fires if any window does."""
    sel = np.where(d["split"] == split)[0]
    L = d["logs"]
    t0 = rng.randint(0, 8, size=len(sel))
    fired = np.zeros(len(sel), bool)
    for step in range(3):
        t = t0 + 8 * step
        ok = t <= nmax
        for tv in np.unique(t[ok]):
            m = np.where(ok & (t == tv))[0]
            s = scorefn(fe.window_features(L[sel[m]], [tv])[:, 0])
            fired[m] |= s > thr
    y = d["label"][sel]
    pos, neg = y == 1, y == 0
    return dict(clip_recall=float(fired[pos].mean()), clip_false_accept=float(fired[neg].mean()),
                n_pos=int(pos.sum()), n_neg=int(neg.sum()))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--keyword", default="marvin")
    ap.add_argument("--epochs", type=int, default=40)
    ap.add_argument("--lr", type=float, default=2e-3)
    ap.add_argument("--fa_target", type=float, default=0.005, help="val negative-window FA used to set threshold")
    ap.add_argument("--seed", type=int, default=0)
    a = ap.parse_args()
    torch.manual_seed(a.seed)
    rng = np.random.RandomState(a.seed)
    dev = "cuda" if torch.cuda.is_available() else "cpu"
    print("device", dev)

    d = ds.build_cache(a.keyword)
    Xtr, ytr, _ = ds.window_set(d, 0, neg_offsets=list(range(0, 23, 1)))
    Xva, yva, _ = ds.window_set(d, 1)
    Xte, yte, _ = ds.window_set(d, 2)
    print("train", Xtr.shape, ytr.mean(), "val", Xva.shape, "test", Xte.shape)
    mu = Xtr.mean(0); sd = Xtr.std(0) + 1e-3
    np.savez(HERE / "norm.npz", mu=mu, sd=sd)

    def prep(X): return torch.tensor((X - mu) / sd, dtype=torch.float32)
    Ttr, Tva, Tte = prep(Xtr).to(dev), prep(Xva).to(dev), prep(Xte).to(dev)
    Ytr = torch.tensor(ytr).to(dev)
    model = KeywordMLP(40, 64, 2).to(dev)
    opt = torch.optim.Adam(model.parameters(), lr=a.lr, weight_decay=1e-5)
    sched = torch.optim.lr_scheduler.CosineAnnealingLR(opt, a.epochs)
    wts = torch.tensor([1.0, float((ytr == 0).sum() / max((ytr == 1).sum(), 1)) ** 0.5], device=dev)
    lossf = nn.CrossEntropyLoss(weight=wts)

    def score(T):
        model.eval()
        with torch.no_grad():
            o = model(T)
            return (o[:, 1] - o[:, 0]).cpu().numpy()

    best = (-1, None)
    for ep in range(a.epochs):
        model.train()
        perm = torch.randperm(len(Ttr), device=dev)
        tot = 0
        for i in range(0, len(perm), 1024):
            idx = perm[i:i + 1024]
            xb = Ttr[idx] + 0.05 * torch.randn_like(Ttr[idx])
            opt.zero_grad(); loss = lossf(model(xb), Ytr[idx]); loss.backward(); opt.step(); tot += loss.item()
        sched.step()
        sv = score(Tva)
        # recall at val FA target
        thr = np.quantile(sv[yva == 0], 1 - a.fa_target)
        rec = (sv[yva == 1] > thr).mean()
        if rec > best[0]:
            best = (rec, {k: v.clone() for k, v in model.state_dict().items()})
        if ep % 5 == 0 or ep == a.epochs - 1:
            print(f"ep {ep} loss {tot / (len(perm) / 1024):.4f} val recall@FA{a.fa_target}: {rec:.3f}", flush=True)
    model.load_state_dict(best[1])
    torch.save({k: v.cpu() for k, v in model.state_dict().items()}, HERE / "weights.pt")
    sv, st = score(Tva), score(Tte)
    thr = float(np.quantile(sv[yva == 0], 1 - a.fa_target))
    res = dict(keyword=a.keyword, float_threshold=thr, device=dev,
               val=metrics(sv, yva, thr), test_float=metrics(st, yte, thr))
    res["test_clip_level_float"] = clip_level(
        d, 2, lambda X: score(prep(X).to(dev)), thr, np.random.RandomState(5))
    json.dump(res, open(HERE / "train_report.json", "w"), indent=2)
    print(json.dumps(res, indent=2))


if __name__ == "__main__":
    main()
