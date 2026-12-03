"""IRIS doctor: diagnose an install and say how to fix each problem.

Two modes: ``hub`` (this machine runs the hub, Ollama and the models) and
``client`` (a laptop that only runs the app/agent and talks to a remote hub).
The mode is detected from ``.iris-role`` (written by ``setup.py``), else from
clients/laptop/config.json's hub_url host; force it with ``--role client|hub``.

Run ``python -m hub doctor`` (or ``npm run doctor``). Every check yields one of
PASS / WARN / FAIL / INFO plus a fix hint. Exit status is 1 if anything FAILs.
``--json`` prints machine-readable output (used by the UI via GET /api/doctor).

Standard library only at import time, so it works on a half-installed machine.
Secrets are never printed: the token is only ever reported as a length.
"""
from __future__ import annotations

import argparse
import importlib
import importlib.util
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import asdict, dataclass
from pathlib import Path

MIN_TOKEN_CHARS = 32  # mirrors hub/auth.py MIN_TOKEN_CHARS

PASS, WARN, FAIL, INFO = "PASS", "WARN", "FAIL", "INFO"

# Approximate download / VRAM footprint in GB (weights + a little context).
# Ollama cannot report the size of a model that is not pulled yet, so this is a
# best-effort table used for prompts and the co-residency estimate.
APPROX_GB: dict[str, float] = {
    "qwen3:4b-instruct": 2.5,
    "qwen2.5:7b": 4.7,
    "qwen3:14b": 9.3,
    "gpt-oss:20b": 13.0,
    "gemma4:12b": 8.1,
    "llava:7b": 4.7,
    "llama3.1:8b": 4.9,
}

_WS_URL = re.compile(r"^wss?://", re.I)


@dataclass
class Check:
    name: str
    status: str
    detail: str
    hint: str = ""


# --- helpers ----------------------------------------------------------------

def _default_port(env: dict[str, str]) -> int:
    from hub import paths
    return paths.default_port(env)


def default_root() -> Path:
    override = os.environ.get("IRIS_ROOT")
    return Path(override).resolve() if override else Path(__file__).resolve().parent.parent


