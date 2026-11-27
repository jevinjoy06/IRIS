"""Embedder interface for ME-01 (local CPU embeddings). Nothing here touches the network.

* ``Embedder``: ``model_id`` (stored with every vector), ``dim``, ``min_cosine`` (below it a vector-only hit is noise),
  ``embed(texts) -> list[list[float]]`` returning L2-normalised vectors.
* ``HashingEmbedder``: deterministic signed feature hashing of word + char-trigram features. No model, no deps. It is the
  test double and a dev fallback (``IRIS_EMBEDDER=hashing``); it is lexical-ish, so it is never picked automatically.
* ``OnnxEmbedder``: the real local model (bge-small-en-v1.5 style) via onnxruntime + tokenizers, imported LAZILY and only
  loaded from a directory that already exists on disk (``IRIS_EMBED_MODEL_DIR``, default
  ``<data dir>/models/bge-small-en-v1.5``). A missing package or file, a symlink that leaves the folder, an oversized or external-data
  model, or a SHA-256 mismatch against the configured pin (``IRIS_EMBED_MODEL_SHA256`` or ``<data dir>/embed_model.pins``,
  covering model.onnx AND tokenizer.json) makes it unavailable with a path-free reason; it never downloads anything. Files
  are read once, hashed and loaded from those same bytes. With no pin the model is trusted as found; doctor/status say so.

``get_embedder(load=False)`` is what the turn path uses: it returns an embedder only if one is ALREADY loaded, so a turn never
waits for a model load (``ensure_loaded()`` does that, from the backfill thread).
"""
from __future__ import annotations

import hashlib
import logging
import math
import os
import re
import threading
from pathlib import Path
from typing import Protocol, Sequence

log = logging.getLogger("iris.semantic")

MAX_TEXT_CHARS = 2000          # input is truncated before embedding
DEFAULT_MODEL_DIR_NAME = "bge-small-en-v1.5"


class Embedder(Protocol):
    model_id: str
    dim: int
    min_cosine: float

    def embed(self, texts: Sequence[str]) -> list[list[float]]: ...


def _normalise(vec: list[float]) -> list[float]:
    n = math.sqrt(sum(x * x for x in vec))
    return [x / n for x in vec] if n > 0 else vec


class HashingEmbedder:
    """Deterministic feature-hashing embedder (md5 buckets, signed). Same text always gives the same vector."""

    def __init__(self, dim: int = 256, model_id: str | None = None, min_cosine: float = 0.30) -> None:
        if dim < 8:
            raise ValueError("dim must be >= 8")
        self.dim = dim
        self.model_id = model_id or f"hash-v1-{dim}"
        self.min_cosine = min_cosine

    @staticmethod
    def _features(text: str) -> list[str]:
        words = re.findall(r"\w+", text[:MAX_TEXT_CHARS].casefold())
        feats = [f"w:{w}" for w in words]
        for w in words:
            p = f"^{w}$"
            feats += [f"c:{p[i:i + 3]}" for i in range(max(len(p) - 2, 0))]
        return feats

    def embed(self, texts: Sequence[str]) -> list[list[float]]:
        out = []
        for t in texts:
            v = [0.0] * self.dim
            for f in self._features(str(t)):
                h = hashlib.md5(f.encode("utf-8")).digest()
                idx = int.from_bytes(h[:4], "little") % self.dim
                v[idx] += 1.0 if h[4] & 1 else -1.0
            out.append(_normalise(v))
        return out


def model_dir() -> Path:
    override = os.environ.get("IRIS_EMBED_MODEL_DIR")
    if override:
        return Path(override).expanduser()
    from hub import paths
    return paths.data_dir() / "models" / DEFAULT_MODEL_DIR_NAME


def dir_label(d: Path | None = None) -> str:
    """Relative, path-free name of the model directory for status/doctor text (never the OS user name)."""
    if d is None and os.environ.get("IRIS_EMBED_MODEL_DIR"):
        return "the IRIS_EMBED_MODEL_DIR folder"
    if d is None or d.name == DEFAULT_MODEL_DIR_NAME:
        return f"<data dir>/models/{DEFAULT_MODEL_DIR_NAME}"
    return "the configured model folder"


