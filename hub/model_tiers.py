"""SP-06: hardware tiers. Pure decision logic over detected hardware plus the profile writer.

``tier_for`` is deterministic and table driven (fake nvidia-smi output in tests). ``write_profile`` only ever
writes the DATA-DIR ``models.json`` (never the copy bundled with the code) and keeps unrelated keys such as
``num_ctx``. Nothing here touches the network or loads a model.
"""
from __future__ import annotations

import json
import os
import shutil
import tempfile
from pathlib import Path
from typing import Any

from hub import paths

TIERS_PATH = paths.HUB_DIR / "model_tiers.json"
ORDER = ("T1", "T2", "T3", "T4")  # best first
UNSUPPORTED = "unsupported"


def load_table() -> dict[str, Any]:
    return json.loads(TIERS_PATH.read_text(encoding="utf-8"))


def detect_hardware(env: dict[str, str] | None = None) -> dict[str, Any]:
    """GPU (nvidia-smi), RAM, cores and free disk. Missing probes yield None, never an exception."""
    from hub import doctor
    gpu = None
    try:
        info = doctor.gpu_info()
    except Exception:  # noqa: BLE001 - a broken probe means "no GPU", not a crashed wizard
        info = None
    if info:
        gpu = {"name": info[0], "vram_gb": round(info[1], 1), "vendor": "nvidia"}
    elif (env or os.environ).get("IRIS_GPU_USABLE") == "1":
        gpu = {"name": "GPU reported usable by Ollama", "vram_gb": 8.0, "vendor": "other"}
    ram = free = None
    try:
        import psutil
        vm = psutil.virtual_memory()
        ram, free = round(vm.total / 1024 ** 3, 1), round(vm.available / 1024 ** 3, 1)
    except Exception:  # noqa: BLE001
        pass
    try:
        disk = round(shutil.disk_usage(paths.data_dir(env)).free / 1024 ** 3, 1)
    except OSError:
        disk = None
    return {"gpu": gpu, "ram_gb": ram, "ram_free_gb": free, "cpu_cores": os.cpu_count(), "disk_free_gb": disk}


def tier_for(gpu: dict[str, Any] | None, ram_gb: float | None, table: dict[str, Any] | None = None) -> str:
    """T1..T4 or 'unsupported'. NVIDIA by VRAM; another usable GPU is T3; no usable GPU needs 16 GB RAM (T4)."""
    table = table or load_table()
    tiers = table["tiers"]
    min_ram = float(table.get("min_ram_gb_cpu", 16))
    if gpu:
        vram = float(gpu.get("vram_gb") or 0)
        if gpu.get("vendor") == "nvidia":
            for t in ("T1", "T2", "T3"):
                if vram >= tiers[t]["min_vram_gb"]:
                    return t
        else:
            return "T3"  # AMD/Intel GPU that Ollama reports usable: one small model
    if ram_gb is not None and ram_gb >= min_ram:
        return "T4"
    return UNSUPPORTED


def describe(tier: str, table: dict[str, Any] | None = None) -> dict[str, Any]:
    table = table or load_table()
    if tier == UNSUPPORTED:
        return {"tier": tier, "label": "Not enough for a hub", "benchmarked": True, "downloads": [], "total_gb": 0,
                "note": "This PC is too small to run IRIS's models. Choose \"Connect to my hub\" and use another PC."}
    info = table["tiers"][tier]
    sizes = table.get("download_gb", {})
    models = sorted({m for chain in info["roles"].values() for m in chain[:1]})
    downloads = [{"model": m, "gb": sizes.get(m)} for m in models]
    total = round(sum(d["gb"] or 0 for d in downloads), 1)
    return {"tier": tier, "label": info["label"], "benchmarked": info["benchmarked"], "note": info["note"],
            "roles": info["roles"], "downloads": downloads, "total_gb": total}


def is_upgrade(chosen: str, detected: str) -> bool:
    """True when ``chosen`` is a bigger tier than the hardware supports (user override upward)."""
    if detected == UNSUPPORTED:
        return chosen in ORDER
    return ORDER.index(chosen) < ORDER.index(detected)


def profile_path(env: dict[str, str] | None = None) -> Path:
    return paths.data_dir(env) / "models.json"


def read_stamp(env: dict[str, str] | None = None) -> dict[str, Any]:
    try:
        d = json.loads(profile_path(env).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return {"tier": d.get("_tier"), "detected": d.get("_detected")} if d.get("_tier") else {}


def write_profile(tier: str, detected: dict[str, Any], env: dict[str, str] | None = None,
                  path: Path | None = None) -> Path:
    """Write the tier's roles into the data-dir models.json with a ``_tier``/``_detected`` stamp."""
    table = load_table()
    if tier not in table["tiers"]:
        raise ValueError(f"unknown tier {tier!r}")
    target = Path(path) if path else profile_path(env)
    bundled = (paths.HUB_DIR / "models.json").resolve()
    if target.resolve() == bundled:
        raise ValueError("refusing to overwrite the bundled models.json (set IRIS_HOME or run a production hub)")
    existing: dict[str, Any] = {}
    try:
        existing = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        pass
    existing["roles"] = {k: list(v) for k, v in table["tiers"][tier]["roles"].items()}
    existing["_tier"] = tier
    existing["_detected"] = detected
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(target.parent), prefix=".models-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(existing, f, indent=2)
        os.replace(tmp, target)
    except OSError:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return target


def main(argv: list[str] | None = None) -> int:
    """`python -m hub.model_tiers --json` prints hardware + detected tier + every tier's card;
    `--apply T1..T4` writes that tier into the data-dir models.json. Used by the first-run wizard BEFORE the hub runs."""
    import argparse
    ap = argparse.ArgumentParser(prog="python -m hub.model_tiers")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--apply", choices=ORDER)
    args = ap.parse_args(argv)
    hw = detect_hardware()
    detected = tier_for(hw["gpu"], hw["ram_gb"])
    table = load_table()
    out: dict[str, Any] = {"detected": hw, "tier": detected, "info": describe(detected, table),
                           "tiers": {t: describe(t, table) for t in ORDER}, "current": read_stamp()}
    if args.apply:
        path = write_profile(args.apply, hw)
        out["applied"] = args.apply
        out["override_above_hardware"] = is_upgrade(args.apply, detected)
        out["path"] = path.name
        out["current"] = read_stamp()
    print(json.dumps(out))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
