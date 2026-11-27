"""Score the wake-word model on spoken phrases (Kokoro TTS, several voices) with realistic room-noise padding.

Usage (from the repo root; needs voice/models/kokoro-*.onnx + the wake model):
    KERAS_BACKEND=torch python scripts/wake_score.py

Prints the peak score per phrase/voice at threshold 0.5. The 'other speech' rows are INFORMATIONAL: the IRIS model is
deliberately trained to fire on conversational/addressing phrases (commands, goodbye) as well as "hey iris", so firing
there is expected; use the rows to see WHICH phrases wake it, not as a pass/fail false-accept rate.
Synthetic voices only - a real-voice live test (python voice/training/test_wake_word.py) is the final word.
Padding is low-level noise, NOT digital silence: several models learn "speech then exact zeros = wake".
"""
import sys, os
sys.path.insert(0, os.getcwd())
os.environ.setdefault("KERAS_BACKEND", "torch")
import numpy as np
from voice import offline_eval as ev
from voice.offline import to_pcm16
m = ev.make_oww()
key = [k for k in m.models.keys()][0]
def peak(text, voice):
    rng=np.random.default_rng(0); n=lambda k: (rng.normal(0,60,k)).astype(np.int16)  # ~ -55 dBFS room noise
    pcm = np.concatenate([n(16000), to_pcm16(ev.synth16k(text, voice)), n(32000)])
    m.reset() if hasattr(m, "reset") else None
    sc = 0.0
    for i in range(0, len(pcm) - 1280, 1280):
        m.predict(pcm[i:i+1280]); sc = max(sc, float(m.prediction_buffer[key][-1]))
    return sc
voices = ["af_heart", "af_bella", "bm_george", "am_michael", "bf_emma"]
pos = ["Hey Iris.", "Hey, Iris!", "Hey Iris, what time is it?"]
neg = ["Set a timer for ten minutes.", "Hey Siri.", "Okay Google.", "Hey Jarvis", "Iris.", "My iris is blue.",
       "What's the weather like today?", "Open the file and read it.", "Hey Chris.", "Hey there, how are you?", "Goodbye.", "Yes please."]
print("model key:", key, "| threshold 0.5")
print("== POSITIVES (peak score, want > 0.5)")
tot=hit=0
for t in pos:
    row=[]
    for v in voices:
        s=peak(t,v); row.append(f"{s:.2f}"); tot+=1; hit+= s>0.5
    print(f"  {t:30s}", " ".join(row))
print(f"  recall@0.5: {hit}/{tot}")
print("== OTHER SPEECH (peak score; informational - the model may be designed to fire on addressing phrases)")
fa=0; nt=0
for t in neg:
    row=[]
    for v in voices:
        s=peak(t,v); row.append(f"{s:.2f}"); nt+=1; fa+= s>0.5
    flag = "  <-- fires" if any(float(x)>0.5 for x in row) else ""
    print(f"  {t:30s}", " ".join(row), flag)
print(f"  phrase/voice pairs that fire @0.5: {fa}/{nt}")
print("voices:", voices)
