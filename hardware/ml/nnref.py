"""Fixed-point reference of rtl/nn_seq.v (bit-exact with USE_BIAS=1, SHIFT1=sh)."""
import numpy as np


def nn_int(x, w1, b1, w2, b2, sh):
    """x (M,40) int, w1 (40,64) int16, b1 (64,) int32, w2 (64,2) int16, b2 (2,) int32.
    Returns (acc2 (M,2) int64 logits, hidden (M,64))."""
    x = np.asarray(x, dtype=np.int64)
    acc1 = x @ w1.astype(np.int64) + b1.astype(np.int64)
    assert acc1.min() > -(1 << 31) and acc1.max() < (1 << 31), "layer1 int32 overflow"
    h = np.clip(acc1 >> sh, 0, 32767)
    acc2 = h @ w2.astype(np.int64) + b2.astype(np.int64)
    assert acc2.min() > -(1 << 31) and acc2.max() < (1 << 31), "layer2 int32 overflow"
    return acc2, h


def load_mem(path, width_bits):
    vals = []
    for ln in open(path):
        ln = ln.strip()
        if ln:
            v = int(ln, 16)
            if v >= 1 << (width_bits - 1):
                v -= 1 << width_bits
            vals.append(v)
    return np.array(vals, dtype=np.int64)
