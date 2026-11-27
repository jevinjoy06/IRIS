# Keyword Spotter ML Pipeline

Complete training and quantization pipeline for the FPGA keyword spotter.

## Quick Start

### 1. Install dependencies
```bash
pip install -r requirements.txt
```

### 2. Train the model
```bash
python train.py
```

Options:
- `--keyword yes` — keyword to detect (default: "yes")
- `--epochs 30` — number of training epochs
- `--lr 0.001` — learning rate
- `--batch 64` — batch size
- `--output weights.pt` — output model file

The script will:
- Download Google Speech Commands v2 (~2.3GB) on first run
- Extract log-mel features from audio clips
- Train a 2-layer MLP: 40 → 64 → 2
- Save the best model to `hardware/ml/weights.pt`
- Print final validation accuracy

### 3. Quantize and export weights
```bash
python quantize.py
```

This will:
- Load the trained model
- Quantize weights to INT16 (symmetric per-tensor)
- Export to Verilog .mem files:
  - `hardware/rtl/weights/w1.mem` (2560 values = 40×64 row-major)
  - `hardware/rtl/weights/w2.mem` (128 values = 64×2 row-major)
  - `hardware/rtl/weights/b1.mem` (64 values, for reference)
  - `hardware/rtl/weights/b2.mem` (2 values, for reference)
- Print scale factors needed to interpret logits in hardware

## Architecture

**Feature Extraction** (`features.py`)
- Input: 16kHz mono audio (-1 to +1 normalized)
- Process: STFT → log-mel spectrogram (40 bins)
- Output: (40,) mean-pooled features per audio clip

**Dataset** (`dataset.py`)
- Source: Google Speech Commands v2 (~2GB)
- Positive class: target keyword samples
- Negative class: random samples from other keywords + background noise mixing
- 80/20 train/val split

**Model** (`model.py`)
- 2-layer MLP: Linear(40→64) → ReLU → Linear(64→2)
- Simple, deterministic, exactly matches Verilog implementation

**Training** (`train.py`)
- Adam optimizer with CrossEntropyLoss
- Saves best model on validation accuracy
- CPU-friendly (also supports CUDA)

**Quantization** (`quantize.py`)
- Symmetric per-tensor INT16 quantization
- Formula: `scale = 32767.0 / max(|W|)`, then `W_int16 = round(W * scale)`
- Two's complement hex export for Verilog `$readmemh`

## Weight File Format

Each .mem file is plain text, one hexadecimal value per line (4 digits, two's complement):
```
0000  # zero
0001  # one
ffff  # -1
8000  # -32768 (min)
7fff  # 32767 (max)
```

### w1.mem (2560 lines)
40×64 weight matrix, row-major order:
```
Line 0:     w1[0, 0]
Line 1:     w1[0, 1]
...
Line 63:    w1[0, 63]
Line 64:    w1[1, 0]
...
Line 2559:  w1[39, 63]
```

### w2.mem (128 lines)
64×2 weight matrix, row-major order:
```
Line 0:     w2[0, 0]
Line 1:     w2[0, 1]
Line 2:     w2[1, 0]
...
Line 127:   w2[63, 1]
```

## Output Interpretation

After forward pass in hardware:
```
logits_float = [logit_0_int16, logit_1_int16] / w2_scale / b2_scale

confidence = softmax(logits_float)
prediction = argmax(confidence)  # 0 = not keyword, 1 = keyword detected
```

The scale factors are printed at the end of quantization.

## False-accept-reduced pipeline (Phase 5b, current weights)

```bash
python dataset_v2.py                       # cache v2: noisy copies in all splits, word ids, clean noise split
python train_fa.py --pos-jitter 3 8 12 --pos-scale 0.5 1.0 --hard-weight 4   # sweep, keeps the best (val gated recall at <= 3 false wakes/h)
python quantize.py                         # unchanged flow; picks the v2 cache because train_report says trainer=train_fa.py
python gen_system_vectors.py && python gen_gate_vectors.py
python eval_wake.py --weights baseline_marvin_v1 --out eval_before.json   # before (ungated baseline network)
python eval_wake.py --out eval_after.json                                  # after (rtl/weights + gate)
```

`wakegate.py` is the bit-exact model of `rtl/wake_gate.v`; `wakeeval.py` evaluates the fixed-point network
per window / per clip / on continuous streams (false wakes per hour) with and without the gate. Results and
how to read them: `hardware/docs/architecture.md` Phase 5b.

## Hardware-friendly pipeline (baseline, Phase 5)

The sections above describe the original design. The pipeline now in use:

```bash
python dataset.py --download     # Speech Commands v2 -> ~/tools/datasets (not in git), cache features
python train.py --keyword marvin --epochs 60 --lr 3e-3   # -> weights.pt, norm.npz, train_report.json
python quantize.py               # -> rtl/weights/{w1,w2,b1,b2}.mem, demo vectors, tb/vectors/nn_*.mem, patches SHIFT1
python gen_fe_vectors.py         # front-end testbench stimulus + expected features
python gen_system_vectors.py     # real-clip stimulus for tb_basys3_mic
```

- `frontend.py` is the bit-exact integer model of `rtl/audio_fe.v` (Hann + DFT + 8 log bands x 5 slots).
  `features.py` wraps it. Features are 40 signed integers, not floats.
- `nnref.py` is the bit-exact fixed-point model of `rtl/nn_seq.v` (INT16 weights, INT32 biases, layer-1 shift).
- Weights file formats: `w1.mem` 2560 x 4 hex (row-major [input][hidden]), `w2.mem` 128 x 4 hex ([hidden][class]),
  `b1.mem` 64 x 8 hex, `b2.mem` 2 x 8 hex (INT32, two's complement). `weights.pt` is the float model.
- The decision threshold chosen on the validation split is folded into `b2.mem`, so hardware wakes when logit1 > logit0.
