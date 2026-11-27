"""Hardware-friendly feature extraction (replaces the earlier librosa log-mel).

The FPGA cannot compute a floating-point mel spectrogram, so the features are
defined by the bit-exact integer model in frontend.py: 8 log band energies x 5
time slots (640 ms window) = 40 INT features, mean-removed.
"""
import numpy as np
from frontend import (frame_logs, window_features, FRAMES_PER_WINDOW, N_FEATURES,
                      HOP)


def to_int16(audio):
    a = np.asarray(audio)
    if a.dtype.kind == "f":
        a = np.round(np.clip(a, -1.0, 1.0) * 32767)
    return a.astype(np.int64)


def extract_features(audio, offset_frames=None):
    """audio: float [-1,1] or int16 mono 16 kHz, >= 640 ms. Returns (40,) int64
    features of the 40-frame window starting at `offset_frames` (default: window
    centred in the clip)."""
    L = frame_logs(to_int16(audio))
    nf = L.shape[1]
    if nf < FRAMES_PER_WINDOW:
        pad = np.zeros((1, FRAMES_PER_WINDOW - nf, L.shape[2]), dtype=L.dtype)
        L = np.concatenate([L, pad], axis=1)
        nf = FRAMES_PER_WINDOW
    t = (nf - FRAMES_PER_WINDOW) // 2 if offset_frames is None else offset_frames
    return window_features(L, [t])[0, 0]
