"""
Train the custom "hey iris" wake-word classifier and export it as ONNX.

Wake phrase: "hey iris" (bare "iris", "hi iris", "hey siri" ... are negatives).

Corpus mode (default) - the full pipeline, see docs/voice/wakeword.md:
    python voice/training/build_corpus.py          # Kokoro, all voices -> data/raw/*.npz
    python voice/training/train_iris.py            # augment + features + train + export
    python voice/training/train_iris.py --include-user   # + your own recordings (record_samples.py)

Legacy mode (no data/raw corpus): reads data/positive/*.wav and data/negative/*.wav
(generate_data.py / generate_kokoro_data.py clips).

Writes voice/models/iris.onnx (gitignored: the repo ships no model) and, if present,
updates voice/config.json -> wake_word_model.
"""

import argparse
import json
import math
import sys
import wave
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parent.parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# ---------------------------------------------------------------------------
# Paths
# ---------------------------------------------------------------------------
VOICE_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = Path(__file__).resolve().parent / "data"
POS_DIR = DATA_DIR / "positive"
NEG_DIR = DATA_DIR / "negative"
MODEL_OUT = VOICE_DIR / "models" / "iris.onnx"
CONFIG_PATH = VOICE_DIR / "config.json"

SAMPLE_RATE = 16_000
EMBEDDING_DIM = 96    # OWW embedding output dimension
WINDOW_FRAMES = 16    # OWW classifier input: 16 consecutive embedding frames


# ---------------------------------------------------------------------------
# Audio I/O
# ---------------------------------------------------------------------------

