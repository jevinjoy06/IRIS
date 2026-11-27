"""Stimulus + expected output for tb_wake_gate (rtl/wake_gate.v vs wakegate.py).

  python gen_gate_vectors.py

Writes hardware/tb/vectors/gate_in.mem (one 0/1 decision per window) and
gate_exp_<k>.mem (expected fire per window) for each config in CONFIGS; the bench
instantiates one wake_gate per config and compares every window.
"""
from pathlib import Path

import numpy as np

import frontend as fe
from wakegate import gate

VDIR = Path(__file__).resolve().parent.parent / "tb" / "vectors"
CONFIGS = [(1, 0), (2, 0), (2, 3), (3, 4), (2, 16), (4, 1)]   # (N_CONSEC, REFRACT)
N_WINDOWS = 800


def make_stream(seed=11):
    """Bursty decisions: isolated blips, runs of 2..6, long quiet stretches, long runs."""
    rng = np.random.RandomState(seed)
    out = []
    while len(out) < N_WINDOWS:
        kind = rng.choice(["blip", "run", "quiet", "long", "pair_gap"], p=[.3, .25, .2, .1, .15])
        if kind == "blip":
            out += [1, 0]
        elif kind == "run":
            out += [1] * rng.randint(2, 7) + [0]
        elif kind == "quiet":
            out += [0] * rng.randint(3, 30)
        elif kind == "long":
            out += [1] * rng.randint(20, 40) + [0] * 2
        else:
            out += [1, 0, 1, 0, 1, 1]
    return np.array(out[:N_WINDOWS], dtype=np.int64)


def main():
    pos = make_stream()
    fe.write_mem(VDIR / "gate_in.mem", pos, 1)
    for k, (n, r) in enumerate(CONFIGS):
        f = gate(pos, n, r)
        fe.write_mem(VDIR / f"gate_exp_{k}.mem", f, 1)
        print(f"config {k}: N={n} REFRACT={r} -> {int(f.sum())} events in {len(pos)} windows "
              f"({int(pos.sum())} positive windows)")
    (VDIR / "gate_params.vh").write_text(
        "localparam GATE_WINDOWS = %d;\n" % N_WINDOWS
        + "".join("localparam GATE_N%d = %d; localparam GATE_R%d = %d;\n" % (k, n, k, r)
                  for k, (n, r) in enumerate(CONFIGS)))


if __name__ == "__main__":
    main()
