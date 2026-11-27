"""CLI: evaluate an int16 weight set (+ wake gate) on the held-out test split.

  python eval_wake.py --weights baseline_marvin_v1 --out eval_baseline.json   # before
  python eval_wake.py                                                          # ../rtl/weights (after)

--weights is a directory with w1/w2/b1/b2.mem and train_report.json (for SH1/keyword);
default is the weights currently wired into the RTL (hardware/rtl/weights + train_report.json).
Prints a summary table; the JSON has every number.
"""
import argparse
import json
import shutil
import tempfile
from pathlib import Path

import dataset_v2 as d2
import wakeeval as we

HERE = Path(__file__).parent
RTL_W = HERE.parent / "rtl" / "weights"


def resolve(weights):
    if weights:
        p = Path(weights)
        return p if p.is_absolute() else HERE / p
    tmp = Path(tempfile.mkdtemp(prefix="iris_w_"))
    for n in ("w1.mem", "w2.mem", "b1.mem", "b2.mem"):
        shutil.copy(RTL_W / n, tmp / n)
    shutil.copy(HERE / "train_report.json", tmp / "train_report.json")
    return tmp


def summarize(name, r):
    w = r["window"]
    print(f"\n=== {name} ===")
    print("per-window (test)      precision  recall  false-accept")
    for k in ("clean", "noisy", "background", "all"):
        v = w[k]
        print(f"  {k:<12} {v['precision']*100:8.1f}% {v['recall']*100 if v['tp']+v['fn'] else float('nan'):7.1f}% {v['false_accept_rate']*100:10.3f}%")
    print("per-clip (random alignment)        recall   false-accept")
    for k, cfgs in r["clip"].items():
        for g, v in cfgs.items():
            print(f"  {k:<6} {g:<8} {v['recall']*100:10.1f}% {v['false_accept']*100:10.2f}%")
    print("keyword inside a 3 s stream (detected by the gate, 8 phases)")
    for k, cfgs in r["stream_recall"].items():
        for g, v in cfgs.items():
            print(f"  {k:<6} {g:<8} {v['recall']*100:10.1f}%  ({v['trials']} trials)")
    print("stream false wakes per hour")
    for k, cfgs in r["stream"].items():
        for g, v in cfgs.items():
            print(f"  {k:<17} {g:<8} {v['per_hour']:8.1f}/h  ({v['fires']} in {v['hours']} h)")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--weights", default=None)
    ap.add_argument("--out", default=None)
    ap.add_argument("--keyword", default="marvin")
    a = ap.parse_args()
    m = we.load_model(resolve(a.weights))
    d = d2.build_cache_v2(a.keyword)
    r = we.evaluate(m, d)
    summarize(a.weights or "rtl/weights", r)
    if a.out:
        json.dump(r, open(a.out, "w"), indent=2)


if __name__ == "__main__":
    main()
