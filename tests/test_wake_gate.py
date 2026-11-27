"""Python side of the FPGA wake decision stage (hardware/ml/wakegate.py, wakeeval.py)."""
import sys
from pathlib import Path

import numpy as np
import pytest

ML = Path(__file__).resolve().parent.parent / "hardware" / "ml"
sys.path.insert(0, str(ML))

import frontend as fe  # noqa: E402
import wakeeval as we  # noqa: E402
from wakegate import fires_sparse, gate, gate_batch  # noqa: E402

CONFIGS = [(1, 0), (2, 0), (2, 3), (3, 4), (2, 16), (4, 1)]


class TestGateSemantics:
    def test_passthrough_n1_r0(self):
        x = [1, 0, 1, 1, 0]
        assert list(gate(x, 1, 0)) == x

    def test_needs_n_consecutive(self):
        assert list(gate([1, 0, 1, 0, 1], 2, 0)) == [0, 0, 0, 0, 0]
        assert list(gate([1, 1, 0], 2, 0)) == [0, 1, 0]

    def test_refractory_ignores_and_clears_counter(self):
        # fire at idx1; windows 2,3 ignored (even though positive); then a fresh 2-run is needed
        assert list(gate([1, 1, 1, 1, 1, 1, 1], 2, 2)) == [0, 1, 0, 0, 0, 1, 0]

    def test_one_event_for_held_keyword(self):
        f = gate([1] * 12, 2, 16)
        assert f.sum() == 1 and f[1] == 1


@pytest.mark.parametrize("n,r", CONFIGS)
def test_three_implementations_agree(n, r):
    rng = np.random.RandomState(n * 10 + r)
    x = (rng.rand(6, 400) < 0.35).astype(int)
    ref = np.stack([gate(row, n, r) for row in x])
    assert (gate_batch(x, n, r).astype(int) == ref).all()
    for row, f in zip(x, ref):
        assert fires_sparse(np.nonzero(row)[0], n, r) == f.sum()


def test_rtl_vector_files_match_reference():
    """tb/vectors/gate_*.mem (consumed by tb_wake_gate) are what the reference produces."""
    vdir = ML.parent / "tb" / "vectors"
    pos = np.array([int(t, 16) for t in (vdir / "gate_in.mem").read_text().split()])
    for k, (n, r) in enumerate(CONFIGS):
        exp = np.array([int(t, 16) for t in (vdir / f"gate_exp_{k}.mem").read_text().split()])
        assert (gate(pos, n, r) == exp).all()


class TestStreamWindows:
    def test_matches_window_features(self):
        rng = np.random.RandomState(0)
        L = rng.randint(0, 600, size=(150, 8)).astype(np.int64)
        X = we.stream_windows(L)
        assert X.shape == (150 - 39, 40)
        for t in (0, 1, 7, 8, 55, 110):
            assert (X[t] == fe.window_features(L[None], [t])[0, 0]).all()
