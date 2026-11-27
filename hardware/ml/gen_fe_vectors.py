"""Generate front-end testbench stimulus + expected features (bit-exact model).

Writes tb/vectors/fe_in.mem   (24-bit I2S words, one per line; 18-bit precision like the mic)
       tb/vectors/fe_exp.mem  (expected 40 x int16 features per emitted window)
Stimulus = synthetic chirp/tones/noise (deterministic) for 24 frames followed by 24
frames of a real Speech Commands clip when the dataset is present (else more synthetic).
"""
import sys
from pathlib import Path
import numpy as np
import frontend as fe

NFR = 48
out = Path(__file__).resolve().parent.parent / "tb" / "vectors"
out.mkdir(exist_ok=True)
rng = np.random.RandomState(1234)
n = NFR * fe.HOP
t = np.arange(n)
x = rng.randn(n) * 300
# amplitude-modulated multi-tone + sweep
x += 6000 * np.sin(2 * np.pi * (200 + 1800 * t / n) * t / 16000) * (0.5 + 0.5 * np.sin(2 * np.pi * t / 4000))
x += 3000 * np.sin(2 * np.pi * 3100 * t / 16000) * (t > n // 2)
x += 2500 * np.sin(2 * np.pi * 5200 * t / 16000) * ((t // 3000) % 2)
x = np.clip(np.round(x), -32768, 32767).astype(np.int64)
clip = Path.home() / "tools" / "datasets" / "speech_commands_v0.02" / "marvin"
try:
    import soundfile as sf
    w = sorted(clip.glob("*.wav"))[3]
    r, _ = sf.read(str(w), dtype="int16")
    r = np.pad(r.astype(np.int64), (0, 16000 - len(r)))
    x[24 * fe.HOP:24 * fe.HOP + 24 * fe.HOP] = r[:24 * fe.HOP] // 1
except Exception as e:  # dataset absent: keep synthetic
    print("real clip not used:", e)
# the mic has 18-bit precision in a 24-bit word: s16 << 8 (low 8 bits zero)
words24 = (x.astype(np.int64) << 8) & 0xFFFFFF
fe.write_mem(out / "fe_in.mem", words24, 6)
res = fe.stream_features(x)
assert [e for e, _ in res] == [40, 48]
fe.write_mem(out / "fe_exp.mem", np.concatenate([v for _, v in res]), 4)
print("wrote", len(words24), "samples,", len(res), "feature vectors")
print(res[0][1])
