"""ME-01 semantic memory: local CPU embeddings + hybrid (keyword + cosine) search. See docs/SEMANTIC-MEMORY.md.

Off by default (setting ``semantic_memory_enabled``). When off, or when no embedder is available, every caller falls back
to the keyword search that existed before; ``status()`` says which and why.
"""
from __future__ import annotations

import re
from typing import Any

from hub.semantic import embed, hybrid, store

_PATH_RE = re.compile(r"(?:[A-Za-z]:[\\/]|\\\\|/(?:[\w.~-]+/)+)[^\s)\"']*")


def scrub(text: str) -> str:
    """Remove anything path-like (and so any OS user name inside it) from text that leaves the machine's owner."""
    return _PATH_RE.sub("<path>", str(text))


def status() -> dict[str, Any]:
    """Read-only summary for doctor / REST. Never loads a model, never returns memory text."""
    out: dict[str, Any] = {"enabled": hybrid.enabled(), "embedder": None, "model": None, "dim": None,
                           "reason": "", "vectors": {}, "pending": None, "paused": hybrid.paused(),
                           "last_error": hybrid.last_error(), "mode": "keyword", "pin": embed.pin_status(),
                           "model_trusted_by_pin": None}
    emb = embed.get_embedder(load=False)
    if emb is not None:
        out.update(embedder=type(emb).__name__, model=emb.model_id, dim=emb.dim)
        if hasattr(emb, "pinned"):
            out["model_trusted_by_pin"] = bool(emb.pinned)
            if not emb.pinned:
                out["reason"] = "embedding model is unpinned (IRIS_EMBED_MODEL_SHA256 not set)"
    else:
        out["reason"] = scrub(embed.unavailable_reason() or "no embedder loaded")
    try:
        from hub import memory
        with memory._connect() as conn:
            store.ensure_schema(conn)
            out["vectors"] = store.counts(conn, emb.model_id if emb else None)
            if emb is not None:
                out["pending"] = store.pending_count(conn, emb.model_id)
    except Exception as e:  # noqa: BLE001 - status must not raise
        out["reason"] = scrub(out["reason"] + f" (store unreadable: {type(e).__name__})").strip()
    if out["enabled"] and emb is not None and not out["paused"]:
        out["mode"] = "hybrid"
    return out


def doctor_line() -> tuple[str, str]:
    """(status word ok|info, one-line detail) for ``python -m hub doctor``. Checks files and packages only: no model load,
    no database access."""
    import importlib.util
    import os
    if os.environ.get("IRIS_EMBEDDER", "").strip().lower() == "hashing":
        return "info", "semantic memory: dev hashing embedder selected (IRIS_EMBEDDER=hashing), not a real model"
    d = embed.model_dir()
    pin = embed.pin_status()
    has_files = (d / "tokenizer.json").is_file() and ((d / "model.onnx").is_file() or (d / "onnx" / "model.onnx").is_file())
    missing = [m for m in ("onnxruntime", "tokenizers") if importlib.util.find_spec(m) is None]
    if has_files and not missing:
        if pin == "invalid":
            return "info", "semantic memory: the embedding model pin is malformed, so the model will be refused"
        note = "" if pin == "pinned" else (
            "; model is UNPINNED (set IRIS_EMBED_MODEL_SHA256=model.onnx=<sha256>,tokenizer.json=<sha256>)")
        return "ok", ("semantic memory: embedding model files and packages present; turn on with setting "
                      "semantic_memory_enabled (admin)" + note)
    why = f"no embedding model in {embed.dir_label()}" if not has_files else "model files present"
    if missing:
        why += f"; missing package(s): {', '.join(missing)}"
    return "info", f"semantic memory: keyword search only ({why})"