class Busy(Exception):
    """The embedder is occupied (a backfill batch holds it) and the caller's time ran out."""


class OnnxEmbedder:
    """bge-small style encoder (CLS pooling, L2-normalised). Construct via ``load_onnx`` (it validates first)."""

    model_id = "bge-small-en-v1.5"
    dim = 384
    min_cosine = 0.45
    MAX_TOKENS = 256
    pinned = False                 # set by load_onnx: True only when a SHA-256 pin was configured AND matched

    def __init__(self, session, tokenizer, dim: int) -> None:
        self._session = session
        self._tok = tokenizer
        self.dim = dim
        self._names = {i.name for i in session.get_inputs()}
        self._lock = threading.Lock()   # one inference at a time (pool of 1)

    def embed(self, texts: Sequence[str]) -> list[list[float]]:
        return self._run(texts, None)

    def embed_query(self, texts: Sequence[str], timeout: float) -> list[list[float]]:
        """Turn-path variant: waits at most ``timeout`` seconds for the (backfill-shared) session, else raises ``Busy``
        so the caller can answer from keyword search at once instead of queueing behind a batch."""
        return self._run(texts, max(0.0, float(timeout)))

    def _run(self, texts: Sequence[str], timeout: float | None) -> list[list[float]]:
        import numpy as np
        batch = [str(t)[:MAX_TEXT_CHARS] for t in texts]
        if not batch:
            return []
        if not (self._lock.acquire() if timeout is None else self._lock.acquire(timeout=timeout)):
            raise Busy("embedder busy")
        try:
            enc = self._tok.encode_batch(batch)
            ids = np.array([e.ids for e in enc], dtype=np.int64)
            mask = np.array([e.attention_mask for e in enc], dtype=np.int64)
            feeds = {"input_ids": ids, "attention_mask": mask}
            if "token_type_ids" in self._names:
                feeds["token_type_ids"] = np.zeros_like(ids)
            hidden = self._session.run(None, {k: v for k, v in feeds.items() if k in self._names})[0]
        finally:
            self._lock.release()
        cls = hidden[:, 0, :]
        norm = np.linalg.norm(cls, axis=1, keepdims=True)
        norm[norm == 0] = 1.0
        return (cls / norm).astype("float32").tolist()


# ---------------------------------------------------------------------------------------------- trust in the model files
MIN_DIM, MAX_DIM = 1, 2048
MAX_MODEL_BYTES = 512 * 1024 * 1024        # bge-small is ~130 MB; anything past this is not the model we support
MAX_TOKENIZER_BYTES = 32 * 1024 * 1024
_EXTERNAL_DATA_SUFFIXES = (".onnx_data", ".onnx.data", ".onnx_data.bin", ".data")
PINS_FILE_NAME = "embed_model.pins"        # lives in the data dir, NOT beside the model; protected like forge.db
_HEX64 = re.compile(r"[0-9a-f]{64}")


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def pins_path() -> Path:
    from hub import paths
    return paths.data_dir() / PINS_FILE_NAME


def parse_pins(raw: str) -> dict[str, str]:
    """``model.onnx=<sha256>,tokenizer.json=<sha256>`` (comma / space / semicolon separated). Raises ValueError."""
    pins: dict[str, str] = {}
    for part in re.split(r"[,\s;]+", raw.strip()):
        if not part:
            continue
        name, sep, digest = part.partition("=")
        name, digest = name.strip().lower(), digest.strip().lower()
        if not sep or not name or not _HEX64.fullmatch(digest):
            raise ValueError("pin must look like model.onnx=<64 hex>,tokenizer.json=<64 hex>")
        pins[name] = digest
    missing = [n for n in ("model.onnx", "tokenizer.json") if n not in pins]
    if missing:
        raise ValueError("pin must cover " + " and ".join(missing))
    return pins


