"""Moonshine speech-to-text wrapper."""
import numpy as np


class Transcriber:
    """Lazy-load Moonshine on first use so startup is fast."""

    def __init__(self, model_name: str = "moonshine/base", post_hook=None) -> None:
        # Optional str -> str applied to each transcript (e.g. hub.lexicon.correct); a failing hook falls back to raw text.
        self.post_hook = post_hook
        self._model_name = model_name
        self._model = None
        self._backend = ""
        self._keras_model = None

    def warmup(self) -> None:
        """Load model now so first transcription has no cold-start delay."""
        self._load()
        if self._backend == "keras" and self._keras_model is None:
            self._keras_model = self._model.load_model(self._model_name)

    def _load(self) -> None:
        if self._model is not None:
            return
        try:
            # Prefer the ONNX model — faster, no Keras/torch graph overhead.
            from moonshine.onnx_model import MoonshineOnnxModel  # type: ignore
            self._model = MoonshineOnnxModel(model_name=self._model_name)
            self._backend = "onnx"
            print(f"[transcribe] Moonshine ONNX ready ({self._model_name})")
        except Exception:
            # Fall back to Keras model (needs KERAS_BACKEND=torch in env).
            import moonshine  # type: ignore
            self._model = moonshine
            self._backend = "keras"
            print(f"[transcribe] Moonshine Keras ready ({self._model_name})")

    def transcribe(self, audio: np.ndarray) -> str:
        """audio: float32 numpy array at 16 kHz, shape (N,) (or (1, N)); post_hook applied to the result."""
        text = self._transcribe_raw(audio)
        if self.post_hook and text:
            try:
                return self.post_hook(text) or text
            except Exception as e:  # noqa: BLE001 - never lose the transcript to a hook fault
                print(f"[transcribe] post_hook failed ({type(e).__name__}); using raw text")
        return text

    def transcribe_window(self, audio: np.ndarray, window_s: float = 1.5) -> str:
        """Window mode for streaming partials (R3-11a): the LAST ``window_s`` seconds, raw text. No lexicon hook
        (a partial is never shown or stored) and no exception for a too-short window: that is just ''. """
        arr = np.asarray(audio, dtype=np.float32).reshape(-1)[-int(window_s * _SAMPLE_RATE):]
        if arr.size < _MIN_SAMPLES:
            return ""
        return self._transcribe_raw(arr).strip()

    def _transcribe_raw(self, audio: np.ndarray) -> str:
        """audio: float32 numpy array at 16 kHz, shape (N,) (or (1, N))."""
        self._load()
        audio = _prepare_audio(audio)
        if audio is None:
            return ""
        if self._backend == "onnx":
            tokens = self._model.generate(audio)
            result = self._model.tokenizer.decode_batch(tokens)
            return result[0] if isinstance(result, list) else str(result)
        # Keras path: moonshine.transcribe() wants a (batch, samples) tensor and
        # reloads the weights on every call when handed a model *name*, so build
        # the model object once and reuse it.
        if self._keras_model is None:
            self._keras_model = self._model.load_model(self._model_name)
        result = self._model.transcribe(audio, self._keras_model)
        return result[0] if isinstance(result, list) else str(result)


_SAMPLE_RATE = 16_000
_MIN_SAMPLES = int(_SAMPLE_RATE * 0.11)  # Moonshine rejects clips <= 0.1 s
_MAX_SAMPLES = _SAMPLE_RATE * 60  # ... and >= 64 s


def _prepare_audio(audio: np.ndarray) -> "np.ndarray | None":
    """Coerce to float32 shape (1, N) within Moonshine's accepted length range."""
    arr = np.asarray(audio, dtype=np.float32).reshape(-1)
    if arr.size == 0:
        return None
    if arr.size < _MIN_SAMPLES:
        arr = np.pad(arr, (0, _MIN_SAMPLES - arr.size))
    if arr.size > _MAX_SAMPLES:
        arr = arr[:_MAX_SAMPLES]
    return arr[None, :]
