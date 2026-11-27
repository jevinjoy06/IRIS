"""Stimulus for tb_basys3_mic: a real held-out keyword clip played through the mic model.
Picks a test-split clip for which the fixed-point model (front-end + network) is
positive on at least 2 of the 3 windows ending at frames 40, 48, 56 (so the wake gate,
N consecutive windows, fires); writes the sample words and the expected number of 'W'
bytes = gate(window decisions) from wakegate.py (same N/REFRACT as basys3_top)."""
from pathlib import Path
import re
import numpy as np
import dataset as ds
import frontend as fe
import nnref
from wakegate import DEFAULT_N_CONSEC, DEFAULT_REFRACT, gate

HW = Path(__file__).resolve().parent.parent
W = HW / "rtl" / "weights"
w1 = nnref.load_mem(W / "w1.mem", 16).reshape(40, 64)
w2 = nnref.load_mem(W / "w2.mem", 16).reshape(64, 2)
b1 = nnref.load_mem(W / "b1.mem", 32); b2 = nnref.load_mem(W / "b2.mem", 32)
sh = int(re.search(r"parameter SHIFT1\s*=\s*(\d+)", (HW / "rtl" / "basys3_top.v").read_text()).group(1))
NFR = 56
best = None
for rel, word, sp in ds.list_clips():
    if word != "marvin" or sp != "test":
        continue
    x = ds._read(ds.SC_DIR / rel)[:NFR * fe.HOP]
    res = fe.stream_features(x)
    assert [e for e, _ in res] == [40, 48, 56]
    lg, _ = nnref.nn_int(np.stack([v for _, v in res]), w1, b1, w2, b2, sh)
    wake = (lg[:, 1] > lg[:, 0]).astype(int)
    fires = int(gate(wake, DEFAULT_N_CONSEC, DEFAULT_REFRACT).sum())
    if fires >= 1 and (best is None or wake.sum() > best[0]):
        best = (wake.sum(), rel, x, wake, fires)
        if wake.sum() == 3:
            break
n, rel, x, wake, fires = best
print("clip", rel, "wake per window", wake, "-> gated 'W' bytes", fires)
fe.write_mem(HW / "tb" / "vectors" / "sys_in.mem", (x << 8) & 0xFFFFFF, 6)
(HW / "tb" / "vectors" / "sys_wakes.txt").write_text(f"{fires}\n")