def configured_pins() -> tuple[dict[str, str] | None, str]:
    """(pins, source) when a pin is configured (env ``IRIS_EMBED_MODEL_SHA256`` first, then the data-dir pin file);
    (None, "") when not. Raises ValueError for a configured but malformed pin (the model is then refused, never trusted)."""
    env = os.environ.get("IRIS_EMBED_MODEL_SHA256", "").strip()
    if env:
        return parse_pins(env), "IRIS_EMBED_MODEL_SHA256"
    try:
        f = pins_path()
        if f.is_file():
            return parse_pins(f.read_text(encoding="utf-8")), PINS_FILE_NAME
    except OSError as e:
        raise ValueError(f"pin file unreadable ({type(e).__name__})") from e
    return None, ""


def pin_status() -> str:
    """One word for doctor/status: ``pinned`` | ``unpinned`` | ``invalid``. Files are not hashed here."""
    try:
        pins, _ = configured_pins()
    except ValueError:
        return "invalid"
    return "pinned" if pins else "unpinned"


def _inside(root: Path, p: Path) -> bool:
    rr = os.path.normcase(os.path.realpath(root))
    rp = os.path.normcase(os.path.realpath(p))
    return rp == rr or rp.startswith(rr.rstrip("\\/") + os.sep)


def _read_once(root: Path, p: Path, cap: int) -> bytes:
    """Read a model file ONCE into memory: refuses links that leave ``root``, non-regular files and over-cap sizes. The
    caller hashes and loads these very bytes (no second open by path, so no check/use race)."""
    import stat as _stat
    if not _inside(root, p):
        raise ValueError(f"{p.name} resolves outside the model folder (symlink/junction); refusing it")
    with open(p, "rb") as f:
        st = os.fstat(f.fileno())
        if not _stat.S_ISREG(st.st_mode):
            raise ValueError(f"{p.name} is not a regular file")
        if st.st_size > cap:
            raise ValueError(f"{p.name} is larger than the {cap >> 20} MB limit")
        data = f.read(cap + 1)
    if len(data) > cap:
        raise ValueError(f"{p.name} is larger than the {cap >> 20} MB limit")
    return data


