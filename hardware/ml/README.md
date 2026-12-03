# Keyword Spotter ML Pipeline

Training and quantization pipeline for the FPGA keyword spotter. The default keyword is **"marvin"** (Google Speech
Commands v2), a stand-in: the dataset has no "IRIS" clips. For the real wake word see
[../docs/iris_wakeword.md](../docs/iris_wakeword.md).

## Quick start

The trained weights are already in `hardware/rtl/weights/`, so none of this is needed to simulate the RTL. Retraining
**overwrites** those weights, test vectors in `hardware/tb/vectors/`, `train_report.json` and the `SHIFT1` value in
`hardware/rtl/basys3_top.v`.

Run everything from `hardware/ml`:

```bash
pip install -r requirements.txt
python dataset.py --download     # Speech Commands v2 (about 2.3 GB) -> ~/tools/datasets (or IRIS_DATASETS)
python dataset_v2.py             # cache with noisy copies in every split and word ids
python train_fa.py --epochs 40 --epochs-mine 20 --pos-jitter 3 8 12 --pos-scale 0.5 1.0 --hard-weight 4
python quantize.py               # -> rtl/weights/{w1,w2,b1,b2}.mem, demo vectors, tb/vectors/nn_*.mem, patches SHIFT1
python gen_fe_vectors.py         # front-end testbench stimulus + expected features
python gen_system_vectors.py     # real-clip stimulus for tb_basys3_mic
python gen_gate_vectors.py       # wake-gate testbench vectors
python eval_wake.py --out eval_after.json
```

`train_fa.py` tries every combination of the listed values and keeps the one with the best validation recall within a
budget of 3 false wakes per hour. The values and epoch counts above are the ones used for the current weights (recorded
in `train_report.json`). It writes `weights.pt`, `norm.npz` and `train_report.json`. The files `weights.pt` and
`norm.npz` are not part of the public repository, so `quantize.py` needs a training run first.

`train_fa.py` options (defaults in brackets): `--keyword` (marvin), `--epochs` (30), `--epochs-mine` (15), `--rounds`
(3), `--lr` (0.003), `--pos-jitter` (8), `--pos-scale` (0.5), `--hard-weight` (6.0), `--mine-frac` (0.01),
`--fa-per-hour` (3.0), `--seed` (0), `--no-save`, `--extra-dir`.

`eval_before.json` holds the evaluation of the earlier baseline network, whose weights are not published. Results and how
to read them: [../docs/architecture.md](../docs/architecture.md), Phase 5b.

### Baseline trainer

`train.py` is the earlier, simpler trainer: `--keyword` (marvin), `--epochs` (40), `--lr` (0.002), `--fa_target`
(0.005), `--seed` (0). To use it, run it instead of `dataset_v2.py` and `train_fa.py`, then run `quantize.py`.

## What is in here

- `frontend.py`: the bit-exact integer model of `rtl/audio_fe.v` (Hann window, DFT, 8 log bands x 5 time slots). The
  features are 40 signed integers with the mean removed. `features.py` wraps it.
- `dataset.py`, `dataset_v2.py`: Speech Commands loading and feature caches, split by the dataset's official validation
  and testing lists.
- `model.py`: two-layer MLP, Linear(40 to 64), ReLU, Linear(64 to 2).
- `quantize.py`: folds feature normalisation into layer 1, writes INT16 weights and INT32 biases, picks the layer-1
  shift and folds the decision threshold into `b2.mem`, so hardware wakes when logit1 > logit0.
- `nnref.py`: bit-exact fixed-point model of `rtl/nn_seq.v`.
- `wakegate.py`: bit-exact model of `rtl/wake_gate.v`. `wakeeval.py` and `eval_wake.py` measure the network per window,
  per clip and on continuous streams, with and without the gate.

## Weight file format

Plain text, one two's complement hexadecimal value per line.

| File | Lines | Hex digits | Order |
|---|---|---|---|
| `w1.mem` | 2560 | 4 (INT16) | row-major [input][hidden] |
| `w2.mem` | 128 | 4 (INT16) | row-major [hidden][class] |
| `b1.mem` | 64 | 8 (INT32) | [hidden] |
| `b2.mem` | 2 | 8 (INT32) | [class] |
