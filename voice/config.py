"""Load voice/config.json and configure environment."""
import json
import os
from pathlib import Path


def _endpoints():
    import importlib.util
    path = Path(__file__).resolve().parent.parent / "clients" / "laptop" / "endpoints.py"
    spec = importlib.util.spec_from_file_location("iris_endpoints", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def load_config() -> dict:
    cfg_path = Path(__file__).parent / "config.json"
    if not cfg_path.exists():
        raise FileNotFoundError(
            "voice/config.json not found — copy config.json.template and fill in your keys."
        )
    with open(cfg_path, encoding="utf-8") as f:
        cfg = json.load(f)

    cfg["hub_urls"] = _endpoints().urls_from_config(cfg)  # old `hub_url` still read
    os.environ.setdefault("KERAS_BACKEND", cfg.get("keras_backend", "torch"))
    return cfg
