# Custom "IRIS" wake word for the FPGA classifier (recipe, not finished)

The FPGA network is currently trained on the stand-in keyword "marvin" (Speech Commands v2).
Speech Commands has no "iris". This is the shortest path to an IRIS-trained `rtl/weights/*.mem`
with the tools in the repo. **Status: the data generator and cache/train hooks exist and were
smoke-tested with 2 voices; no IRIS network has been trained or evaluated, and
`ml/gen_system_vectors.py` is still marvin-specific (see step 5).**

Datasets and caches live outside the repo (`~/tools/datasets`, override with
`IRIS_DATASETS`); never commit them.

## 1. Synthetic corpus (Kokoro, no microphone)

```bash
export KERAS_BACKEND=torch
python voice/training/generate_kokoro_data.py --layout words --clip-seconds 1 \
    --out ~/tools/datasets/iris_words
```

Writes `iris_words/<word>/<word>_<voice>_<speed>.wav` (16 kHz, 1 s): positives `iris`,
`hey_iris`, ... and confusable negatives (virus, sirius, lyrics, wrist, iran, irish, mirror,
other wake words, common commands) for every Kokoro voice at speeds 0.85/1.0/1.15. Splits are
by voice (hash), so no voice appears in two splits. The same generator with
`--layout posneg --clip-seconds 2 --out voice/training/data` feeds the openWakeWord trainer
(`voice/training/train_iris.py`).

## 2. Real recordings (strongly recommended)

Synthetic speech alone will not match the user's voice, mic and room. Record the positives with
the existing tool, then convert/copy them into the same folder layout:

```bash
python voice/training/generate_data.py --record 100   # writes voice/training/data/positive/real_*.wav
```

Copy `real_*.wav` into `iris_words/iris/` renamed `iris_realvoice_<n>.wav` (the middle token is the
split key: use a few distinct tokens, e.g. `iris_me1_1.wav`, `iris_me2_1.wav`, so they are spread
over train/val/test).

## 3. Cache, train, quantize

```bash
cd hardware/ml
python dataset_v2.py --keyword iris --extra-dir ~/tools/datasets/iris_words
python train_fa.py   --keyword iris --extra-dir ~/tools/datasets/iris_words \
                     --pos-jitter 8 --pos-scale 0.5 --hard-weight 4 --fa-per-hour 3
python quantize.py        # rewrites rtl/weights/{w1,w2,b1,b2}.mem and SHIFT1 in rtl/basys3_top.v
python eval_wake.py --out eval_iris.json
```

`dataset_v2.py --extra-dir` appends the extra words to the Speech Commands words (all other
words, `_background_noise_` and noise-mixing work as for "marvin"), so the negatives include real
human speech of 35 other words in addition to the synthetic confusables.

## 4. Regenerate vectors and re-verify

```bash
python gen_fe_vectors.py
python gen_gate_vectors.py
cd ../.. && bash hardware/sim/run_all.sh
```

## 5. Known gaps for IRIS

* `ml/gen_system_vectors.py` picks a "marvin" test clip from Speech Commands for `tb_basys3_mic`.
  For IRIS, change it to read a test-split clip of the new keyword from `iris_words/` (use
  `dataset_v2.extra_clips`) before running it, or `tb_basys3_mic` will fail on the new weights.
* `eval_wake.py` measures false wakes on Speech Commands words, which are isolated words; it does
  not measure confusability with the user's real conversational speech. Count real false wakes per
  hour on the board (bringup.md step 4) before trusting any number.
* The Kokoro voices are all one TTS engine: expect optimistic validation numbers.