def parse_env_text(text: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for line in text.splitlines():
        m = re.match(r"^\s*([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*?)\s*$", line)
        if not m or line.lstrip().startswith("#"):
            continue
        out[m.group(1)] = re.sub(r"^(['\"])(.*)\1$", r"\2", m.group(2))
    return out


def load_env(root: Path) -> dict[str, str]:
    """hub/.env overlaid by the real environment (same precedence as the launcher)."""
    env: dict[str, str] = {}
    path = root / "hub" / ".env"
    try:
        env.update(parse_env_text(path.read_text(encoding="utf-8")))
    except OSError:
        pass
    env.update({k: v for k, v in os.environ.items() if k in env or k.startswith(("IRIS_", "HUB_", "OLLAMA_"))})
    return env


def norm_model(name: str) -> str:
    return name if ":" in name else f"{name}:latest"


def _http_json(url: str, timeout: float = 2.0):
    req = urllib.request.Request(url, headers={"Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:  # noqa: S310 - local URLs only
        return json.loads(r.read().decode("utf-8") or "null")


def _run(cmd: list[str], timeout: float = 6.0) -> str | None:
    # QW-01: diagnostics shell out to fixed, read-only commands (node --version, icacls,
    # nvidia-smi, git status, tailscale ip); none of them need the hub's secrets, so give
    # them the same minimal allowlisted env as every other child process. Imported lazily
    # so this module keeps working at import time with nothing beyond the standard library.
    from hub.tools.safe_env import build_minimal_env
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, check=False,
                           env=build_minimal_env())
    except (OSError, subprocess.SubprocessError):
        return None
    return (p.stdout or "") + (p.stderr or "") if p.returncode == 0 else None


def ollama_root(env: dict[str, str]) -> str:
    base = env.get("OLLAMA_BASE_URL", "http://localhost:11434/v1").rstrip("/")
    return base[:-3] if base.endswith("/v1") else base


def load_roles(root: Path, env: dict[str, str]) -> dict[str, list[str]]:
    roles: dict[str, list[str]] = {}
    try:
        data = json.loads((root / "hub" / "models.json").read_text(encoding="utf-8"))
        for role, models in (data.get("roles") or {}).items():
            if isinstance(models, list):
                roles[role] = [m for m in models if isinstance(m, str)]
    except (OSError, ValueError):
        pass
    for role in list(roles):
        override = env.get(f"IRIS_MODEL_{role.upper()}")
        if override:
            roles[role] = [m.strip() for m in override.split(",") if m.strip()]
    return roles


def read_json(path: Path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


# --- individual checks --------------------------------------------------------

def check_python() -> list[Check]:
    v = sys.version_info
    ver = f"{v.major}.{v.minor}.{v.micro}"
    if v < (3, 11):
        return [Check("Python", FAIL, f"{ver} is too old", "Install Python 3.13 from python.org.")]
    if v < (3, 13):
        return [Check("Python", WARN, f"{ver} (3.13 is what IRIS is tested on)", "Install Python 3.13 if you hit odd errors.")]
    return [Check("Python", PASS, ver)]


def check_python_deps() -> list[Check]:
    core = ["fastapi", "uvicorn", "httpx", "dotenv", "psutil", "websockets", "openai", "aiofiles"]
    missing = []
    for mod in core:
        try:
            importlib.import_module(mod)
        except Exception:  # noqa: BLE001 - any import failure means "not usable"
            missing.append(mod)
    out = []
    if missing:
        out.append(Check("Python packages", FAIL, "cannot import: " + ", ".join(missing),
                         "Run: python -m pip install -r hub/requirements.txt"))
    else:
        out.append(Check("Python packages", PASS, "hub dependencies import cleanly"))
    google = [m for m in ("googleapiclient", "google_auth_oauthlib") if importlib.util.find_spec(m) is None]
    if google:
        out.append(Check("Google libraries", WARN, "missing: " + ", ".join(google),
                         "Only needed for calendar/email. Run: python -m pip install -r hub/requirements.txt"))
    return out


def check_node(root: Path) -> list[Check]:
    node = shutil.which("node")
    out = []
    if not node:
        out.append(Check("Node.js", FAIL, "not found on PATH", "Install Node 22.12 or newer from nodejs.org (needed for the launcher and the app)."))
    else:
        text = (_run([node, "--version"]) or "").strip()
        m = re.match(r"v(\d+)(?:\.(\d+))?", text)
        have = (int(m.group(1)), int(m.group(2) or 0)) if m else None
        if have and have < (18, 0):
            out.append(Check("Node.js", FAIL, f"{text} is too old", "Install Node 22.12 or newer from nodejs.org."))
        elif have and have < (22, 12):
            out.append(Check("Node.js", WARN, f"{text} runs the launcher, but the app needs 22.12 or newer",
                             "Install the current LTS from nodejs.org."))
        else:
            out.append(Check("Node.js", PASS, text or "present"))
    client = root / "clients" / "laptop"
    if (client / "package.json").is_file():   # an installed hub has this folder only for the helper files it loads
        if (client / "node_modules").is_dir():
            out.append(Check("App dependencies", PASS, "clients/laptop/node_modules present"))
        else:
            out.append(Check("App dependencies", WARN, "clients/laptop/node_modules missing",
                             "Run: python scripts/setup.py (or: cd clients/laptop && npm install)"))
    return out


def check_token(root: Path, env: dict[str, str]) -> list[Check]:
    out = []
    env_path = root / "hub" / ".env"
    try:
        file_vals = parse_env_text(env_path.read_text(encoding="utf-8"))
    except OSError:
        file_vals = {}
    from hub import paths as _paths
    full_env = dict(env)
    token, source = _paths.effective_token(file_vals, full_env)
    file_token = (file_vals.get("IRIS_TOKEN") or "").strip()
    ignored = bool((full_env.get("IRIS_TOKEN") or "").strip()) and source != "process environment"
    if not env_path.is_file():
        out.append(Check("hub/.env", WARN, "not found (hub runs with defaults, loopback only)",
                         "Run: python scripts/setup.py"))
    else:
        out.append(Check("hub/.env", PASS, "present"))
        out.extend(_perm_check(env_path))
    if not token:
        out.append(Check("IRIS_TOKEN", WARN, "not set: hub accepts this machine only; other devices cannot connect",
                         "Run: python scripts/setup.py (generates one)"))
    elif len(token) < MIN_TOKEN_CHARS:
        out.append(Check("IRIS_TOKEN", FAIL, f"only {len(token)} characters; the hub refuses to start below {MIN_TOKEN_CHARS}",
                         "Run: python scripts/setup.py --force (generates a strong token and updates every client)"))
    else:
        out.append(Check("IRIS_TOKEN", PASS, f"set ({len(token)} characters), source: {source}"
                         + (" (an inherited process IRIS_TOKEN is ignored: staging/isolated hub)" if ignored else "")))
    if source == "process environment" and file_token and file_token != token:
        out.append(Check("IRIS_TOKEN source", WARN, "the process environment overrides the token in the env file",
                         "Unset IRIS_TOKEN in the shell/launcher unless that is intended"))
    return out


def check_oauth(root: Path, env: dict[str, str]) -> list[Check]:
    """OAuth device-grant health: auth mode, grant count, hub secret, legacy-token exposure."""
    import sqlite3

    from hub import paths

    mode = env.get("IRIS_AUTH_MODE", "").strip().lower().replace("-", "_") or "hybrid"
    mode = "oauth_only" if mode == "oauth_only" else "hybrid"
    db = root / "hub" / (env.get("DB_PATH", "").strip() or "iris.db")
    secret = Path(str(db) + ".oauth_secret")
    grants = None
    if db.is_file():
        try:
            conn = sqlite3.connect(paths.sqlite_ro_uri(db), uri=True)
            try:
                grants = conn.execute("SELECT COUNT(*) FROM oauth_grants WHERE revoked_at IS NULL").fetchone()[0]
            finally:
                conn.close()
        except sqlite3.Error:
            grants = 0  # no oauth tables yet: created on first hub start
    out = [Check("Auth mode", PASS if mode == "oauth_only" else INFO,
                 "oauth_only (legacy IRIS_TOKEN limited to loopback + owner bootstrap)" if mode == "oauth_only"
                 else "hybrid (IRIS_TOKEN and OAuth device grants both accepted)",
                 "" if mode == "oauth_only" else "After pairing every device: set IRIS_AUTH_MODE=oauth_only in hub/.env")]
    out.append(Check("Paired devices", INFO, "no database yet" if grants is None else f"{grants} active grant(s)",
                     "Pair one: python scripts/setup.py --client-only --oauth" if not grants else ""))
    if not secret.exists():
        out.append(Check("OAuth secret", INFO, "not created yet (the hub creates it on first start)"))
    else:
        data = secret.read_bytes().strip()
        if len(data) < 32:
            out.append(Check("OAuth secret", FAIL, f"only {len(data)} bytes: access tokens would be forgeable",
                             "Run: python -m hub auth rotate-secret"))
        else:
            out.extend(Check("OAuth secret permissions", c.status, c.detail, c.hint) for c in _perm_check(secret))
            out.append(Check("OAuth secret", PASS, "present, strong"))
    host = env.get("HUB_HOST", "127.0.0.1").strip()
    exposed = host not in ("127.0.0.1", "localhost", "::1", "")
    if mode == "hybrid" and env.get("IRIS_TOKEN", "").strip() and (exposed or grants):
        out.append(Check("Legacy token", WARN, "the shared IRIS_TOKEN still works on every device and endpoint",
                         "Once devices are paired via OAuth: IRIS_AUTH_MODE=oauth_only (docs/AUTH.md)"))
    return out


def _perm_check(path: Path) -> list[Check]:
    if os.name == "nt":
        text = _run(["icacls", str(path)]) or ""
        broad = [g for g in ("Everyone", "BUILTIN\\Users", "Authenticated Users") if g.lower() in text.lower()]
        if broad:
            return [Check("hub/.env permissions", WARN, "readable by " + ", ".join(broad),
                          f'Run: icacls "{path}" /inheritance:r /grant:r "%USERNAME%":F  (setup.py does this)')]
        return [Check("hub/.env permissions", PASS, "restricted to your account")]
    mode = path.stat().st_mode & 0o777
    if mode & 0o077:
        return [Check("hub/.env permissions", WARN, f"mode {oct(mode)} lets other users read the token", f"Run: chmod 600 {path}")]
    return [Check("hub/.env permissions", PASS, oct(mode))]


def check_legacy_model(root: Path) -> list[Check]:
    """OLLAMA_MODEL in hub/.env is a legacy single-model setting; with hub/models.json it only misleads."""
    try:
        env_file = parse_env_text((root / "hub" / ".env").read_text(encoding="utf-8"))
    except OSError:
        return []
    legacy = env_file.get("OLLAMA_MODEL", "").strip()
    if not legacy or not (root / "hub" / "models.json").is_file():
        return []
    roles = load_roles(root, {})
    used = {m for models in roles.values() for m in models[:1]}
    fix = "Remove it: python scripts/set_env.py --unset OLLAMA_MODEL (roles come from hub/models.json)"
    if legacy in used:
        return [Check("OLLAMA_MODEL", INFO, f"legacy setting {legacy!r} in hub/.env is ignored (hub/models.json decides)", fix)]
    return [Check("OLLAMA_MODEL", WARN, f"stale legacy setting {legacy!r} in hub/.env; hub/models.json decides, so it is ignored "
                  "(older launchers loaded it into the GPU anyway)", fix)]


def check_port(env: dict[str, str]) -> list[Check]:
    port = int(env.get("HUB_PORT") or _default_port(env))
    try:
        st = _http_json(f"http://127.0.0.1:{port}/status", timeout=1.5)
        if isinstance(st, dict) and ("connected_clients" in st or ("version" in st and "protocol" in st)):  # trimmed /status when a token is set
            return [Check("Hub", INFO, f"already running on port {port} ({st.get('connected_clients', 0)} client(s) connected)",
                          "Nothing to do. Stop it before starting a second hub on the same port.")]
    except (OSError, ValueError):
        pass
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.bind(("127.0.0.1", port))
    except OSError:
        return [Check(f"Port {port}", FAIL, "in use by another program (not an IRIS hub)",
                      f"Free the port or set HUB_PORT in hub/.env. Find it with: netstat -ano | findstr :{port}")]
    finally:
        s.close()
    return [Check(f"Port {port}", PASS, "free; hub is not running", "Start it with: npm run hub")]


def check_ollama(root: Path, env: dict[str, str]) -> tuple[list[Check], list[str] | None]:
    base = ollama_root(env)
    try:
        ver = _http_json(f"{base}/api/version", timeout=2.5) or {}
        tags = _http_json(f"{base}/api/tags", timeout=4.0) or {}
    except (OSError, ValueError):
        hint = "Start it with: ollama serve (npm run hub does this for you)"
        if not shutil.which("ollama"):
            hint = "Install Ollama from ollama.com, then run: ollama serve"
        return [Check("Ollama", FAIL, f"not reachable at {base}", hint)], None
    installed = [m.get("name", "") for m in tags.get("models", []) if isinstance(m, dict)]
    out = [Check("Ollama", PASS, f"v{ver.get('version', '?')} at {base}, {len(installed)} model(s) installed")]
    have = {norm_model(n) for n in installed}
    for role, models in load_roles(root, env).items():
        if not models:
            continue
        primary = models[0]
        if norm_model(primary) in have:
            out.append(Check(f"Model: {role}", PASS, primary))
            continue
        fallback = next((m for m in models[1:] if norm_model(m) in have), None)
        gb = APPROX_GB.get(primary)
        size = f" (~{gb:g} GB download)" if gb else ""
        if fallback:
            out.append(Check(f"Model: {role}", WARN, f"{primary} not installed; will use fallback {fallback}",
                             f"Run: ollama pull {primary}{size}"))
        elif role in ("fast", "agent"):
            out.append(Check(f"Model: {role}", FAIL, f"{primary} not installed", f"Run: ollama pull {primary}{size}"))
        else:
            out.append(Check(f"Model: {role}", WARN, f"{primary} not installed (optional feature)", f"Run: ollama pull {primary}{size}"))
    return out, installed


def _canary_resident(base: str, timeout: float = 15.0) -> tuple[bool, str] | None:
    """1-token generate on a resident model. None = nothing resident (nothing to test)."""
    import urllib.request
    try:
        ps = _http_json(f"{base}/api/ps", timeout=3.0) or {}
    except (OSError, ValueError):
        return False, "/api/ps did not answer"
    items = [m for m in ps.get("models", []) if isinstance(m, dict) and m.get("name")]
    names = [m["name"] for m in items]
    if not names:
        return None
    opts = {"num_predict": 1}
    if items[0].get("context_length"):
        opts["num_ctx"] = int(items[0]["context_length"])  # same context, or Ollama reloads the model
    body = json.dumps({"model": names[0], "prompt": "hi", "stream": False, "keep_alive": "30m",
                       "options": opts}).encode()
    req = urllib.request.Request(f"{base}/api/generate", data=body, headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:  # noqa: S310 - local Ollama
            r.read()
        return True, names[0]
    except (OSError, ValueError) as e:
        return False, f"{names[0]}: no answer within {timeout:.0f}s ({type(e).__name__})"


def check_resident_ctx(env: dict[str, str], ps: dict | None = None, want_fn=None) -> list[Check]:
    """WARN when a resident model's loaded context is smaller than the hub will request: Ollama then
    RELOADS the model on the next call (the load/evict churn behind the wedges)."""
    if ps is None:
        try:
            ps = _http_json(f"{ollama_root(env)}/api/ps", timeout=2.0) or {}
        except (OSError, ValueError):
            return []
    if want_fn is None:
        try:
            from hub import models
            want_fn = models.num_ctx_for
        except Exception:  # noqa: BLE001 - half-installed machine: nothing to compare
            return []
    out: list[Check] = []
    for m in ps.get("models", []):
        if not isinstance(m, dict) or not m.get("name") or not m.get("context_length"):
            continue
        have, want = int(m["context_length"]), int(want_fn(m["name"]))
        if 0 < have < want:
            name = m["name"]
            out.append(Check("Ollama resident context", WARN,
                             f"{name} is loaded at context {have} but the hub requests {want}; "
                             "the next call reloads the model",
                             f"Unload it so the hub reloads it once at the right size: ollama stop {name}"))
    return out


def check_ollama_health(env: dict[str, str], live: bool = False) -> list[Check]:
    """Is Ollama actually *answering* (not just listening)? Asks a running hub for its stall
    state and, with ``live``, runs the same 1-token canary the hub uses."""
    from hub.ollama_health import RESTART_FIX
    out: list[Check] = []
    port = int(env.get("HUB_PORT") or _default_port(env))
    try:
        st = _http_json(f"http://127.0.0.1:{port}/status", timeout=1.5)
    except (OSError, ValueError):
        st = None
    oll = st.get("ollama") if isinstance(st, dict) else None
    if isinstance(oll, dict):
        if oll.get("status") == "degraded":
            out.append(Check("Ollama responsiveness", FAIL,
                             f"the hub reports Ollama stopped responding: {oll.get('reason') or 'no answer'}",
                             RESTART_FIX))
        elif oll.get("stalled_models"):
            out.append(Check("Ollama responsiveness", WARN,
                             "a model swap hung (" + ", ".join(oll["stalled_models"]) + "); the hub is "
                             "using the already-loaded model meanwhile", RESTART_FIX))
    if live and not out:
        res = _canary_resident(ollama_root(env))
        if res is None:
            out.append(Check("Ollama responsiveness", INFO, "no model loaded; nothing to test"))
        elif res[0]:
            out.append(Check("Ollama responsiveness", PASS, f"{res[1]} answered a 1-token test"))
        else:
            out.append(Check("Ollama responsiveness", FAIL, f"Ollama is not answering: {res[1]}", RESTART_FIX))
    return out


def gpu_info() -> tuple[str, float] | None:
    text = _run(["nvidia-smi", "--query-gpu=name,memory.total", "--format=csv,noheader,nounits"])
    if not text:
        return None
    first = text.strip().splitlines()[0]
    try:
        name, mem = [p.strip() for p in first.rsplit(",", 1)]
        return name, float(mem) / 1024.0
    except ValueError:
        return None


def _tier_check(env: dict[str, str]) -> list[Check]:
    """SP-06: report the hardware tier; a user override above what the hardware supports is a WARN with the fix."""
    from hub import model_tiers
    env = {**os.environ, **env}  # the process env (IRIS_HOME) decides where models.json lives
    hw = model_tiers.detect_hardware(env)
    detected = model_tiers.tier_for(hw["gpu"], hw["ram_gb"])
    d = model_tiers.describe(detected)
    stamp = model_tiers.read_stamp(env).get("tier")
    if stamp in model_tiers.ORDER and model_tiers.is_upgrade(stamp, detected):
        return [Check("Hardware tier", WARN, f"set to {stamp} but this PC detects as {detected} ({d['label']})",
                      "Larger models may not fit and answers can fail or crawl. Set the tier back to the detected one in Settings > Setup.")]
    return [Check("Hardware tier", PASS if detected != model_tiers.UNSUPPORTED else WARN,
                  f"{detected}: {d['label']}" + ("" if d["benchmarked"] else " (not benchmarked on this class of card)"))]


def check_gpu(root: Path, env: dict[str, str]) -> list[Check]:
    gpu = gpu_info()
    if gpu is None:
        return [Check("GPU", WARN, "no NVIDIA GPU detected (nvidia-smi missing or failed)",
                      "IRIS runs on CPU but replies will be slow. A 16 GB NVIDIA GPU is recommended.")] + _tier_check(env)
    name, vram = gpu
    out = [Check("GPU", PASS, f"{name}, {vram:.0f} GB VRAM")]
    roles = load_roles(root, env)
    resident = [(r, roles[r][0]) for r in ("fast", "agent", "vision") if roles.get(r)]
    sizes = [(r, m, APPROX_GB.get(m)) for r, m in resident]
    known = [(r, m, g) for r, m, g in sizes if g]
    total = sum(g for _, _, g in known)
    usable = vram - 1.5  # desktop + context overhead
    if known and total > usable:
        pairs = ", ".join(f"{m} ~{g:g} GB" for _, m, g in known)
        out.append(Check("Model co-residency", WARN,
                         f"role models total ~{total:.0f} GB but only ~{usable:.0f} GB of VRAM is usable ({pairs})",
                         "This is normal on 16 GB: IRIS uses residency-aware routing (serves each request with whichever "
                         "model is already loaded) to avoid 10-20 s model swaps. Keep IRIS_RESIDENCY_ROUTING on (default). "
                         "A turn that needs the vision model will swap and take ~30 s."))
    elif known:
        out.append(Check("Model co-residency", PASS, f"role models (~{total:.0f} GB) fit in {vram:.0f} GB VRAM"))
    return out + _tier_check(env)


def check_disk(root: Path) -> list[Check]:
    try:
        free = shutil.disk_usage(root).free / 1024 ** 3
    except OSError as e:
        return [Check("Disk space", WARN, f"could not read: {e}")]
    if free < 1:
        return [Check("Disk space", FAIL, f"{free:.1f} GB free", "Free up space; models and logs need room.")]
    if free < 20:
        return [Check("Disk space", WARN, f"{free:.0f} GB free", "Models are large (gpt-oss:20b ~13 GB). Free some space before pulling.")]
    return [Check("Disk space", PASS, f"{free:.0f} GB free")]


def check_logs(root: Path, env: dict[str, str]) -> list[Check]:
    """Log directory writable, hub.log size, and the conversation DB readable."""
    import sqlite3
    out: list[Check] = []
    from hub import logs
    saved = os.environ.get("IRIS_LOG_DIR")
    if env.get("IRIS_LOG_DIR") and not saved:
        os.environ["IRIS_LOG_DIR"] = env["IRIS_LOG_DIR"]
    try:
        directory, path = logs.log_dir(), logs.log_path()
    finally:
        if saved is None:
            os.environ.pop("IRIS_LOG_DIR", None)
    try:
        directory.mkdir(parents=True, exist_ok=True)
        probe = directory / ".doctor-write-test"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink()
        out.append(Check("Log directory", PASS, f"writable: {directory}"))
    except OSError as e:
        out.append(Check("Log directory", WARN, f"not writable ({directory}): {e}",
                         "Set IRIS_LOG_DIR in hub/.env to a folder you can write to; the hub logs to console only until then."))
    try:
        if path.exists():
            mb = path.stat().st_size / 1024 ** 2
            out.append(Check("hub.log", PASS if mb < 5 else WARN, f"{mb:.1f} MB at {path}",
                             "" if mb < 5 else "Rotation keeps this at 5 MB x 3 files; if it is larger the hub is not the writer."))
        else:
            out.append(Check("hub.log", INFO, f"not created yet ({path}); appears on first hub start"))
    except OSError as e:
        out.append(Check("hub.log", WARN, f"cannot stat {path}: {e}"))
    db_name = env.get("DB_PATH") or "iris.db"
    db = root / "hub" / db_name
    if not db.is_file():
        out.append(Check("Conversation DB", INFO, f"{db} does not exist yet; created on first hub start"))
        return out
    try:
        conn = sqlite3.connect(f"{db.resolve().as_uri()}?mode=ro", uri=True, timeout=3)
        try:
            have = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            counts = {t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
                      for t in ("sessions", "turns", "activity", "facts") if t in have}
        finally:
            conn.close()
        if not counts:
            out.append(Check("Conversation DB", INFO, f"{db.name} has no tables yet; the hub creates them on first start"))
            return out
        out.append(Check("Conversation DB", PASS, f"{db.name}: " + ", ".join(f"{v} {k}" for k, v in counts.items())))
    except sqlite3.Error as e:
        out.append(Check("Conversation DB", WARN, f"cannot read {db}: {e}",
                         "Is another program holding it, or is the file damaged? `python -m hub log --sessions --db PATH` shows what can be read."))
    return out


def _is_local_url(url: str) -> bool:
    return bool(re.match(r"^(wss?|https?)://(localhost|127\.0\.0\.1|\[::1\])([:/]|$)", url or "", re.I))


_NO_SIGNIN_HINT = ("Run: python scripts/setup.py (shared token), or pair this device: "
                   "python clients/laptop/main.py --pair")


def _local_owner_available() -> bool:
    """True if this machine has the hub's local-owner proof file. Only existence/size is checked, never the contents."""
    try:
        from hub import api_auth, paths  # noqa: PLC0415
        return api_auth.local_owner_enabled() and paths.local_owner_file().stat().st_size >= 32
    except Exception:  # noqa: BLE001 - doctor must never crash on a missing proof
        return False


def _auth_path(root: Path, env: dict[str, str], data: dict, url: str) -> str | None:
    """Plain-words description of how this app signs in without a matching hub_token, or None if no usable way."""
    if str(data.get("auth") or "").lower() == "oauth":
        return "signs in with a paired device (OAuth)"
    if _is_local_url(url) and _local_owner_available():
        return "signs in automatically as the owner of this machine"
    if url.startswith(("ws", "http")) and _has_oauth_credential(root, url):
        return "signs in with a saved paired-device credential"
    return None


def check_configs(root: Path, env: dict[str, str]) -> list[Check]:
    hub_token = env.get("IRIS_TOKEN", "").strip()
    specs = [
        ("clients/laptop/config.json", root / "clients" / "laptop" / "config.json", "hub_url"),
        ("clients/hub-dashboard/config.json", root / "clients" / "hub-dashboard" / "config.json", "hub_ws"),
        ("voice/config.json", root / "voice" / "config.json", "hub_url"),
    ]
    out = []
    for label, path, url_key in specs:
        if not (path.parent).is_dir():
            continue
        # an installed hub ships a few files under clients/laptop: with no config and no template it is not a client
        if label.startswith("clients/laptop/") and not (path.is_file() or path.with_name("config.json.template").is_file()):
            continue
        data = read_json(path)
        if not path.is_file():
            if label.startswith("voice/"):
                out.append(Check(label, INFO, "not set up: only needed for the hands-free voice mode, IRIS works without it",
                                 "Only if you want voice: copy voice/config.json.template to voice/config.json, "
                                 "or run: python scripts/setup.py"))
            else:
                out.append(Check(label, WARN, "missing", "Run: python scripts/setup.py"))
            continue
        if not isinstance(data, dict):
            out.append(Check(label, FAIL, "not valid JSON", "Fix the file or re-run: python scripts/setup.py --force"))
            continue
        tok = str(data.get("hub_token") or "").strip()
        url = str(data.get(url_key) or "")
        if url and not _WS_URL.match(url) and url_key != "hub_http" and not url.startswith("http"):
            out.append(Check(label, FAIL, f"{url_key} {url!r} is not a ws:// URL", "Use e.g. ws://localhost:7865/ws"))
        elif hub_token and tok != hub_token and not tok and (via := _auth_path(root, env, data, url)):
            out.append(Check(label, PASS, f"no shared token needed: {via}"))
        elif not hub_token and not tok and (via := _auth_path(root, env, data, url)):
            out.append(Check(label, PASS, f"no shared token needed: {via}"))
        elif hub_token and tok != hub_token:
            why = "empty" if not tok else "does not match IRIS_TOKEN in hub/.env"
            out.append(Check(label, FAIL, f"hub_token {why}: the app would be rejected (4401)", _NO_SIGNIN_HINT if not tok else "Run: python scripts/setup.py"))
        elif not tok and not hub_token:
            out.append(Check(label, FAIL, "no sign-in method: no token, not set to OAuth, and no paired device found", _NO_SIGNIN_HINT))
        elif not hub_token and tok and _is_local_url(url):
            out.append(Check(label, WARN, "hub_token set but hub/.env has no IRIS_TOKEN (cannot compare)", "Run: python scripts/setup.py"))
        else:
            where = "this machine" if _is_local_url(url) else url
            out.append(Check(label, PASS, f"present, token matches, hub at {where}"))
    return out


def check_tailscale() -> list[Check]:
    exe = _tailscale_exe()
    if not exe:
        return [Check("Tailscale", INFO, "not installed (optional; only needed to use IRIS from other devices)",
                      "Install from tailscale.com, then see README 'Multi-device'.")]
    ip = (_run([exe, "ip", "-4"]) or "").strip().splitlines()
    if ip:
        return [Check("Tailscale", PASS, f"connected, this machine is {ip[0]}",
                      f"Remote devices: python scripts/setup.py --hub-url ws://{ip[0]}:7865/ws --token <hub token>")]
    return [Check("Tailscale", INFO, "installed but not connected", "Sign in via the Tailscale tray icon.")]


def check_remote_access(env: dict[str, str]) -> list[Check]:
    """R4-01: what the hub listens on. A bind outside loopback + Tailscale is a FAIL (HUB_HOST is the expert override)."""
    from hub import net_bind
    wanted = net_bind.compute_bind_set({**os.environ, **env})
    bound = sorted(net_bind.bound_hosts())
    shown = ", ".join(bound or wanted["addrs"])
    if wanted["host_override"] and set(wanted["addrs"]) & net_bind.FORBIDDEN:
        return [Check("Tailscale remote access", WARN, "HUB_HOST makes the hub listen on every network interface: "
                      "anyone on your network can reach it",
                      "Remove it: python scripts/set_env.py --unset HUB_HOST, then restart the hub")]
    if wanted["host_override"]:
        return [Check("Tailscale remote access", INFO, f"HUB_HOST override in use, listening on {shown}",
                      "Remove HUB_HOST to use the 'Let my other devices reach IRIS' switch instead.")]
    if wanted["mode"] == "tailscale" and len(wanted["addrs"]) > 1:
        return [Check("Tailscale remote access", PASS, f"on, listening on {shown}")]
    if wanted["mode"] == "tailscale":
        return [Check("Tailscale remote access", WARN, "on, but Tailscale is not connected yet: this PC only for now",
                      "Open Tailscale from the icon near the clock and sign in; IRIS picks it up by itself.")]
    return [Check("Tailscale remote access", INFO, "off: only this PC can reach IRIS",
                  "Settings > Devices > 'Let my other devices reach IRIS' turns it on.")]


def check_google(root: Path, env: dict[str, str]) -> list[Check]:
    try:
        if env.get("IRIS_GOOGLE_DIR"):
            os.environ.setdefault("IRIS_GOOGLE_DIR", env["IRIS_GOOGLE_DIR"])
        from hub.integrations.google import GoogleClient  # imported lazily: needs optional libs
        client = GoogleClient()
        configured = bool(client.is_configured())
        authorized = bool(client.is_authorized()) if configured else False
    except Exception as e:  # noqa: BLE001
        return [Check("Google", INFO, f"integration unavailable ({type(e).__name__})", "Optional. See hub/integrations/README.md")]
    if not configured:
        return [Check("Google", INFO, "not set up (optional: calendar and email)", "See hub/integrations/README.md")]
    if not authorized:
        return [Check("Google", WARN, "credentials found but not signed in (or the weekly test token expired)",
                      "Run: python scripts/google_auth.py")]
    return [Check("Google", PASS, "connected (read-only calendar and email)")]


def check_connectors(root: Path, env: dict[str, str]) -> list[Check]:
    """Connector framework: secret-store backend, leftover plaintext credentials, egress / local-only mode,
    and which connectors are installed. Never reads a secret value."""
    out: list[Check] = []
    try:
        from hub.connectors import egress, secrets
        from hub.connectors.registry import Registry
    except Exception as e:  # noqa: BLE001
        return [Check("Connectors", INFO, f"framework unavailable ({type(e).__name__})", "")]
    try:
        backend = secrets.backend().name
    except Exception as e:  # noqa: BLE001
        backend = f"unavailable ({type(e).__name__})"
    if backend == "file-0600":
        out.append(Check("Connector secrets", WARN, "stored in a 0600 file (no OS keyring available)",
                         "Install 'keyring' with a working backend, or run on Windows for Credential Manager"))
    else:
        out.append(Check("Connector secrets", PASS, f"stored via {backend}"))
    legacy = root / "hub" / "google" / "token.json"
    try:
        if legacy.is_file() and '"migrated_to_secret_store"' not in legacy.read_text(encoding="utf-8"):
            out.append(Check("Plaintext Google token", WARN, "hub/google/token.json still holds a plaintext token",
                             "Restart the hub: it moves the token into the secret store automatically"))
    except OSError:
        pass
    reg = Registry()
    reg.discover()
    ids = ", ".join(c.manifest.name for c in reg.all()) or "none installed"
    out.append(Check("Connectors installed", INFO, ids))
    eg = egress.effective_egress([c.manifest for c in reg.all()])
    if eg["local_only"]:
        out.append(Check("Data egress", PASS, "LOCAL-ONLY mode: no cloud connectors, no web tools"))
    else:
        out.append(Check("Data egress", INFO, "can reach: web tools (" + ", ".join(eg["web_tools"]) + ")"
                         + ("; cloud connectors: " + ", ".join(eg["cloud_connectors"]) if eg["cloud_connectors"] else "")))
    if not eg["connectors_enabled"]:
        out.append(Check("Connector kill switch", WARN, "connectors are switched off",
                         "Settings > Connectors, or unset IRIS_CONNECTORS=0"))
    return out


def check_mcp(root: Path, env: dict[str, str]) -> list[Check]:
    """MCP bridge: configured servers, whether their launchers/secrets exist, and
    (when the hub is up) which are actually connected."""
    import shutil
    path = root / "hub" / "mcp.json"
    if not path.is_file():
        return [Check("MCP servers", INFO, "none configured (optional: connect any MCP server)",
                      "Copy hub/mcp.json.example to hub/mcp.json. See docs/MCP.md")]
    if importlib.util.find_spec("mcp") is None:
        return [Check("MCP servers", FAIL, "hub/mcp.json exists but the 'mcp' package is not installed",
                      "Run: python -m pip install -r hub/requirements.txt")]
    try:
        from hub.mcp import config as mcp_config
        servers = mcp_config.load(path)
    except Exception as e:  # noqa: BLE001
        return [Check("MCP servers", WARN, f"could not read hub/mcp.json ({type(e).__name__}: {e})", "Fix the JSON syntax")]
    if not servers:
        return [Check("MCP servers", WARN, "hub/mcp.json has no usable 'servers' object",
                      'Expected {"servers": {"name": {"command": ...}}}. See hub/mcp.json.example')]
    live: dict[str, dict] = {}
    token = env.get("IRIS_TOKEN", "").strip()
    port = int(env.get("HUB_PORT") or _default_port(env))
    try:
        req = urllib.request.Request(f"http://127.0.0.1:{port}/api/mcp",
                                     headers={"Accept": "application/json",
                                              **({"Authorization": f"Bearer {token}"} if token else {})})
        with urllib.request.urlopen(req, timeout=2) as r:  # noqa: S310 - loopback only
            data = json.loads(r.read().decode("utf-8") or "null")
        live = {s["name"]: s for s in (data or {}).get("servers", [])}
    except (OSError, ValueError, KeyError, TypeError):
        pass  # hub not running (or no access): static checks only
    out: list[Check] = []
    connected = failed = 0
    for name, cfg in servers.items():
        label = f"MCP {name}"
        if cfg.error:
            out.append(Check(label, FAIL, f"invalid config: {cfg.error}", "Fix hub/mcp.json (see hub/mcp.json.example)"))
            failed += 1
            continue
        if not cfg.enabled:
            out.append(Check(label, INFO, "disabled"))
            continue
        problem, hint = "", ""
        if cfg.command and shutil.which(cfg.command) is None and not os.path.isabs(cfg.command):
            problem = f"command '{cfg.command}' not found on PATH"
            hint = {"npx": "Install Node.js (nodejs.org); npx ships with it", "node": "Install Node.js (nodejs.org)",
                    "uvx": "Install uv: python -m pip install uv", "uv": "Install uv: python -m pip install uv"
                    }.get(cfg.command, f"Install {cfg.command} or use its full path")
        else:
            refs = set()
            for v in [*cfg.env.values(), *cfg.headers.values(), *cfg.args]:
                refs.update(mcp_config._ENV_REF.findall(v))
            missing = sorted(r for r in refs if not (os.environ.get(r) or env.get(r)))
            if missing:
                problem = "environment variable(s) not set: " + ", ".join(missing)
                hint = "Set them in the environment the hub runs in (secrets are never stored in mcp.json)"
        state = live.get(name)
        if problem:
            failed += 1
            out.append(Check(label, FAIL, problem, hint))
        elif state and state.get("status") == "connected":
            connected += 1
            out.append(Check(label, PASS, f"connected, {state.get('tool_count', 0)} tool(s)"))
        elif state and state.get("status") == "failed":
            failed += 1
            out.append(Check(label, FAIL, f"failed to connect: {state.get('last_error') or 'unknown'}",
                             "Check the command runs by hand; see hub.log (iris.mcp); retry from Settings > Integrations"))
        elif state:
            out.append(Check(label, INFO, f"status: {state.get('status')}"))
        else:
            out.append(Check(label, PASS, "configured (launcher found); hub not running, so not probed"))
    out.insert(0, Check("MCP servers", WARN if failed else PASS,
                        f"{len(servers)} configured"
                        + (f", {connected} connected" if live else "") + (f", {failed} failing" if failed else "")))
    return out


def check_voice(root: Path) -> list[Check]:
    out = []
    models = root / "voice" / "models"
    need = ["kokoro-v1.0.onnx", "voices-v1.0.bin"]
    missing = [n for n in need if not (models / n).is_file()]
    if missing:
        out.append(Check("Voice models", WARN, "missing in voice/models: " + ", ".join(missing),
                         "Optional (spoken replies). Download from github.com/thewh1teagle/kokoro-onnx/releases"))
    else:
        out.append(Check("Voice models", PASS, "Kokoro TTS files present"))
    wake = models / "iris.onnx"
    if wake.is_file():
        out.append(Check("Wake word model", PASS, f"voice/models/iris.onnx present ({wake.stat().st_size // 1024} KB)"))
    else:
        out.append(Check("Wake word model", WARN, "voice/models/iris.onnx missing - voice mode will not start (no fallback model)",
                         "Copy your trained iris.onnx into voice/models/ or run: python voice/training/train_iris.py (see docs/voice/wakeword.md)"))
    libs = {"kokoro_onnx": "speech (TTS)", "moonshine": "transcription (ASR)", "openwakeword": "wake word",
            "sounddevice": "audio I/O"}
    absent = []
    for mod, what in libs.items():
        try:
            found = importlib.util.find_spec(mod) is not None
        except (ImportError, ValueError):
            found = False
        if not found:
            absent.append(f"{mod} ({what})")
    if absent:
        out.append(Check("Voice libraries", WARN, "not installed: " + ", ".join(absent),
                         "Optional. Run: python -m pip install -r voice/requirements.txt, then: python -m pip install --no-deps -r voice/requirements-moonshine.txt"))
    else:
        out.append(Check("Voice libraries", PASS, "TTS, ASR and wake-word libraries importable"))
    return out


def check_git(root: Path) -> list[Check]:
    if not (root / ".git").exists():
        return []
    branch = (_run(["git", "-C", str(root), "rev-parse", "--abbrev-ref", "HEAD"]) or "").strip()
    dirty = (_run(["git", "-C", str(root), "status", "--porcelain"]) or "").strip()
    if not branch:
        return []
    state = f"{len([line for line in dirty.splitlines() if line])} changed file(s)" if dirty else "clean"
    return [Check("Git", INFO, f"branch {branch}, working tree {state}")]


def check_confirmations(root: Path, env: dict[str, str]) -> list[Check]:
    """How often IRIS asked for confirmation in the last 24 h (read-only DB access)."""
    db = root / "hub" / (env.get("DB_PATH") or "iris.db")
    if not db.is_file():
        return [Check("confirmations", INFO, "no hub database yet")]
    try:
        from hub.agent import confirm_stats
        detail, hint = confirm_stats.doctor_summary(db)
    except Exception as e:  # noqa: BLE001 - diagnostics must never crash the doctor
        if "no such table" in str(e):
            return [Check("confirmations", INFO, "no hub database yet")]
        return [Check("confirmations", INFO, f"could not read confirmation stats: {e}")]
    return [Check("confirmations", WARN if hint else INFO, detail, hint)]


def check_ask_rate(root: Path, env: dict[str, str]) -> list[Check]:
    """Human-voice: how often IRIS ended a reply with a question in the last 24 h (counts only; read-only)."""
    db = root / "hub" / (env.get("DB_PATH") or "iris.db")
    if not db.is_file():
        return []
    try:
        from hub.agent import ask_stats
        return [Check("chattiness", INFO, ask_stats.doctor_line(db))]
    except Exception as e:  # noqa: BLE001 - diagnostics must never crash the doctor
        if "no such table" in str(e):
            return []
        return [Check("chattiness", INFO, f"could not read ask stats: {type(e).__name__}")]


def check_semantic_memory() -> list[Check]:
    """ME-01: is a local embedding model available (files + packages only; no model load, no database access)."""
    try:
        from hub import semantic
        word, detail = semantic.doctor_line()
    except Exception as e:  # noqa: BLE001 - diagnostics must never crash the doctor
        return [Check("semantic memory", INFO, f"could not check: {e}")]
    return [Check("semantic memory", PASS if word == "ok" else INFO, detail)]


def check_personal_model(root: Path, env: dict[str, str]) -> list[Check]:
    """PM-11: personal-model status on one line: switches, counts, last learned, caps. Read-only; never any content."""
    db = root / "hub" / (env.get("DB_PATH") or "iris.db")
    if not db.is_file():
        return [Check("personal model", INFO, "no hub database yet")]
    try:
        from hub import personal_status as status
        return [Check("personal model", INFO, status.summary_line(status.read_status(db)))]
    except Exception as e:  # noqa: BLE001 - diagnostics must never crash the doctor
        return [Check("personal model", INFO, f"could not check: {type(e).__name__}")]


# --- orchestration -------------------------------------------------------------

ROLE_FILE = ".iris-role"
_LOOPBACK_HOSTS = {"localhost", "127.0.0.1", "::1", "0.0.0.0", ""}


def _tailscale_exe() -> str | None:
    exe = shutil.which("tailscale")
    if not exe and os.name == "nt":
        cand = Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Tailscale" / "tailscale.exe"
        exe = str(cand) if cand.is_file() else None
    return exe


def local_addresses() -> set[str]:
    """Every address this machine answers to (interfaces, hostname, Tailscale)."""
    addrs: set[str] = set()
    try:
        import psutil  # optional
        for infos in psutil.net_if_addrs().values():
            addrs.update(i.address.split("%")[0] for i in infos if getattr(i, "address", None))
    except Exception:  # noqa: BLE001 - psutil missing or failing: fall back to sockets
        pass
    try:
        host = socket.gethostname()
        addrs.add(host.lower())
        addrs.update(i[4][0] for i in socket.getaddrinfo(host, None))
    except OSError:
        pass
    exe = _tailscale_exe()
    if exe:
        addrs.update((_run([exe, "ip", "-4"]) or "").split())
    return {a.lower() for a in addrs if a}


def hub_url_host_port(url: str) -> tuple[str, int]:
    from urllib.parse import urlparse
    try:
        u = urlparse(url)
        return (u.hostname or "").lower(), u.port or 7865
    except ValueError:
        return "", 7865


def read_role_marker(root: Path) -> str | None:
    try:
        text = (root / ROLE_FILE).read_text(encoding="utf-8").strip().lower()
    except OSError:
        return None
    return text if text in ("client", "hub") else None


def client_hub_url(root: Path) -> str:
    data = read_json(root / "clients" / "laptop" / "config.json")
    return str(data.get("hub_url") or "") if isinstance(data, dict) else ""


def detect_role(root: Path, forced: str | None = None) -> tuple[str, str]:
    """('client'|'hub', why). Forced flag > marker file > client config host."""
    if forced in ("client", "hub"):
        return forced, f"--role {forced}"
    marker = read_role_marker(root)
    if marker:
        return marker, f"{ROLE_FILE} says {marker}"
    host, _port = hub_url_host_port(client_hub_url(root))
    if host and host not in _LOOPBACK_HOSTS and host not in local_addresses():
        return "client", f"hub_url host {host} is another machine"
    return "hub", "default"


def remote_hub_url(root: Path) -> str | None:
    """The hub URL when this checkout talks to a hub on another machine."""
    url = client_hub_url(root)
    return url if url and detect_role(root)[0] == "client" else None


def check_production(env: dict[str, str], data_dir: Path | None = None) -> list[Check]:
    """Production-mode checks (IRIS_ENV=production): data location, bind address, token,
    backups, version. Only run when the hub is configured as an installed service."""
    from hub import backup, paths, version

    data_dir = data_dir or paths.data_dir(env)
    out = [Check("IRIS_ENV", PASS, f"{paths.env_name(env)}; data in {data_dir}")]
    # The production .env lives in the data dir, not hub/.env: it is what the hub really loads.
    envf = data_dir / ".env"
    if envf.is_file():
        env = dict(env)
        for line in envf.read_text(encoding="utf-8").splitlines():
            if "=" in line and not line.lstrip().startswith("#"):
                k, v = line.split("=", 1)
                env[k.strip()] = v.strip().strip("\"'")
    host = env.get("HUB_HOST", "127.0.0.1").strip()
    if host in ("0.0.0.0", "::", ""):
        out.append(Check("bind address", FAIL, f"HUB_HOST={host or '(empty)'} exposes the hub on every network",
                         "Set HUB_HOST to 127.0.0.1 or your Tailscale IP (tailscale ip -4)"))
    else:
        out.append(Check("bind address", PASS, host))
    token = env.get("IRIS_TOKEN", "").strip()
    if len(token) < MIN_TOKEN_CHARS:
        out.append(Check("production token", FAIL, "IRIS_TOKEN missing or too short",
                         "Start the hub once (it generates one in the data dir .env) or set IRIS_TOKEN"))
    else:
        out.append(Check("production token", PASS, f"set ({len(token)} characters)"))
    if envf.is_file():
        out.extend(_perm_check(envf))
    db = paths.db_path(env)
    backups = backup.list_backups(paths.backup_dir(env))
    if not db.is_file():
        out.append(Check("database", INFO, f"{db} does not exist yet (created on first start)"))
    elif not backups:
        out.append(Check("backups", WARN, "no backups yet", "Run: python -m hub backup  (also automatic daily)"))
    else:
        import time
        age_h = (time.time() - backups[-1].stat().st_mtime) / 3600
        status = PASS if age_h < 48 else WARN
        out.append(Check("backups", status, f"{len(backups)} kept, newest {age_h:.0f}h old",
                         "" if status == PASS else "Start the hub (daily backup) or run: python -m hub backup"))
    out.append(Check("hub version", INFO, version.get_version()))
    return out


# Staging isolation (ENV-06). Mirrors scripts/staging_autodeploy.FORBIDDEN_KEY_HINTS.
STAGING_FORBIDDEN_KEY_HINTS = ("TAVILY", "GOOGLE", "MS_", "MICROSOFT", "GITHUB", "OPENAI", "ANTHROPIC", "REFRESH")
REAL_SECRET_PREFIXES = ("tvly-", "gocspx-", "ghp_", "github_pat_", "sk-", "aiza", "xoxb-", "ya29.")
PROD_PORT, REAL_OLLAMA_PORT = 7865, 11434


def _same_path(a: str, b: Path) -> bool:
    try:
        return Path(a).resolve() == b.resolve()
    except (OSError, ValueError):
        return False


def check_staging_isolation(env: dict[str, str], data_dir: Path | None = None,
                            prod_env: dict[str, str] | None = None, prod_dir: Path | None = None) -> list[Check]:
    """FAIL when the staging data dir or env holds a production secret, a real-provider key, or points at prod's
    Ollama, port, database or secret store. ``prod_env`` (the parsed production .env) and ``prod_dir`` are
    injectable; by default the production .env is read once, read-only, and only compared by value (never printed)."""
    from hub import paths
    staging_dir = data_dir or paths.data_dir(env)
    if prod_dir is None:
        prod_dir = paths.default_home({**os.environ, "IRIS_ENV": "production"})
    merged = dict(env)
    envf = staging_dir / ".env"
    if envf.is_file():
        merged.update(parse_env_text(envf.read_text(encoding="utf-8")))
    problems: list[str] = []
    for k, v in merged.items():
        ku, vl = k.upper(), v.strip().lower()
        if any(h in ku for h in STAGING_FORBIDDEN_KEY_HINTS) and v.strip():
            problems.append(f"real-provider key {k} is set")
        elif any(vl.startswith(pfx) for pfx in REAL_SECRET_PREFIXES):
            problems.append(f"{k} holds a real-looking API key")
    if prod_env is None:
        pe = prod_dir / ".env"
        try:
            prod_env = parse_env_text(pe.read_text(encoding="utf-8")) if pe.is_file() else {}
        except OSError:
            prod_env = {}
    prod_secrets = {v.strip() for k, v in prod_env.items() if len(v.strip()) >= 8
                    and any(t in k.upper() for t in ("TOKEN", "KEY", "SECRET", "PASSWORD"))}
    for k, v in merged.items():
        if v.strip() in prod_secrets:
            problems.append(f"{k} equals a production secret")
    base = merged.get("OLLAMA_BASE_URL", "")
    if re.search(rf":{REAL_OLLAMA_PORT}(?!\d)", base):
        problems.append("OLLAMA_BASE_URL points at prod's Ollama (:11434)")
    if merged.get("HUB_PORT", "").strip() == str(PROD_PORT):
        problems.append("HUB_PORT is prod's 7865")
    for key in ("IRIS_HOME", "IRIS_DB", "IRIS_DB_PATH", "IRIS_SECRETS_DIR"):
        val = merged.get(key, "").strip()
        if val and (_same_path(val, prod_dir) or prod_dir.resolve() in Path(val).resolve().parents):
            problems.append(f"{key} points inside prod's data dir")
    if staging_dir.resolve() == prod_dir.resolve():
        problems.append("staging data dir IS prod's data dir")
    for pat in ("client_secret*.json", "*.sec", "token*.json"):  # credentials that must not sit in staging data
        for f in staging_dir.rglob(pat) if staging_dir.is_dir() else []:
            problems.append(f"credential file {f.name} in the staging data dir")
            break
    if problems:
        return [Check("staging isolation", FAIL, "; ".join(dict.fromkeys(problems)),
                      "Delete the staging .env (the poller regenerates it) and remove credential files from the staging data dir")]
    return [Check("staging isolation", PASS, "no prod secrets, no real keys, nothing points at prod")]


def run_checks(root: Path | None = None, env: dict[str, str] | None = None, role: str | None = None,
               hub_optional: bool = False) -> list[Check]:
    root = root or default_root()
    # check_token needs to know what really comes from the shell: load_env merges the env file into its result
    shell_env = dict(os.environ) if env is None else env
    env = load_env(root) if env is None else env
    detected, why = detect_role(root, role)
    if detected == "client":
        return client_checks(root, why, hub_optional=hub_optional)
    results: list[Check] = []
    results += check_python()
    results += check_python_deps()
    from hub import paths as _paths
    if not _paths.is_production(env):  # Node runs the source checkout's launcher; an installed hub never needs it
        results += check_node(root)
    results += check_token(root, shell_env)
    results += check_oauth(root, env)
    results += check_port(env)
    oll, _installed = check_ollama(root, env)
    results += oll
    if _installed is not None:
        results += check_ollama_health(env, live=True)
        results += check_resident_ctx(env)
    results += check_gpu(root, env)
    results += check_disk(root)
    results += check_logs(root, env)
    results += check_configs(root, env)
    results += check_tailscale()
    results += check_remote_access(env)
    results += check_google(root, env)
    results += check_voice(root)
    results += check_mcp(root, env)
    results += check_connectors(root, env)
    results += check_git(root)
    results += check_confirmations(root, env)
    results += check_ask_rate(root, env)
    results += check_semantic_memory()
    results += check_personal_model(root, env)
    if _paths.is_production(env):
        results += check_production(env)
    if _paths.is_staging(env):
        results += check_staging_isolation(env)
    return results


# --- client-only mode ---------------------------------------------------------

def _http_base(host: str, port: int) -> str:
    return f"http://[{host}]:{port}" if ":" in host else f"http://{host}:{port}"


def check_hub_reachable(host: str, port: int, hub_optional: bool = False) -> tuple[Check, bool]:
    base = _http_base(host, port)
    try:
        st = _http_json(f"{base}/status", timeout=3.0)
    except (OSError, ValueError) as e:
        status = WARN if hub_optional else FAIL
        return Check("Hub reachable", status, f"cannot reach {base} ({type(e).__name__})",
                     "Is the hub running on the desktop? (npm run hub). Is Tailscale connected on both machines? "
                     "Did you set HUB_HOST in hub/.env to the desktop's Tailscale IP? "
                     f"Is Windows Firewall allowing TCP {port}?"), False
    bits = []
    if isinstance(st, dict):
        if st.get("model"):
            bits.append(f"model {st['model']}")
        roles = st.get("roles")
        if isinstance(roles, dict) and roles:
            bits.append("roles " + ", ".join(f"{k}={v}" for k, v in roles.items()))
        bits.append(f"{st.get('connected_clients', 0)} client(s) connected")
    return Check("Hub reachable", PASS, f"{base} is up" + (" (" + "; ".join(bits) + ")" if bits else "")), True


def check_token_accepted(host: str, port: int, token: str) -> Check:
    if not token:
        return Check("Token accepted", FAIL, "no hub_token in clients/laptop/config.json",
                     "Re-run setup with the hub's token: python scripts/setup.py --client-only --token <IRIS_TOKEN> --hub-url ws://<desktop-ip>:7865/ws")
    req = urllib.request.Request(f"{_http_base(host, port)}/api/devices",
                                 headers={"Accept": "application/json", "Authorization": f"Bearer {token}"})
    try:
        with urllib.request.urlopen(req, timeout=3.0) as r:  # noqa: S310
            code = r.status
    except urllib.error.HTTPError as e:
        code = e.code
    except (OSError, ValueError) as e:
        return Check("Token accepted", WARN, f"could not verify ({type(e).__name__})", "Check the hub is reachable first.")
    if code == 200:
        return Check("Token accepted", PASS, "the hub accepted this machine's token")
    if code in (401, 403):
        return Check("Token accepted", FAIL, f"the hub rejected the token (HTTP {code})",
                     "Token mismatch: re-run setup with the hub's token "
                     "(python scripts/setup.py --client-only --token <IRIS_TOKEN from the desktop's hub/.env> --hub-url ws://<desktop-ip>:7865/ws). "
                     "Also check the hub has IRIS_TOKEN set and listens beyond loopback.")
    return Check("Token accepted", WARN, f"unexpected HTTP {code} from /api/devices", "Is the hub up to date?")


def _oauth_mode(data: dict | None) -> bool:
    d = data or {}
    return not str(d.get("hub_token") or "").strip() and d.get("auth") == "oauth"


def _has_oauth_credential(root: Path, hub_url: str) -> bool:
    """True if a refresh token for this hub is saved (OS keyring / ~/.iris file / Electron userData)."""
    host = urllib.parse.urlsplit(hub_url).netloc
    laptop = str(root / "clients" / "laptop")
    added = laptop not in sys.path
    if added:
        sys.path.insert(0, laptop)
    try:
        import oauth_client  # noqa: PLC0415
        for kind in ("agent", "client"):
            if oauth_client.CredentialStore(hub_url, kind).load():
                return True
    except Exception:  # noqa: BLE001 - a broken keyring must not break the doctor
        pass
    finally:
        if added and laptop in sys.path:
            sys.path.remove(laptop)
    safe = re.sub(r"[^A-Za-z0-9.-]", "_", host)
    base = os.environ.get("APPDATA") or str(Path.home() / ".config")
    try:
        return any(Path(base).glob(f"*/oauth-{safe}.bin"))
    except OSError:
        return False


def check_oauth_support(host: str, port: int) -> Check:
    """Probe /oauth/device_authorization with a GET (no body, no secrets): 405 = route exists, 404 = old hub."""
    req = urllib.request.Request(f"{_http_base(host, port)}/oauth/device_authorization", method="GET")
    try:
        with urllib.request.urlopen(req, timeout=3.0) as r:  # noqa: S310
            code = r.status
    except urllib.error.HTTPError as e:
        code = e.code
    except (OSError, ValueError) as e:
        return Check("Hub OAuth support", WARN, f"could not probe ({type(e).__name__})", "Check the hub is reachable first.")
    if code == 404:
        return Check("Hub OAuth support", WARN, "this hub has no /oauth routes (older build)",
                     "Update/restart the hub: git checkout feat/iris-autonomy && npm run hub, then re-run setup.")
    return Check("Hub OAuth support", PASS, "the hub serves the OAuth device flow")


def check_oauth_credential(root: Path, hub_url: str) -> Check:
    if _has_oauth_credential(root, hub_url):
        return Check("Token accepted", PASS, "OAuth mode: this device is paired (refresh token saved)")
    return Check("Token accepted", INFO, "OAuth mode: not paired yet; the first IRIS start shows a code to approve on the hub",
                 "Pair now with a code: python clients/laptop/main.py --pair  (get the code in the hub's Settings > Devices & access > Pair a device), or: python clients/laptop/agent.py --oauth")


def check_client_config(root: Path) -> list[Check]:
    path = root / "clients" / "laptop" / "config.json"
    if not path.is_file():
        return [Check("clients/laptop/config.json", FAIL, "missing",
                      "Run: python scripts/setup.py --client-only --token <IRIS_TOKEN> --hub-url ws://<desktop-ip>:7865/ws")]
    data = read_json(path)
    if not isinstance(data, dict):
        return [Check("clients/laptop/config.json", FAIL, "not valid JSON", "Re-run setup with --force or fix the file.")]
    url = str(data.get("hub_url") or "")
    if not _WS_URL.match(url):
        return [Check("clients/laptop/config.json", FAIL, f"hub_url {url!r} is not a ws:// URL", "Use e.g. ws://100.x.y.z:7865/ws")]
    out = [Check("clients/laptop/config.json", PASS, f"present, hub at {url}")]
    name = str(data.get("device_name") or "").strip()
    if not name:
        out.append(Check("Device agent config", WARN, "device_name not set (the hostname will be used)",
                         "Re-run setup with --device-name laptop so other devices can target this one."))
    else:
        sensor = "on" if data.get("context_sensor", True) else "off"
        out.append(Check("Device agent config", PASS, f"device_name {name!r}, context sensor {sensor}"))
    dash = root / "clients" / "hub-dashboard" / "config.json"
    if dash.is_file():
        ok = isinstance(read_json(dash), dict)
        out.append(Check("clients/hub-dashboard/config.json", PASS if ok else FAIL, "present" if ok else "not valid JSON"))
    return out


def check_client_python() -> list[Check]:
    v = sys.version_info
    ver = f"{v.major}.{v.minor}.{v.micro}"
    if v < (3, 10):
        return [Check("Python", WARN, f"{ver} is old", "Install Python 3.11+ from python.org (on Windows use: py -3).")]
    return [Check("Python", INFO, f"{ver} (fine for the client and device agent)")]


def check_client_prereqs(root: Path) -> list[Check]:
    out = check_client_python()
    out += check_node(root)
    if importlib.util.find_spec("websockets") is None:
        out.append(Check("Python websockets", FAIL, "cannot import websockets (the device agent needs it)",
                         "Run: python -m pip install websockets   (Windows: py -m pip install websockets)"))
    else:
        out.append(Check("Python websockets", PASS, "importable"))
    return out


def _optional(checks: list[Check]) -> list[Check]:
    """Voice is optional on a client: never worse than INFO."""
    return [Check(c.name, INFO if c.status == WARN else c.status, c.detail, c.hint) for c in checks]


def client_checks(root: Path, why: str = "", hub_optional: bool = False) -> list[Check]:
    """Client-only device: the hub, Ollama and models live on another machine."""
    results = [Check("Role", INFO, "client-only device" + (f" ({why})" if why else "") +
                     "; the hub, Ollama and models are checked on the desktop, not here")]
    results += check_client_prereqs(root)
    results += check_client_config(root)
    data = read_json(root / "clients" / "laptop" / "config.json")
    host, port = hub_url_host_port(client_hub_url(root))
    if host:
        reach, up = check_hub_reachable(host, port, hub_optional)
        results.append(reach)
        if up and _oauth_mode(data):
            results.append(check_oauth_support(host, port))
            results.append(check_oauth_credential(root, client_hub_url(root)))
        elif up:
            results.append(check_token_accepted(host, port, str((data or {}).get("hub_token") or "").strip()))
        elif _oauth_mode(data):
            results.append(check_oauth_credential(root, client_hub_url(root)))
        else:
            results.append(Check("Token accepted", INFO, "not checked (hub not reachable)"))
    results += check_tailscale()
    results += _optional(check_voice(root))
    results += check_git(root)
    return results


def summarize(results: list[Check]) -> dict:
    counts = {s: sum(1 for r in results if r.status == s) for s in (PASS, WARN, FAIL, INFO)}
    return {"pass": counts[PASS], "warn": counts[WARN], "fail": counts[FAIL], "info": counts[INFO],
            "ok": counts[FAIL] == 0}


def to_json(results: list[Check]) -> dict:
    return {"summary": summarize(results), "checks": [asdict(r) for r in results]}


def _color(enabled: bool):
    codes = {PASS: "32", WARN: "33", FAIL: "31", INFO: "36"}

    def paint(status: str, text: str) -> str:
        return f"\x1b[{codes[status]}m{text}\x1b[0m" if enabled else text
    return paint


def render(results: list[Check], color: bool) -> str:
    paint = _color(color)
    lines = []
    for r in results:
        tag = f"[{r.status}]".ljust(6)
        lines.append(f"{paint(r.status, tag)} {r.name}: {r.detail}")
        if r.hint and r.status != PASS:
            lines.append(f"       fix: {r.hint}")
    s = summarize(results)
    verdict = "Ready." if s["ok"] and not s["warn"] else ("Usable; review the warnings." if s["ok"] else "Fix the FAIL items above, then re-run.")
    lines.append("")
    lines.append(f"{s['pass']} passed, {s['warn']} warning(s), {s['fail']} failed. {verdict}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m hub doctor", description="Diagnose the IRIS install.")
    ap.add_argument("--json", action="store_true", help="machine-readable output")
    ap.add_argument("--no-color", action="store_true")
    ap.add_argument("--role", choices=("client", "hub"), help="force the machine role (default: auto-detect)")
    ap.add_argument("--hub-optional", action="store_true",
                    help="client mode: an unreachable hub is a warning, not a failure (used by setup)")
    args = ap.parse_args(argv)
    results = run_checks(role=args.role, hub_optional=args.hub_optional)
    if args.json:
        sys.stdout.write(json.dumps(to_json(results), indent=2) + "\n")
    else:
        if hasattr(sys.stdout, "reconfigure"):
            try:
                sys.stdout.reconfigure(errors="replace")
            except (ValueError, OSError):
                pass
        color = sys.stdout.isatty() and not args.no_color and not os.environ.get("NO_COLOR")
        if color and os.name == "nt":
            os.system("")  # constant empty command; only enables ANSI escape processing in the Windows console
        print(render(results, color))
    return 0 if summarize(results)["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
