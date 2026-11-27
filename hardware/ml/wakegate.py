"""Bit-exact Python reference of rtl/wake_gate.v (the decision stage after nn_seq).

The network emits one positive/negative decision per inference (every 8 audio
frames, ~128 ms). The gate turns that stream into at most one wake event per
refractory period:

  * a wake event needs `n_consec` consecutive positive windows;
  * after an event the next `refract` windows are ignored entirely (and the
    consecutive counter is cleared), so a held keyword / reverberant tail does
    not send a second 'W'.

State update per inference result `p` (1 = class 1):
    if refr > 0:   refr -= 1; cnt = 0; fire = 0
    elif p:        cnt += 1;  if cnt == n_consec: fire = 1; cnt = 0; refr = refract
    else:          cnt = 0
`n_consec = 1, refract = 0` is a pass-through (the pre-gate behaviour).
"""
import numpy as np

DEFAULT_N_CONSEC = 2
DEFAULT_REFRACT = 16      # windows: 16 * 128 ms = 2.05 s


def gate(pos, n_consec=DEFAULT_N_CONSEC, refract=DEFAULT_REFRACT):
    """pos: 1-D 0/1 sequence of per-window decisions -> 0/1 array of wake events."""
    pos = np.asarray(pos).astype(int).ravel()
    fire = np.zeros(len(pos), dtype=np.int8)
    cnt = 0
    refr = 0
    for i, p in enumerate(pos):
        if refr > 0:
            refr -= 1
            cnt = 0
        elif p:
            cnt += 1
            if cnt >= n_consec:
                fire[i] = 1
                cnt = 0
                refr = refract
        else:
            cnt = 0
    return fire


def gate_batch(pos, n_consec=DEFAULT_N_CONSEC, refract=DEFAULT_REFRACT):
    """pos: (B, T) decisions; each row is an independent stream. Vectorised over B."""
    pos = np.asarray(pos).astype(bool)
    B, T = pos.shape
    fire = np.zeros((B, T), dtype=bool)
    cnt = np.zeros(B, dtype=np.int64)
    refr = np.zeros(B, dtype=np.int64)
    for t in range(T):
        in_ref = refr > 0
        p = pos[:, t]
        cnt = np.where(in_ref | ~p, 0, cnt + 1)
        f = (~in_ref) & p & (cnt >= n_consec)
        fire[:, t] = f
        cnt = np.where(f, 0, cnt)
        refr = np.where(f, refract, np.where(in_ref, refr - 1, refr))
    return fire


def fires_sparse(pos_idx, n_consec=DEFAULT_N_CONSEC, refract=DEFAULT_REFRACT):
    """Number of wake events, given only the sorted indices of the positive windows
    (equivalent to gate(...).sum(), but O(#positives): for long streams)."""
    cnt, prev, blocked, fires = 0, -10, -1, 0
    for i in pos_idx:
        if i <= blocked:            # refractory window: ignored, counter stays cleared
            cnt, prev = 0, i
            continue
        cnt = cnt + 1 if i == prev + 1 else 1
        prev = i
        if cnt >= n_consec:
            fires += 1
            cnt = 0
            blocked = i + refract
    return fires
