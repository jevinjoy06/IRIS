"""Bit-exact integer model of the IRIS FPGA audio front-end (rtl/frontend/*.v).

Pipeline (all integer arithmetic, identical to the RTL):

  24-bit I2S sample -> s = sample[23:8]            (int16)
  frame of 256 samples, no overlap (16 ms @ 16 kHz)
  xw[n] = (s[n] * HANN[n]) >>> 15                  (HANN = Q15 periodic Hann)
  for bin k = 2..127:
      re = sum xw[n]*COS[(k*n)&255],  im = sum xw[n]*SIN[(k*n)&255]   (Q15 tables)
      P[k] = (re>>>16)^2 + (im>>>16)^2
  E[b]  = sum of P[k] over band b (BAND_EDGES), 8 bands
  L[b]  = log2-ish(E[b]) with 4 fractional bits (priority-encoder + 4-bit mantissa)
  slot  = 8 frames (128 ms): S[b] = sum of the 8 L[b] values >> 3
  window = 5 slots (640 ms): v[slot*8 + band] = S[slot][b]   (slot 0 = oldest)
  feature[i] = v[i] - ((sum(v) * 1638) >> 16)       (mean removal, level invariance)

feature vector = 40 signed int16 = the nn_seq input.
"""

import numpy as np

N_FFT = 256
HOP = 256
N_BANDS = 8
BAND_EDGES = [2, 4, 7, 11, 17, 27, 42, 67, 128]   # DFT bins (62.5 Hz each)
FRAMES_PER_SLOT = 8
SLOTS = 5
N_FEATURES = N_BANDS * SLOTS
FRAMES_PER_WINDOW = FRAMES_PER_SLOT * SLOTS        # 40 frames = 640 ms
MEAN_MUL = 1638                                    # ~65536/40
RE_SHIFT = 16

_n = np.arange(N_FFT)
HANN = np.round(32767 * 0.5 * (1 - np.cos(2 * np.pi * _n / N_FFT))).astype(np.int64)
SIN_TAB = np.round(32767 * np.sin(2 * np.pi * _n / N_FFT)).astype(np.int64)
COS_TAB = np.array([SIN_TAB[(m + 64) & 255] for m in range(256)], dtype=np.int64)

BINS = np.arange(BAND_EDGES[0], BAND_EDGES[-1])
BAND_OF_BIN = np.zeros(len(BINS), dtype=np.int64)
for _b in range(N_BANDS):
    BAND_OF_BIN[(BINS >= BAND_EDGES[_b]) & (BINS < BAND_EDGES[_b + 1])] = _b

# DFT matrices (256, nbins) built from the same tables the RTL ROM holds.
_idx = (np.outer(_n, BINS)) & 255
_C = COS_TAB[_idx].astype(np.float64)
_S = SIN_TAB[_idx].astype(np.float64)
_CS = np.concatenate([_C, _S], axis=1)            # (256, 2*nbins)
_BAND_MAT = np.zeros((len(BINS), N_BANDS), dtype=np.int64)
for _i, _b in enumerate(BAND_OF_BIN):
    _BAND_MAT[_i, _b] = 1


def hann_window_samples(frames):
    """frames: (..., 256) int array of int16 samples -> windowed int64."""
    return (frames.astype(np.int64) * HANN) >> 15


def log_fixed(E):
    """E: int64 array (>=0) -> int64 log2*16 approximation (matches RTL)."""
    E = np.asarray(E, dtype=np.int64)
    out = np.zeros_like(E)
    nz = E > 0
    e = E[nz]
    # E < 2^53 so float64 frexp is exact
    _, ex = np.frexp(e.astype(np.float64))
    p = ex.astype(np.int64) - 1
    up = p >= 4
    frac = np.where(
        up,
        (e >> np.clip(p - 4, 0, 62)) & 15,
        (e << np.clip(4 - p, 0, 62)) & 15,
    )
    out[nz] = p * 16 + frac
    return out


def frame_logs(samples16):
    """int16 samples (n,) or (B, n) -> (B, nframes, 8) int64 frame log energies."""
    s = np.asarray(samples16)
    if s.ndim == 1:
        s = s[None]
    B, n = s.shape
    nf = n // HOP
    fr = s[:, : nf * HOP].reshape(B * nf, N_FFT)
    return _frames_to_logs(fr).reshape(B, nf, N_BANDS)


def _frames_to_logs(fr, chunk=50000):
    out = []
    for i in range(0, len(fr), chunk):
        xw = hann_window_samples(fr[i:i + chunk]).astype(np.float64)
        d = xw @ _CS                              # exact: |sum| < 2^38 < 2^53
        d = d.astype(np.int64) >> RE_SHIFT
        nb = len(BINS)
        P = d[:, :nb] ** 2 + d[:, nb:] ** 2
        E = P @ _BAND_MAT
        out.append(log_fixed(E))
    return np.concatenate(out, axis=0)


def window_features(L, offsets=None):
    """L: (B, nframes, 8) frame logs. Returns (B, n_offsets, 40) int64 features for
    windows starting at each frame offset in `offsets` (default all valid)."""
    L = np.asarray(L, dtype=np.int64)
    if L.ndim == 2:
        L = L[None]
    B, nf, _ = L.shape
    if offsets is None:
        offsets = range(0, nf - FRAMES_PER_WINDOW + 1)
    outs = []
    for t in offsets:
        w = L[:, t:t + FRAMES_PER_WINDOW, :].reshape(B, SLOTS, FRAMES_PER_SLOT, N_BANDS)
        v = (w.sum(axis=2) >> 3).reshape(B, N_FEATURES)
        mean = (v.sum(axis=1, keepdims=True) * MEAN_MUL) >> 16
        outs.append(v - mean)
    return np.stack(outs, axis=1)


def stream_features(samples16):
    """Model of the streaming RTL: returns list of (frame_count, 40 features) emitted
    every 8 frames once 5 slots exist."""
    L = frame_logs(samples16)[0]
    res = []
    for end in range(FRAMES_PER_WINDOW, len(L) + 1, FRAMES_PER_SLOT):
        res.append((end, window_features(L[None], [end - FRAMES_PER_WINDOW])[0, 0]))
    return res


def s24_to_s16(x24):
    """24-bit two's complement stream words -> int16 (top 16 bits)."""
    x = np.asarray(x24, dtype=np.int64)
    x = np.where(x >= (1 << 23), x - (1 << 24), x)
    return (x >> 8).astype(np.int64)


def write_mem(path, values, width_hex):
    mask = (1 << (4 * width_hex)) - 1
    with open(path, "w") as f:
        for v in values:
            f.write("%0*x\n" % (width_hex, int(v) & mask))


def write_rom_tables(outdir):
    """Write the sine / hann ROM images used by the RTL ($readmemh)."""
    write_mem(f"{outdir}/sin_rom.mem", SIN_TAB, 4)
    write_mem(f"{outdir}/hann_rom.mem", HANN, 4)
