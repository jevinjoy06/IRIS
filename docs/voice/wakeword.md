# "Hey iris" wake word

The wake phrase is **"hey iris"**. The bare word "iris", "hi iris", "okay iris", "hey siri",
"hey irish" and ordinary talk containing the word "iris" ("my iris is blue") must not wake it.

The repo ships **no wake-word model**: `voice/models/` is gitignored, so a trained model is never
overwritten by a checkout or merge. The pipeline expects `voice/models/iris.onnx` and refuses to
start without it (there is deliberately no fallback to any other model):

```
No wake-word model found at <repo>/voice/models/iris.onnx - copy your trained iris.onnx into
voice/models/ or run: python voice/training/train_iris.py (see docs/voice/wakeword.md)
```

`python scripts/setup.py` and `python hub/doctor.py` both report whether the file is present.

## Getting a model onto this machine

**A. Copy one you already trained on another device (Tailscale Taildrop).**
On the device that has the model (for example the laptop):

```
tailscale file cp voice\models\iris.onnx <hub-pc-name>:
```

On this PC, receive it straight into the models folder:

```
tailscale file get <IRIS repo path>\voice\models
```

(Any file transfer works; the only requirement is that it ends up at `voice/models/iris.onnx`.)

**B. Use a model under another name or location.** `wake_word_model` in `voice/config.json` may
point at any `.onnx`, absolute or relative to the repo (`voice/...`) or to `voice/` (`models/...`):

```json
"wake_word_model": "voice/models/my_wake.onnx"
```

openWakeWord names its score after the file name without the extension (`my_wake`), and the pipeline
and `test_wake_word.py` use the same rule, so nothing else needs changing.

**C. Train one.** See the next sections.

## Train from scratch (about 1 hour, mostly Kokoro synthesis)

```
set KERAS_BACKEND=torch
python voice/training/build_corpus.py       # Kokoro, all 54 voices -> voice/training/data/raw (gitignored)
python voice/training/train_iris.py         # augment, extract features, train, export voice/models/iris.onnx
python voice/training/eval_iris.py          # held-out recall + false accepts per hour
```

Requirements: `voice/models/kokoro-v1.0.onnx` and `voices-v1.0.bin` (see `voice/tts.py`), the
openWakeWord feature extractor ONNX files (`melspectrogram.onnx`, `embedding_model.onnx`; they ship in
the openwakeword package, otherwise run `python -c "import openwakeword.utils as u; u.download_models()"`),
PyTorch, scipy. The Speech Commands dataset under `~/tools/datasets/speech_commands_v0.02`
is used when present (real-human negative words and real background noise); otherwise noise is synthesised.

What the corpus contains:

* Positives: "hey iris" in many renditions ("Hey Iris.", "hey, iris", "okay hey iris", ...), every Kokoro
  voice, speeds 0.85-1.2, optionally followed by a command or preceded by chatter.
* Hard negatives: "iris" alone, "hi/hello/okay iris", "hey siri/google/alexa/...", iris-like words
  ("hey irish", "virus", "sirius"), the word "iris" in unrelated sentences, ordinary speech,
  numbers/commands, Speech Commands words, speech-free noise, TV-like babble.
* Augmentation per clip: pitch shift, random EQ, synthetic room reverb (RT60 0.1-0.9 s), background
  noise at 0-20 dB SNR (Speech Commands `_background_noise_` or coloured noise), random gain.
* Splits are **by voice and by noise file**: 10 held-out voices (6 English, 4 accented) and the held-out
  noise files `exercise_bike.wav`, `dude_miaowing.wav` and the Speech Commands *testing* list are never
  trained on; 4 dev voices pick the epoch.

## Record your own voice (about 10 minutes)

A TTS-trained model is a baseline. Your voice, microphone and room are what matter.

1. `python voice/training/test_wake_word.py` - live meter. Say "hey iris" a few times and some
   non-wake phrases. Note whether the bar crosses the `|` threshold marker and how often it fires on
   other speech.
2. `python voice/training/record_samples.py` - records 25 "hey iris" takes (different styles: normal,
   fast, slow, quiet, from across the room ...) and 12 negatives. Prompt, 3-2-1 countdown, 2.5 s take,
   silence trimmed, saved to `voice/training/data/user/{positive,negative}/*.wav` (gitignored). Bad
   takes (silent, clipped, too short) are rejected and re-prompted. `--list-devices` / `--device N` to
   choose the microphone; `-p 40 -n 20` for more takes.