def load_onnx(directory: Path | None = None) -> tuple[OnnxEmbedder | None, str]:
    """(embedder, "") on success or (None, reason). Never raises, never downloads. The reason never contains a path."""
    d = directory or model_dir()
    label = dir_label(directory)
    model = next((p for p in (d / "model.onnx", d / "onnx" / "model.onnx") if p.is_file()), None)
    tok = d / "tokenizer.json"
    if model is None or not tok.is_file():
        return None, (f"model files not found in {label} (need model.onnx and tokenizer.json; "
                      "copy them there, no download is attempted)")
    try:
        names = [p.name for p in d.iterdir()]
        if (d / "onnx").is_dir():
            names += [p.name for p in (d / "onnx").iterdir()]
    except OSError:
        names = []
    if any(n.lower().endswith(_EXTERNAL_DATA_SUFFIXES) for n in names):
        return None, "models with external data files are not supported; use a single-file model.onnx"
    try:
        pins, pin_src = configured_pins()
    except ValueError as e:
        return None, f"embedding model pin is invalid ({e}); refusing to load the model"
    try:
        model_bytes = _read_once(d, model, MAX_MODEL_BYTES)
        tok_bytes = _read_once(d, tok, MAX_TOKENIZER_BYTES)
    except (OSError, ValueError) as e:
        return None, f"could not read the model files: {e if isinstance(e, ValueError) else type(e).__name__}"
    if pins is not None:
        for name, data in (("model.onnx", model_bytes), ("tokenizer.json", tok_bytes)):
            if _sha256_bytes(data) != pins[name]:
                return None, f"{name} does not match the pinned SHA-256 ({pin_src}); refusing to load it"
    side = model.with_name("model.onnx.sha256")           # legacy sidecar: a consistency check only, never trust
    if side.is_file():
        try:
            want = _read_once(d, side, 4096).decode("utf-8").split()[0].lower()
            if _sha256_bytes(model_bytes) != want:
                return None, "model.onnx does not match its pinned SHA-256; refusing to load it"
        except (OSError, ValueError, IndexError) as e:
            return None, f"could not verify model.onnx checksum: {type(e).__name__}"
    try:
        import onnxruntime as ort           # lazy: the hub starts without it
        from tokenizers import Tokenizer
    except ImportError as e:
        return None, f"optional package missing ({e.name}); install onnxruntime and tokenizers to enable semantic memory"
    try:
        off = getattr(ort, "disable_telemetry_events", None)
        if callable(off):
            off()
        so = ort.SessionOptions()
        so.intra_op_num_threads = 2
        so.enable_profiling = False
        # No register_custom_ops_library / add_external_initializers anywhere, and the model is loaded from the hashed
        # bytes (not a path): a model naming a custom-op library or an external-data path cannot make ORT load code or
        # read files that were not hashed.
        session = ort.InferenceSession(model_bytes, so, providers=["CPUExecutionProvider"])
        tokenizer = Tokenizer.from_str(tok_bytes.decode("utf-8"))
        tokenizer.enable_truncation(max_length=OnnxEmbedder.MAX_TOKENS)
        tokenizer.enable_padding()
        shape = session.get_outputs()[0].shape
        dim = int(shape[-1]) if isinstance(shape[-1], int) else OnnxEmbedder.dim
        if not MIN_DIM <= dim <= MAX_DIM:
            return None, f"model declares an unsupported embedding size ({dim}); expected {MIN_DIM}..{MAX_DIM}"
        emb = OnnxEmbedder(session, tokenizer, dim)
        probe = emb.embed(["warm up"])
        if len(probe) != 1 or len(probe[0]) != dim or not all(math.isfinite(x) for x in probe[0]):
            return None, "model produced an invalid warm-up vector; refusing to use it"
        emb.pinned = pins is not None
        if not emb.pinned:
            log.warning("semantic memory: embedding model is UNPINNED (set IRIS_EMBED_MODEL_SHA256 to "
                        "model.onnx=<sha256>,tokenizer.json=<sha256>); it is trusted as found on disk")
        return emb, ""
    except Exception as e:  # noqa: BLE001 - a broken model must degrade to keyword search, not crash the hub
        return None, f"embedding model failed to load: {type(e).__name__}"


# ---------------------------------------------------------------------------------------------- registry

_lock = threading.Lock()
_embedder: Embedder | None = None
_override: Embedder | None = None
_reason = "not loaded yet"
_tried = False


def set_embedder(emb: Embedder | None) -> None:
    """Tests (and tooling) install an embedder explicitly; ``None`` restores automatic selection."""
    global _override, _tried, _embedder, _reason
    with _lock:
        _override = emb
        _embedder, _tried, _reason = None, False, "not loaded yet"


def ensure_loaded() -> Embedder | None:
    """Load (once) the best available embedder. May take seconds: call from a background thread, never a turn."""
    global _embedder, _tried, _reason
    with _lock:
        if _override is not None:
            return _override
        if _embedder is not None or _tried:
            return _embedder
        _tried = True
        if os.environ.get("IRIS_EMBEDDER", "").strip().lower() == "hashing":
            _embedder, _reason = HashingEmbedder(), ""
            return _embedder
    emb, why = load_onnx()
    with _lock:
        _embedder, _reason = emb, why
    if emb is None:
        log.info("semantic memory: embedder unavailable (%s)", why)
    return emb


def get_embedder(load: bool = False) -> Embedder | None:
    """The loaded embedder or None. ``load=False`` (turn path) never starts a load."""
    if _override is not None:
        return _override
    if _embedder is not None or not load:
        return _embedder
    return ensure_loaded()


def unavailable_reason() -> str:
    if _override is not None or _embedder is not None:
        return ""
    return _reason