def load_wav_int16(path: Path) -> np.ndarray:
    """
    Load a WAV file as int16 mono at SAMPLE_RATE.
    OWW's AudioFeatures expects raw int16 at 16 kHz.
    """
    with wave.open(str(path), "r") as wf:
        sr = wf.getframerate()
        n_ch = wf.getnchannels()
        sw = wf.getsampwidth()
        raw = wf.readframes(wf.getnframes())

    # Decode samples
    if sw == 2:
        audio = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
    elif sw == 1:
        audio = np.frombuffer(raw, dtype=np.uint8).astype(np.float32) / 128.0 - 1.0
    else:
        audio = np.frombuffer(raw, dtype=np.float32)

    # Stereo → mono
    if n_ch == 2:
        audio = audio.reshape(-1, 2).mean(axis=1)

    # Resample to 16 kHz if needed
    if sr != SAMPLE_RATE:
        try:
            from scipy.signal import resample_poly
            g = math.gcd(SAMPLE_RATE, sr)
            audio = resample_poly(audio, SAMPLE_RATE // g, sr // g).astype(np.float32)
        except ImportError:
            n_out = int(len(audio) * SAMPLE_RATE / sr)
            indices = np.linspace(0, len(audio) - 1, n_out)
            audio = np.interp(indices, np.arange(len(audio)), audio).astype(np.float32)

    # Return as int16
    return (audio * 32767).clip(-32768, 32767).astype(np.int16)


# ---------------------------------------------------------------------------
# Feature extraction
# ---------------------------------------------------------------------------

def extract_all_embeddings(
    wav_paths: list[Path],
) -> list[np.ndarray | None]:
    """
    Extract OWW embeddings from each WAV file.

    Returns a list of (N_frames, 96) float32 arrays (or None if extraction fails).
    """
    from openwakeword.utils import AudioFeatures  # type: ignore

    af = AudioFeatures()
    results = []
    for path in wav_paths:
        try:
            audio = load_wav_int16(path)
            emb = af._get_embeddings(audio)
            if emb is not None and len(emb) > 0:
                results.append(np.array(emb, dtype=np.float32))
            else:
                results.append(None)
        except Exception as exc:
            print(f"  [warn] embedding failed for {path.name}: {exc}")
            results.append(None)
    return results


def make_windows(
    embeddings: np.ndarray, label: int
) -> tuple[np.ndarray, np.ndarray]:
    """
    Slide a WINDOW_FRAMES window over an embedding sequence.

    embeddings: (N_frames, 96)
    Returns X: (M, 16, 96), y: (M,) filled with `label`.
    """
    n = len(embeddings)
    if n < WINDOW_FRAMES:
        empty_x = np.empty((0, WINDOW_FRAMES, EMBEDDING_DIM), dtype=np.float32)
        empty_y = np.empty(0, dtype=np.float32)
        return empty_x, empty_y

    windows = [embeddings[i: i + WINDOW_FRAMES] for i in range(n - WINDOW_FRAMES + 1)]
    X = np.array(windows, dtype=np.float32)
    y = np.full(len(X), label, dtype=np.float32)
    return X, y


# ---------------------------------------------------------------------------
# Model definition
# ---------------------------------------------------------------------------

def build_model(hidden: int = 128):
    """
    Build a PyTorch DNN matching the OWW classifier architecture.

    Input:  (batch, 16, 96)
    Output: (batch, 1) — sigmoid probability
    """
    import torch.nn as nn

    class WakeWordNet(nn.Module):
        def __init__(self):
            super().__init__()
            in_dim = WINDOW_FRAMES * EMBEDDING_DIM  # 1536
            self.net = nn.Sequential(
                nn.Flatten(),
                nn.Linear(in_dim, hidden),
                nn.LayerNorm(hidden),
                nn.ReLU(),
                nn.Dropout(0.3),
                nn.Linear(hidden, hidden),
                nn.LayerNorm(hidden),
                nn.ReLU(),
                nn.Dropout(0.2),
                nn.Linear(hidden, 1),
                nn.Sigmoid(),
            )

        def forward(self, x):
            return self.net(x)

    return WakeWordNet()


# ---------------------------------------------------------------------------
# Training loop
# ---------------------------------------------------------------------------

def train_model(
    model,
    X_train: np.ndarray,
    y_train: np.ndarray,
    X_val: np.ndarray,
    y_val: np.ndarray,
    epochs: int = 30,
    batch_size: int = 64,
):
    import torch
    import torch.nn as nn
    from torch.utils.data import DataLoader, TensorDataset

    device = torch.device("cuda" if torch.cuda.is_available() else "cpu")
    print(f"  Device: {device}")

    model = model.to(device)
    optimizer = torch.optim.Adam(model.parameters(), lr=1e-3)
    criterion = nn.BCELoss()

    train_ds = TensorDataset(
        torch.tensor(X_train, dtype=torch.float32),
        torch.tensor(y_train, dtype=torch.float32).unsqueeze(1),
    )
    loader = DataLoader(train_ds, batch_size=batch_size, shuffle=True)

    X_v = torch.tensor(X_val, dtype=torch.float32).to(device)
    y_v = torch.tensor(y_val, dtype=torch.float32).unsqueeze(1).to(device)

    best_val_loss = float("inf")
    best_state: dict | None = None

    for epoch in range(1, epochs + 1):
        model.train()
        total_loss = 0.0
        for xb, yb in loader:
            xb, yb = xb.to(device), yb.to(device)
            pred = model(xb)
            loss = criterion(pred, yb)
            optimizer.zero_grad()
            loss.backward()
            optimizer.step()
            total_loss += loss.item() * len(xb)

        model.eval()
        with torch.no_grad():
            val_pred = model(X_v)
            val_loss = criterion(val_pred, y_v).item()
            val_acc = ((val_pred > 0.5).float() == y_v).float().mean().item()

        avg_loss = total_loss / max(len(X_train), 1)
        print(
            f"  Epoch {epoch:3d}/{epochs}  "
            f"train_loss={avg_loss:.4f}  "
            f"val_loss={val_loss:.4f}  "
            f"val_acc={val_acc:.3f}"
        )

        if val_loss < best_val_loss:
            best_val_loss = val_loss
            best_state = {k: v.cpu().clone() for k, v in model.state_dict().items()}

    if best_state is not None:
        model.load_state_dict(best_state)

    return model.cpu()


# ---------------------------------------------------------------------------
# ONNX export
# ---------------------------------------------------------------------------

def export_onnx(model, out_path: Path) -> None:
    import torch

    model.eval()
    dummy = torch.zeros(1, WINDOW_FRAMES, EMBEDDING_DIM)
    out_path.parent.mkdir(parents=True, exist_ok=True)

    torch.onnx.export(
        model,
        dummy,
        str(out_path),
        input_names=["input"],
        output_names=["iris"],          # OWW uses output name as model key
        dynamic_axes={"input": {0: "batch"}, "iris": {0: "batch"}},
        opset_version=11,
        dynamo=False,                   # force legacy TorchScript exporter
    )
    print(f"  Saved: {out_path}")

    # Quick validation
    try:
        import onnx
        model_proto = onnx.load(str(out_path))
        onnx.checker.check_model(model_proto)
        print("  ONNX validation: OK")
    except ImportError:
        pass
    except Exception as exc:
        print(f"  [warn] ONNX validation: {exc}")


# ---------------------------------------------------------------------------
# Config update
# ---------------------------------------------------------------------------

def update_config(model_path: Path) -> None:
    if not CONFIG_PATH.exists():
        print(f"  [warn] {CONFIG_PATH} not found — skipping config update")
        return

    with open(CONFIG_PATH, "r") as f:
        cfg = json.load(f)

    # Store path relative to voice/ so the pipeline can locate it
    try:
        rel = model_path.relative_to(VOICE_DIR)
    except ValueError:
        rel = model_path  # fallback: absolute

    cfg["wake_word_model"] = str(rel).replace("\\", "/")

    with open(CONFIG_PATH, "w") as f:
        json.dump(cfg, f, indent=2)

    print(f"  Updated {CONFIG_PATH.name}: wake_word_model = {cfg['wake_word_model']}")


# ---------------------------------------------------------------------------
# Corpus mode: augmentation + features (cached) + weighted training
# ---------------------------------------------------------------------------
FEATURE_DIR = DATA_DIR
CHECKPOINT = DATA_DIR / "iris_torch.pt"


def _voice_features(voice: str, split: str, n_pos: int, n_neg: int, seed: int):
    """Worker: augment one voice's utterances and return labelled feature windows."""
    import os

    os.environ.setdefault("KERAS_BACKEND", "torch")
    from voice.training import corpus as C
    from voice.training import features as F

    items = C.load_raw([voice])
    noise = C.NoiseBank(heldout=False)
    emb = F.Embedder()
    return voice, F.build_items(items, n_pos_aug=n_pos, n_neg_aug=n_neg, seed=seed, noise=noise, embedder=emb)


def _background_features(split: str, n_noise: int, n_sc: int, seed: int, voices: list[str]):
    from voice.training import corpus as C
    from voice.training import features as F

    items = []
    for it in C.load_raw(voices[:6]):
        if it["label"] == "neg" and it["kind"] == "sentence":
            items.append(it["audio"])
    return F.build_background(
        items, F.speech_commands_files(heldout=False), n_noise=n_noise, n_sc=n_sc, seed=seed,
        noise=C.NoiseBank(heldout=False), embedder=F.Embedder(),
    )


def build_split_features(split: str, voices: list[str], args) -> dict:
    """Cached feature set for a voice split ('train' or 'dev')."""
    from concurrent.futures import ProcessPoolExecutor

    cache = FEATURE_DIR / f"features_{split}.npz"
    if cache.exists() and not args.rebuild_features:
        print(f"  using cached {cache.name}")
        z = np.load(cache)
        return {k: z[k] for k in ("X", "y", "w", "kind")}
    n_pos, n_neg = (args.aug_pos, args.aug_neg) if split == "train" else (2, 1)
    parts = []
    with ProcessPoolExecutor(max_workers=args.jobs) as ex:
        futs = [ex.submit(_voice_features, v, split, n_pos, n_neg, 1000 + i) for i, v in enumerate(voices)]
        for f in futs:
            v, (X, y, w, k) = f.result()
            print(f"    {split}/{v}: {len(X)} windows ({int(y.sum())} pos)", flush=True)
            parts.append((X, y, w, k))
    bg = _background_features(split, args.noise_clips if split == "train" else 150,
                              args.sc_clips if split == "train" else 100, 77 if split == "train" else 78, voices)
    parts.append(bg)
    out = {n: np.concatenate([p[i] for p in parts]) for i, n in enumerate(("X", "y", "w", "kind"))}
    np.savez(cache, **out)
    return out


def user_features(args) -> dict | None:
    """Features from the user's own recordings (data/user/{positive,negative}/*.wav)."""
    from voice.training import corpus as C
    from voice.training import features as F

    pos = sorted((C.USER_DIR / "positive").glob("*.wav"))
    neg = sorted((C.USER_DIR / "negative").glob("*.wav"))
    if not pos:
        return None
    items = [{"label": "pos", "kind": "user_pos", "audio": C.read_wav_float(p)} for p in pos]
    items += [{"label": "neg", "kind": "user_neg", "audio": C.read_wav_float(p)} for p in neg]
    print(f"  user clips: {len(pos)} positive, {len(neg)} negative (x{args.aug_user} augmentations, weight {args.user_weight})")
    X, y, w, k = F.build_items(
        items, n_pos_aug=args.aug_user, n_neg_aug=max(2, args.aug_user // 3), seed=4242,
        noise=C.NoiseBank(heldout=False), embedder=F.Embedder(),
        weight_fn=lambda it: args.user_weight,
    )
    return {"X": X, "y": y, "w": w, "kind": k}


def train_weighted(X, y, w, Xd, yd, *, epochs, batch_size, lr, init_state=None):
    """Weighted BCE training, best epoch by dev loss. Returns CPU model."""
    import torch
    import torch.nn as nn

    torch.manual_seed(0)
    model = build_model()
    if init_state is not None:
        model.load_state_dict(init_state)
    opt = torch.optim.AdamW(model.parameters(), lr=lr, weight_decay=1e-2)
    sched = torch.optim.lr_scheduler.CosineAnnealingLR(opt, T_max=epochs)
    Xt = torch.from_numpy(X)
    yt = torch.from_numpy(y.astype(np.float32)).unsqueeze(1)
    wt = torch.from_numpy(w).unsqueeze(1)
    Xv = torch.from_numpy(Xd.astype(np.float32))
    yv = torch.from_numpy(yd.astype(np.float32)).unsqueeze(1)
    best, best_state = float("inf"), None
    n = len(Xt)
    for ep in range(1, epochs + 1):
        model.train()
        perm = torch.randperm(n)
        tot = 0.0
        for i in range(0, n, batch_size):
            idx = perm[i: i + batch_size]
            xb = Xt[idx].float()
            xb = xb + torch.randn_like(xb) * 0.02 * xb.std()  # light feature jitter
            p = model(xb)
            loss = (nn.functional.binary_cross_entropy(p, yt[idx], reduction="none") * wt[idx]).mean()
            opt.zero_grad()
            loss.backward()
            opt.step()
            tot += loss.item() * len(idx)
        sched.step()
        model.eval()
        with torch.no_grad():
            pv = model(Xv)
            vl = nn.functional.binary_cross_entropy(pv, yv).item()
            rec = ((pv > 0.5) & (yv > 0.5)).sum().item() / max(1, (yv > 0.5).sum().item())
            fa = ((pv > 0.5) & (yv < 0.5)).sum().item() / max(1, (yv < 0.5).sum().item())
        print(f"  epoch {ep:2d}/{epochs} train={tot / n:.4f} dev_loss={vl:.4f} "
              f"dev_recall@0.5={rec:.3f} dev_fp_rate@0.5={fa:.5f}", flush=True)
        if vl < best:
            best, best_state = vl, {k: v.clone() for k, v in model.state_dict().items()}
    model.load_state_dict(best_state)
    return model


def main_corpus(args) -> None:
    import torch

    from voice.training import corpus as C

    raw_voices = [p.stem for p in sorted(C.RAW_DIR.glob("*.npz"))]
    train_v = [v for v in raw_voices if v not in C.HELDOUT_VOICES and v not in C.DEV_VOICES]
    dev_v = [v for v in raw_voices if v in C.DEV_VOICES]
    print(f"Corpus: {len(train_v)} train voices, {len(dev_v)} dev voices; held-out voices "
          f"({len([v for v in raw_voices if v in C.HELDOUT_VOICES])}) are never trained on")
    print("Building features ...")
    tr = build_split_features("train", train_v, args)
    dv = build_split_features("dev", dev_v or train_v[:2], args)
    init = None
    lr = 1e-3
    epochs = args.epochs
    if args.include_user:
        uf = user_features(args)
        if uf is None:
            sys.exit(f"--include-user: no clips in {C.USER_DIR / 'positive'}. "
                     "Run: python voice/training/record_samples.py")
        for k in tr:
            tr[k] = np.concatenate([tr[k], uf[k]])
        if CHECKPOINT.exists():  # fine-tune the synthetic-only model on the mix
            init = torch.load(CHECKPOINT, map_location="cpu", weights_only=True)
            lr, epochs = 3e-4, max(8, args.epochs // 3)
            print(f"  warm start from {CHECKPOINT.name}: fine-tuning {epochs} epochs at lr {lr}")
    pos = int((tr["y"] == 1).sum())
    print(f"Training windows: {len(tr['y'])} ({pos} positive, {len(tr['y']) - pos} negative); dev: {len(dv['y'])}")
    model = train_weighted(tr["X"], tr["y"], tr["w"], dv["X"], dv["y"], epochs=epochs,
                           batch_size=args.batch_size, lr=lr, init_state=init)
    if not args.include_user:
        torch.save(model.state_dict(), CHECKPOINT)
    print("Exporting to ONNX ...")
    export_onnx(model, MODEL_OUT)
    update_config(MODEL_OUT)
    print(
        "\nDone. Next:\n"
        "  python voice/training/eval_iris.py        # held-out recall / false accepts per hour\n"
        "  python voice/training/test_wake_word.py   # live score meter with your mic\n"
    )


# ---------------------------------------------------------------------------
# Legacy mode (flat positive/negative directories)
# ---------------------------------------------------------------------------
def main_legacy(args) -> None:
    # ---- Load file lists ---------------------------------------------------
    pos_files = sorted(POS_DIR.glob("*.wav"))
    neg_files = sorted(NEG_DIR.glob("*.wav"))

    if not pos_files:
        sys.exit(
            f"No positive samples found in {POS_DIR}.\n"
            "Run:  python voice/training/generate_data.py"
        )
    if not neg_files:
        sys.exit(
            f"No negative samples found in {NEG_DIR}.\n"
            "Run:  python voice/training/generate_data.py"
        )

    print(f"Positive samples: {len(pos_files)}")
    print(f"Negative samples: {len(neg_files)}")

    # ---- Extract embeddings ------------------------------------------------
    print("\nExtracting embeddings (may take a few minutes)...")
    pos_embs = extract_all_embeddings(pos_files)
    neg_embs = extract_all_embeddings(neg_files)

    X_parts, y_parts = [], []
    for emb in pos_embs:
        if emb is not None:
            x, y = make_windows(emb, label=1)
            if len(x):
                X_parts.append(x)
                y_parts.append(y)
    for emb in neg_embs:
        if emb is not None:
            x, y = make_windows(emb, label=0)
            if len(x):
                X_parts.append(x)
                y_parts.append(y)

    if not X_parts:
        sys.exit(
            "No usable windows extracted.\n"
            "Make sure clips are at least 1.6 s at 16 kHz."
        )

    X = np.concatenate(X_parts, axis=0)
    y = np.concatenate(y_parts, axis=0)

    # ---- Shuffle and split -------------------------------------------------
    rng = np.random.default_rng(42)
    idx = rng.permutation(len(X))
    X, y = X[idx], y[idx]

    n_val = max(1, int(len(X) * args.val_split))
    X_val, y_val = X[:n_val], y[:n_val]
    X_train, y_train = X[n_val:], y[n_val:]

    pos_count = int(y.sum())
    neg_count = len(y) - pos_count
    print(f"\nDataset: {len(X)} windows  (pos={pos_count}, neg={neg_count})")
    print(f"  Train: {len(X_train)}  |  Val: {len(X_val)}")

    # ---- Build & train model -----------------------------------------------
    print("\nBuilding model...")
    model = build_model()

    print("\nTraining...")
    model = train_model(
        model, X_train, y_train, X_val, y_val,
        epochs=args.epochs, batch_size=args.batch_size,
    )

    # ---- Export ONNX -------------------------------------------------------
    print("\nExporting to ONNX...")
    export_onnx(model, MODEL_OUT)

    # ---- Update config -----------------------------------------------------
    print("\nUpdating config...")
    update_config(MODEL_OUT)

    print("\nAll done! Test with: python voice/training/test_wake_word.py  (say 'hey iris')")


def main() -> None:
    parser = argparse.ArgumentParser(description="Train the 'hey iris' wake-word classifier and export to ONNX")
    parser.add_argument("--epochs", type=int, default=15, help="Training epochs")
    parser.add_argument("--batch-size", type=int, default=256, help="Mini-batch size")
    parser.add_argument("--val-split", type=float, default=0.15, help="(legacy mode) validation fraction")
    parser.add_argument("--include-user", action="store_true",
                        help="add your own recordings from data/user/ (upweighted) and fine-tune")
    parser.add_argument("--user-weight", type=float, default=4.0, help="loss weight of your clips")
    parser.add_argument("--aug-user", type=int, default=30, help="augmentations per recorded positive")
    parser.add_argument("--aug-pos", type=int, default=3, help="augmentations per synthetic positive")
    parser.add_argument("--aug-neg", type=int, default=2, help="augmentations per synthetic negative")
    parser.add_argument("--noise-clips", type=int, default=600, help="speech-free noise/babble clips")
    parser.add_argument("--sc-clips", type=int, default=600, help="Speech Commands negative clips")
    parser.add_argument("--jobs", type=int, default=4, help="parallel feature workers")
    parser.add_argument("--rebuild-features", action="store_true", help="ignore cached features")
    args = parser.parse_args()

    from voice.training import corpus as C

    if any(C.RAW_DIR.glob("*.npz")):
        main_corpus(args)
    elif POS_DIR.exists() and NEG_DIR.exists():
        print("No Kokoro corpus in data/raw - using legacy positive/negative folders.")
        main_legacy(args)
    else:
        sys.exit("No training data. Run: python voice/training/build_corpus.py   (see docs/voice/wakeword.md)")


if __name__ == "__main__":
    main()