3. `python voice/training/train_iris.py --include-user` - your clips get 30 augmentations each and 4x loss
   weight, and the saved synthetic-only checkpoint (`data/iris_torch.pt`) is fine-tuned on the mix
   (about a minute when the feature cache from the first run exists).
4. `python voice/training/test_wake_word.py` again. Raise `wake_word_threshold` in `voice/config.json`
   if it false-wakes, lower it if it misses you.

If you have no synthetic corpus on that machine, run `build_corpus.py` once first; `--include-user`
needs the cached synthetic features to avoid over-fitting to a handful of your clips.

## Live score meter

`python voice/training/test_wake_word.py [--threshold 0.5] [--model path.onnx] [--device N]`

```
 mic [####--------]  score 0.912 [#########|###############]  thr 0.50  wakes 3   <<< HEY IRIS
```

The meter uses the same model path rules as the pipeline, so it tests exactly what `python -m voice`
will load.

## Evaluation

`eval_iris.py` streams held-out audio through the real openWakeWord path (1280-sample chunks,
`Model(wakeword_models=[...], inference_framework='onnx')`) and writes `docs/voice/wakeword_eval.json`:
recall per voice and condition (clean, 10 dB noise, reverb, followed by a command), false accepts per
hour of held-out speech and of noise/babble/Speech Commands words, a threshold sweep and the
recommended `wake_word_threshold`. `scripts/voice_loopback.py` additionally runs the model through the
pipeline's `_sleeping_loop` (wake clip -> command clip -> stop phrase).

Results are in `docs/voice/wakeword_eval.json` (summary below is refreshed when the evaluation is rerun).

### Synthetic-voice baseline (2026-11-19, `eval_iris.py`, 10 held-out Kokoro voices, 1800 recall clips)

Held-out negatives: 0.61 h of near-miss phrases ("hey siri", "hi iris", "hey irish", "iris" alone),
1.06 h of ordinary sentences (incl. "iris" mid-sentence and other assistants' phrases), 0.77 h of
held-out noise files / synthetic noise / TV-like babble / Speech Commands test words.

| threshold | recall | clean | 10 dB noise | reverb | + command | false accepts/h: ordinary talk | near-miss phrases | noise/babble/words |
|---|---|---|---|---|---|---|---|---|
| 0.5 | 99.1% | 100% | 98.4% | 98.0% | 100% | 32.0 | 390 | 37.4 |
| 0.7 | 97.5% | 99.1% | 95.6% | 95.8% | 99.6% | 17.9 | 288 | 3.9 |
| **0.8** | **94.8%** | 98.0% | 91.3% | 92.0% | 98.0% | **5.7** | 214 | **0.0** |
| 0.9 | 73.9% | 84.0% | 58.9% | 67.6% | 85.1% | 0.0 | 104 | 0.0 |

Per-voice recall at 0.8: 9 of 10 voices at 96.7-100%; `bf_alice` 62.2% (a voice the model handles poorly).
The "near-miss" column is a worst-case stress set (every utterance is "hey irish", "hay iris", "they iris",
"hey iris's", ... , several of which sound identical to "hey iris" and cannot be separated by any model);
the hour-rates there are not what you will see in daily use. "Ordinary talk" and "noise" are the realistic
columns, and 1.06 h of speech is too little to measure rates below about 1 per hour.

This baseline recommends `wake_word_threshold` **0.8** (the template keeps 0.5, a value that suits a model
trained on your own voice; the threshold is model specific, so tune it with the live meter).


## Limits of a synthetic-voice baseline

* All training and held-out speech is Kokoro TTS. Held-out voices test generalisation across synthetic
  speakers, not across real humans, microphones and rooms.
* Real speech has disfluency, pitch and energy variation TTS lacks, so expect lower recall (misses on
  casual or mumbled "hey iris") and possibly different false accepts than reported.
* False-accept rates are measured over about an hour of speech; that cannot prove rates below roughly
  1 per hour. Only days of real use can.
* The fix is the 10-minute recording flow above, and adjusting `wake_word_threshold`.
