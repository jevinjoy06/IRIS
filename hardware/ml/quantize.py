"""Fold feature normalisation into layer 1, quantise to INT16/INT32, export .mem files,
and evaluate the bit-exact fixed-point network (nnref.py) on the held-out test set.

  python quantize.py            # after train.py

Fixed-point scheme (matches rtl/nn_seq.v with USE_BIAS=1, SHIFT1=SH1):
  x      : int16 features from the front-end (mean-removed log band energies)
  W1q    : int16 = round(W1/sigma * S1)           (normalisation folded in)
  b1q    : int32 = round((b1 - sum W1 mu/sigma) * S1)
  hidden : clip(( x@W1q + b1q ) >>> SH1, 0, 32767)
  W2q    : int16 = round(W2 * S2),  b2q : int32 in the layer-2 accumulator scale
  logits : hidden@W2q + b2q ; wake = logit1 > logit0
  The float decision threshold from train.py is folded into b2q[1].
"""
import json
import re
from pathlib import Path

import numpy as np
import torch

import dataset as ds
import dataset_v2 as d2
import frontend as fe
import nnref
from model import KeywordMLP
from train import metrics, clip_level

HERE = Path(__file__).parent
HW = HERE.parent
WDIR = HW / "rtl" / "weights"
VDIR = HW / "tb" / "vectors"


def main():
    rep = json.load(open(HERE / "train_report.json"))
    keyword, thr = rep["keyword"], rep["float_threshold"]
    nz = np.load(HERE / "norm.npz"); mu, sd = nz["mu"], nz["sd"]
    model = KeywordMLP(40, 64, 2)
    model.load_state_dict(torch.load(HERE / "weights.pt", map_location="cpu"))
    W1 = model.fc1.weight.detach().numpy().astype(np.float64)    # (64,40)
    b1 = model.fc1.bias.detach().numpy().astype(np.float64)
    W2 = model.fc2.weight.detach().numpy().astype(np.float64)    # (2,64)
    b2 = model.fc2.bias.detach().numpy().astype(np.float64)
    W1f = W1 / sd[None, :]
    b1f = b1 - W1f @ mu

    # train_fa.py models were trained/calibrated on the v2 cache (adds noisy copies per split)
    d = d2.build_cache_v2(keyword, extra_dir=rep.get("extra_dir")) if rep.get("trainer") == "train_fa.py" \
        else ds.build_cache(keyword)
    Xtr, ytr, _ = ds.window_set(d, 0, neg_offsets=[0, 8, 16])
    # layer-1 scale: int16 weights; keep int32 accumulator safe
    S1 = 30000.0 / np.abs(W1f).max()
    acc1 = (Xtr @ (W1f.T * S1)) + b1f * S1            # float, in acc units
    hi = np.quantile(np.maximum(acc1, 0), 0.9999)
    SH1 = max(0, int(np.ceil(np.log2(hi / 4000.0))))
    S2 = 2000.0 / np.abs(W2).max()
    Sacc2 = S1 * S2 / (1 << SH1)
    w1q = np.round(W1f.T * S1).astype(np.int64).clip(-32768, 32767)       # (40,64)
    b1q = np.round(b1f * S1).astype(np.int64)
    w2q = np.round(W2.T * S2).astype(np.int64).clip(-32768, 32767)        # (64,2)
    b2q = np.round(b2 * (S1 * S2 / (1 << SH1))).astype(np.int64)
    b2q[1] -= int(round(thr * S1 * S2 / (1 << SH1)))                      # decision threshold
    print(f"S1={S1:.3f} SH1={SH1} S2={S2:.3f}  w1 range {w1q.min()}..{w1q.max()}  w2 {w2q.min()}..{w2q.max()}")

    # --- write .mem files ---
    fe.write_mem(WDIR / "w1.mem", w1q.reshape(-1), 4)            # row-major [input][hidden]
    fe.write_mem(WDIR / "w2.mem", w2q.reshape(-1), 4)            # [hidden][class]
    fe.write_mem(WDIR / "b1.mem", b1q, 8)
    fe.write_mem(WDIR / "b2.mem", b2q, 8)
    top = HW / "rtl" / "basys3_top.v"
    t = top.read_text()
    t = re.sub(r"(parameter SHIFT1\s*=\s*)\d+", rf"\g<1>{SH1}", t)
    top.write_text(t)

    # --- evaluate the fixed-point network ---
    Xte, yte, ci = ds.window_set(d, 2)
    logit, _ = nnref.nn_int(Xte, w1q, b1q, w2q, b2q, SH1)
    sc = (logit[:, 1] - logit[:, 0]).astype(np.float64)
    res = dict(keyword=keyword, SH1=SH1, S1=S1, S2=S2,
               test_int=metrics(sc, yte, 0.0))
    def scorefn(X):
        l, _ = nnref.nn_int(X, w1q, b1q, w2q, b2q, SH1)
        return (l[:, 1] - l[:, 0]).astype(np.float64)
    res["test_clip_level_int"] = clip_level(d, 2, scorefn, 0.0, np.random.RandomState(5))
    # agreement with the float model
    Xn = torch.tensor((Xte - mu) / sd, dtype=torch.float32)
    with torch.no_grad():
        o = model(Xn); fl = (o[:, 1] - o[:, 0]).numpy() - thr
    res["int_vs_float_decision_agreement"] = float(((fl > 0) == (sc > 0)).mean())
    rep.update(res)
    json.dump(rep, open(HERE / "train_report.json", "w"), indent=2)
    print(json.dumps(res, indent=2))

    # --- test vectors for tb_nn_seq_trained and demo canned features ---
    rng = np.random.RandomState(7)
    pos = np.where((yte == 1) & (sc > 0))[0]
    neg = np.where((yte == 0) & (sc <= 0))[0]
    # strongest-margin examples for the demo (robust to Python/RTL equality either way)
    p0 = pos[np.argmax(sc[pos])]; n0 = neg[np.argmin(sc[neg])]
    fe.write_mem(WDIR / "demo_feat_pos.mem", Xte[p0], 4)
    fe.write_mem(WDIR / "demo_feat_neg.mem", Xte[n0], 4)
    fp = np.where((yte == 0) & (sc > 0))[0]
    fn = np.where((yte == 1) & (sc <= 0))[0]
    pick = np.concatenate([rng.choice(pos, 12, replace=False), rng.choice(neg, 12, replace=False),
                           fp[:4], fn[:4], [p0, n0]])
    xv = Xte[pick]
    lg, _ = nnref.nn_int(xv, w1q, b1q, w2q, b2q, SH1)
    # include saturation / extremes
    ext = np.stack([np.full(40, 500), np.full(40, -500), np.zeros(40, dtype=np.int64)])
    lge, _ = nnref.nn_int(ext, w1q, b1q, w2q, b2q, SH1)
    xv = np.concatenate([xv, ext]); lg = np.concatenate([lg, lge])
    fe.write_mem(VDIR / "nn_x.mem", xv.reshape(-1), 4)
    fe.write_mem(VDIR / "nn_exp.mem", lg.reshape(-1), 8)
    (VDIR / "nn_count.txt").write_text(f"{len(xv)}\n")
    vh = "localparam NN_SHIFT1 = %d;\nlocalparam NN_VECS = %d;\n" % (SH1, len(xv))
    (VDIR / "nn_params.vh").write_text(vh)
    print("test vectors:", len(xv), " SHIFT1 =", SH1)


if __name__ == "__main__":
    main()
