#!/usr/bin/env python
"""One-command IRIS setup.

    python scripts/setup.py                 # hub machine: everything, with sensible defaults
    python scripts/setup.py --dry-run       # show what would change, touch nothing
    python scripts/setup.py --yes           # accept every prompt (including model downloads)
    python scripts/setup.py --hub-url ws://100.x.y.z:7865/ws --token <hub token> --device-name laptop
                                            # a remote device: configure the clients only

Safe to re-run: an existing valid token is kept (use --force to rotate it), and any file
that gets changed is first copied to ``<name>.bak-<timestamp>``.
Set IRIS_ROOT to operate on a different checkout (used by the tests).
"""
from __future__ import annotations

import argparse
import datetime as _dt
import json
import os
import re
import secrets
import socket
import shutil
import subprocess
import sys
from pathlib import Path
from urllib.parse import urlparse

ROOT = Path(os.environ.get("IRIS_ROOT") or Path(__file__).resolve().parent.parent).resolve()
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import pair  # noqa: E402 - sibling module (pairing file helpers)

MIN_TOKEN_CHARS = 32
APP_NODE = (22, 12)  # electron and vite need it; keep in step with scripts/ensure-deps.mjs MIN_NODE and hub/doctor.py
DEFAULT_HUB_URL = "ws://localhost:7865/ws"
# Approximate download sizes in GB (Ollama cannot report this before a pull).
APPROX_GB = {
    "qwen3:4b-instruct": 2.5, "qwen2.5:7b": 4.7, "qwen3:14b": 9.3, "gpt-oss:20b": 13.0,
    "gemma4:12b": 8.1, "llava:7b": 4.7, "llama3.1:8b": 4.9,
}


# --- console output (ASCII markers so cp1252 consoles never choke) -------------

class Out:
    def __init__(self) -> None:
        self.color = sys.stdout.isatty() and not os.environ.get("NO_COLOR")
        if self.color and os.name == "nt":
            os.system("")  # constant empty command; only enables ANSI processing in conhost
        if hasattr(sys.stdout, "reconfigure"):
            try:
                sys.stdout.reconfigure(errors="replace")
            except (ValueError, OSError):
                pass

    def _p(self, code: str, tag: str, msg: str) -> None:
        mark = f"\x1b[{code}m{tag}\x1b[0m" if self.color else tag
        print(f"{mark} {msg}")

    def step(self, msg: str) -> None:
        print(f"\n\x1b[1m{msg}\x1b[0m" if self.color else f"\n{msg}")

    def ok(self, msg: str) -> None: self._p("32", "[ok]  ", msg)
    def warn(self, msg: str) -> None: self._p("33", "[!!]  ", msg)
    def fail(self, msg: str) -> None: self._p("31", "[xx]  ", msg)
    def info(self, msg: str) -> None: self._p("36", "[..]  ", msg)
    def dry(self, msg: str) -> None: self._p("35", "[dry] ", msg)


out = Out()


class Ctx:
    """Run options plus every side effect, so --dry-run is honoured in one place."""

    def __init__(self, args: argparse.Namespace) -> None:
        self.args = args
        self.dry = args.dry_run
        self.stamp = _dt.datetime.now().strftime("%Y%m%d-%H%M%S")
        self.interactive = sys.stdin.isatty() and not args.yes

    def confirm(self, question: str, default: bool) -> bool:
        if self.args.yes:
            return True
        if not sys.stdin.isatty():
            return default
        suffix = "[Y/n]" if default else "[y/N]"
        try:
            ans = input(f"      {question} {suffix} ").strip().lower()
        except EOFError:
            return default
        return default if not ans else ans.startswith("y")

    def backup(self, path: Path) -> None:
        if not path.exists():
            return
        dest = path.with_name(f"{path.name}.bak-{self.stamp}")
        if self.dry:
            out.dry(f"back up {rel(path)} -> {dest.name}")
            return
        shutil.copy2(path, dest)
        secure_file(dest, self)
        out.info(f"backed up {rel(path)} -> {dest.name}")

    def write(self, path: Path, text: str, *, secret: bool = False) -> None:
        if self.dry:
            out.dry(f"write {rel(path)}")
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8", newline="\n")
        if secret:
            secure_file(path, self)


def rel(path: Path) -> str:
    try:
        return path.resolve().relative_to(ROOT).as_posix()
    except ValueError:
        return str(path)


# --- pure helpers (unit tested) -----------------------------------------------

def generate_token() -> str:
    return secrets.token_urlsafe(32)


def token_ok(tok: str | None) -> bool:
    return bool(tok) and len(tok.strip()) >= MIN_TOKEN_CHARS


def env_get(text: str, key: str) -> str | None:
    m = re.search(rf"^[ \t]*{re.escape(key)}[ \t]*=[ \t]*(.*?)[ \t]*$", text, re.M)
    if not m:
        return None
    return re.sub(r"^(['\"])(.*)\1$", r"\2", m.group(1))


def env_set(text: str, key: str, value: str) -> str:
    """Set KEY=value, replacing an active or commented-out line, else appending."""
    line = f"{key}={value}"
    active = re.compile(rf"^[ \t]*{re.escape(key)}[ \t]*=.*$", re.M)
    if active.search(text):
        return active.sub(lambda _m: line, text, count=1)
    commented = re.compile(rf"^[ \t]*#[ \t]*{re.escape(key)}[ \t]*=.*$", re.M)
    if commented.search(text):
        return commented.sub(lambda _m: line, text, count=1)
    return text + ("" if text.endswith("\n") or not text else "\n") + line + "\n"


WILDCARD_HOSTS = ("0.0.0.0", "::", "*")


def is_wildcard_host(value: str | None) -> bool:
    return (value or "").split(" #", 1)[0].strip().strip("'\"") in WILDCARD_HOSTS


def env_comment_out(text: str, key: str) -> str:
    return re.sub(rf"^(?=[ \t]*{re.escape(key)}[ \t]*=)", "# ", text, flags=re.M)


def fresh_env_text(template_text: str) -> str:
    """The template as a NEW hub env file: the hub never listens on every network interface unless the owner asks, and
    the legacy OLLAMA_MODEL key (hub/models.json decides) is not carried over."""
    text = template_text
    if is_wildcard_host(env_get(text, "HUB_HOST")):
        text = env_comment_out(text, "HUB_HOST")
    return env_comment_out(text, "OLLAMA_MODEL")


def is_local_url(url: str) -> bool:
    return (urlparse(url).hostname or "") in ("localhost", "127.0.0.1", "::1")


def normalize_ws_url(url: str) -> str:
    """Accept host, host:port, http(s) or ws(s) forms; return ws(s)://host:port/ws."""
    u = url.strip()
    if "://" not in u:
        u = "ws://" + u
    p = urlparse(u)
    scheme = {"http": "ws", "https": "wss"}.get(p.scheme, p.scheme)
    if scheme not in ("ws", "wss") or not p.hostname:
        raise ValueError(f"not a usable hub URL: {url!r} (expected e.g. ws://100.x.y.z:7865/ws)")
    host = f"[{p.hostname}]" if ":" in p.hostname else p.hostname
    port = p.port or 7865
    return f"{scheme}://{host}:{port}/ws"


def http_from_ws(ws_url: str) -> str:
    p = urlparse(ws_url)
    scheme = "https" if p.scheme == "wss" else "http"
    return f"{scheme}://{p.netloc}"


def version_tuple(text: str) -> tuple[int, ...]:
    m = re.search(r"(\d+(?:\.\d+)+)", text or "")
    return tuple(int(x) for x in m.group(1).split(".")) if m else ()


def role_models(models_json: dict) -> list[tuple[str, str, bool]]:
    """(model, role, is_primary) for each distinct model, primaries first."""
    seen: dict[str, tuple[str, bool]] = {}
    for role, names in (models_json.get("roles") or {}).items():
        for i, name in enumerate(names or []):
            if isinstance(name, str) and (name not in seen or (i == 0 and not seen[name][1])):
                seen[name] = (role, i == 0)
    items = [(m, r, p) for m, (r, p) in seen.items()]
    return sorted(items, key=lambda t: not t[2])


def norm_model(name: str) -> str:
    return name if ":" in name else f"{name}:latest"


# --- steps ----------------------------------------------------------------------

def secure_file(path: Path, ctx: Ctx) -> None:
    """Restrict a secret-bearing file to the current user."""
    if ctx.dry or not path.exists():
        return
    try:
        if os.name == "nt":
            user = os.environ.get("USERNAME") or ""
            if user:
                subprocess.run(["icacls", str(path), "/inheritance:r", "/grant:r", f"{user}:F"],
                               capture_output=True, check=True, timeout=15)
        else:
            os.chmod(path, 0o600)
    except (OSError, subprocess.SubprocessError) as e:
        out.warn(f"could not restrict permissions on {rel(path)}: {e}")


def run_capture(cmd: list[str], timeout: float = 10.0) -> str | None:
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, check=False)
    except (OSError, subprocess.SubprocessError):
        return None
    return ((p.stdout or "") + (p.stderr or "")).strip() if p.returncode == 0 else None


def check_tools(ctx: Ctx) -> bool:
    out.step("1/6  Checking tools")
    good = True
    v = sys.version_info
    if ctx.args.client_only and v >= (3, 10):
        out.ok(f"Python {v.major}.{v.minor}.{v.micro} (fine for a client-only device)")
    elif v < (3, 11):
        out.fail(f"Python {v.major}.{v.minor} is too old. Install Python 3.13 from python.org.")
        good = False
    elif v < (3, 13):
        out.warn(f"Python {v.major}.{v.minor}.{v.micro} (3.13 is recommended)")
    else:
        out.ok(f"Python {v.major}.{v.minor}.{v.micro}")
    node = shutil.which("node")
    nv = version_tuple(run_capture([node, "--version"]) or "") if node else ()
    if not node:
        out.fail("Node.js not found. Install Node 22.12 or newer from nodejs.org (the launcher and app need it).")
        good = False
    elif nv and nv[:2] < ((18, 0) if ctx.args.skip_npm else APP_NODE):
        out.fail(f"Node {'.'.join(map(str, nv))} is too old; the app needs Node 22.12 or newer (nodejs.org).")
        good = False
    else:
        out.ok(f"Node {'.'.join(map(str, nv)) or '?'}")
    if node and not shutil.which("npm"):
        out.fail("npm not found (it normally ships with Node).")
        good = False
    if ctx.args.client_only:
        out.info("client-only: skipping Ollama check (the hub does the thinking)")
    elif shutil.which("ollama"):
        out.ok("Ollama " + ".".join(map(str, version_tuple(run_capture(["ollama", "--version"]) or ""))))
    else:
        out.warn("Ollama not found. Install it from ollama.com - IRIS needs it for the language models.")
    return good


def ensure_python_deps(ctx: Ctx) -> None:
    out.step("2/6  Python packages")
    if ctx.args.client_only:
        req = ROOT / "clients" / "laptop" / "requirements.txt"
    else:
        req = ROOT / "hub" / "requirements.txt"
    probe = "import fastapi, uvicorn, httpx, dotenv, psutil" if not ctx.args.client_only else "import websockets"
    if subprocess.run([sys.executable, "-c", probe], capture_output=True, check=False).returncode == 0:
        out.ok("required packages already installed")
        return
    cmd = [sys.executable, "-m", "pip", "install", "-r", str(req)]
    if ctx.dry:
        out.dry("would run: " + " ".join(cmd))
        return
    if not req.is_file():
        out.warn(f"{rel(req)} not found; skipping")
        return
    if ctx.confirm(f"Install the packages in {rel(req)} now?", True):
        out.info("installing packages (this can take a minute)...")
        sys.stdout.flush()  # keep the line ahead of pip's own output
        if subprocess.run(cmd, check=False).returncode == 0:
            out.ok("packages installed")
        else:
            out.fail(f"pip failed. Run it yourself: {' '.join(cmd)}")
    else:
        out.warn(f"skipped. Run later: {' '.join(cmd)}")


def setup_hub_env(ctx: Ctx) -> str | None:
    """Create/refresh hub/.env and return the token that clients should use."""
    out.step("3/6  Shared secret (IRIS_TOKEN) and hub/.env")
    args = ctx.args
    env_path = ROOT / "hub" / ".env"
    template = ROOT / "hub" / ".env.template"

    if args.client_only:
        if args.oauth:
            out.ok("OAuth device pairing: no shared token is copied to this machine")
            return ""
        if args.token:
            if not token_ok(args.token):
                out.fail(f"--token must be at least {MIN_TOKEN_CHARS} characters (copy IRIS_TOKEN from the hub's hub/.env).")
                sys.exit(2)
            out.ok("using the token you supplied")
            return args.token.strip()
        out.fail("no pairing file or token found. On the hub machine run: python scripts/pair.py")
        out.info("then re-run this command here (or pass --token <IRIS_TOKEN> --hub-url ws://<hub-ip>:7865/ws, or --token-file PATH)")
        sys.exit(2)

    text = env_path.read_text(encoding="utf-8") if env_path.is_file() else None
    existing = env_get(text, "IRIS_TOKEN") if text is not None else None

    if args.token:
        if not token_ok(args.token):
            out.fail(f"--token must be at least {MIN_TOKEN_CHARS} characters.")
            sys.exit(2)
        token = args.token.strip()
        reason = "using the token you supplied"
    elif token_ok(existing) and not args.force:
        out.ok(f"hub/.env already has a valid token ({len(existing)} characters) - keeping it")
        secure_file(env_path, ctx)
        return existing.strip()
    else:
        token = generate_token()
        reason = ("rotating the token (--force)" if existing and token_ok(existing)
                  else "existing token is too short; replacing it" if existing
                  else "generated a new token")

    if text is None:
        if template.is_file():
            text = fresh_env_text(template.read_text(encoding="utf-8"))
            out.info("creating hub/.env from hub/.env.template")
        else:
            text = ""
            out.warn("hub/.env.template not found; creating a minimal hub/.env")
    else:
        ctx.backup(env_path)
    ctx.write(env_path, env_set(text, "IRIS_TOKEN", token), secret=True)
    out.ok(f"{reason}; {'would save' if ctx.dry else 'saved'} to hub/.env (never committed - it is gitignored)")
    return token


def oauth_pair_agent(ctx: Ctx) -> None:
    """Run the device flow once for this machine's agent so it is approved before the first launch.
    The app (Electron) and CLI pair themselves on first start; nothing secret is printed."""
    out.step("4b/6  Pairing this device with the hub (OAuth device code)")
    if ctx.dry:
        out.dry("would request a device code and wait for you to approve it on the hub")
        return
    if ctx.args.skip_login:
        out.info("skipped (--skip-login). Pair later with: python clients/laptop/agent.py --oauth")
        return
    sys.path.insert(0, str(ROOT / "clients" / "laptop"))
    try:
        import oauth_client  # noqa: PLC0415
        name = ctx.args.device_name or socket.gethostname().split(".")[0].lower()
        mgr = oauth_client.OAuthClient(normalize_ws_url(ctx.args.hub_url), "agent", name, open_browser=True,
                                       prompt=lambda m: out.info(m))
        mgr.access_token()
        out.ok("this device is paired (the refresh token is stored in your OS credential store or ~/.iris, mode 0600)")
    except Exception as e:  # noqa: BLE001 - setup must finish; the user can pair later
        out.warn(f"could not pair now: {e}")
        out.info("config.json stays in OAuth mode (auth=oauth): the first IRIS start will show the pairing code, "
                 "you approve it once on the hub, and the credential is saved for later.")
        out.info("Approve later: python clients/laptop/agent.py --oauth   (approve the code in the Command Center or at the hub's /oauth/device page)")


def warn_wildcard_host() -> None:
    """An existing hub env file is the owner's: it is not edited, but listening on every interface is pointed out."""
    env_path = ROOT / "hub" / ".env"
    if env_path.is_file() and is_wildcard_host(env_get(env_path.read_text(encoding="utf-8"), "HUB_HOST")):
        out.warn("hub/.env sets HUB_HOST to every network interface: anyone on your network can reach the hub.")
        out.info("Unless you need that: python scripts/set_env.py --unset HUB_HOST   (then restart the hub)")


def offer_remove_legacy_model(ctx: Ctx) -> None:
    """hub/.env may carry a stale OLLAMA_MODEL (the old template default); hub/models.json is the source of truth."""
    env_path = ROOT / "hub" / ".env"
    if not env_path.is_file() or not (ROOT / "hub" / "models.json").is_file():
        return
    legacy = env_get(env_path.read_text(encoding="utf-8"), "OLLAMA_MODEL")
    if not legacy or not legacy.strip():
        return
    out.warn(f"hub/.env sets OLLAMA_MODEL={legacy.strip()} - a legacy setting that hub/models.json overrides (it only misleads).")
    if ctx.dry:
        out.dry("would offer to remove OLLAMA_MODEL from hub/.env")
        return
    if ctx.confirm("Remove OLLAMA_MODEL from hub/.env?", True):
        import set_env  # noqa: PLC0415 - sibling script
        set_env.unset_key(env_path, "OLLAMA_MODEL")
        out.ok("removed OLLAMA_MODEL from hub/.env")
    else:
        out.info("kept it. Remove later with: python scripts/set_env.py --unset OLLAMA_MODEL")


def setup_clients(ctx: Ctx, token: str) -> None:
    out.step("4/6  Client configs")
    args = ctx.args
    url = normalize_ws_url(args.hub_url) if args.hub_url else None
    http = http_from_ws(url) if url else None

    jobs = [
        (ROOT / "clients" / "laptop", "laptop"),
        (ROOT / "clients" / "hub-dashboard", "dashboard"),
        (ROOT / "voice", "voice"),
    ]
    if args.client_only:
        jobs = [j for j in jobs if j[1] != "dashboard"]  # the dashboard is hub-machine only

    for folder, kind in jobs:
        tmpl = folder / "config.json.template"
        cfg = folder / "config.json"
        if not folder.is_dir():
            continue
        if cfg.is_file():
            try:
                data = json.loads(cfg.read_text(encoding="utf-8"))
                if not isinstance(data, dict):
                    raise ValueError("not an object")
            except ValueError as e:
                out.warn(f"{rel(cfg)} is not valid JSON ({e}); it will be rebuilt from the template")
                data, fresh = None, True
            else:
                fresh = False
        else:
            data, fresh = None, True
        if data is None:
            if not tmpl.is_file():
                out.warn(f"{rel(tmpl)} missing; skipping {rel(cfg)}")
                continue
            data = json.loads(tmpl.read_text(encoding="utf-8"))
        before = json.dumps(data, sort_keys=True)

        data["hub_token"] = token
        if args.oauth and kind in ("laptop", "voice"):
            data["hub_token"] = ""
            data["auth"] = "oauth"
        url_key = "hub_ws" if kind == "dashboard" else "hub_url"
        if url:
            data[url_key] = url
            if kind == "dashboard":
                data["hub_http"] = http
        elif fresh:
            data.setdefault(url_key, DEFAULT_HUB_URL)
        if args.device_name and kind == "laptop":
            data["device_name"] = args.device_name

        if not fresh and json.dumps(data, sort_keys=True) == before:
            out.ok(f"{rel(cfg)} already up to date")
            continue
        if not fresh:
            ctx.backup(cfg)
        ctx.write(cfg, json.dumps(data, indent=2) + "\n", secret=True)
        shown = data.get(url_key, "?")
        verb = ("would write" if fresh else "would update") if ctx.dry else ("wrote" if fresh else "updated")
        out.ok(f"{verb} {rel(cfg)} (hub: {shown})")


def check_models(ctx: Ctx) -> None:
    out.step("5/6  Language models (Ollama)")
    if ctx.args.client_only:
        out.info("client-only: models live on the hub machine")
        return
    if ctx.args.skip_models:
        out.info("skipped (--skip-models)")
        return
    mj = ROOT / "hub" / "models.json"
    try:
        models = role_models(json.loads(mj.read_text(encoding="utf-8")))
    except (OSError, ValueError) as e:
        out.warn(f"could not read hub/models.json: {e}")
        return
    listing = run_capture(["ollama", "list"], timeout=20) if shutil.which("ollama") else None
    if listing is None:
        out.warn("could not talk to Ollama (not installed or not running). Start it with `ollama serve`, then re-run setup.")
        for m, role, primary in models:
            if primary:
                out.info(f"will need: ollama pull {m}   ({role})")
        return
    have = {norm_model(line.split()[0]) for line in listing.splitlines()[1:] if line.strip()}
    for model, role, primary in models:
        size = f"~{APPROX_GB[model]:g} GB" if model in APPROX_GB else "size unknown"
        if norm_model(model) in have:
            out.ok(f"{model} ({role}) installed")
            continue
        if not primary:
            out.info(f"{model} ({role} fallback) not installed - optional, {size}")
            continue
        out.warn(f"{model} ({role}) is not installed ({size} download)")
        if ctx.dry:
            out.dry(f"would offer: ollama pull {model}")
            continue
        if ctx.confirm(f"Download {model} ({size}) now?", False):
            out.info(f"pulling {model} ...")
            if subprocess.run(["ollama", "pull", model], check=False).returncode == 0:
                out.ok(f"{model} installed")
            else:
                out.fail(f"pull failed; retry with: ollama pull {model}")
        else:
            out.info(f"skipped. Later: ollama pull {model}")


def check_wake_model(ctx: Ctx) -> None:
    """The "hey iris" wake-word model is not in the repo; tell the user how to get one."""
    model = ROOT / "voice" / "models" / "iris.onnx"
    if model.is_file():
        out.ok("wake-word model voice/models/iris.onnx present")
        return
    out.warn("no wake-word model at voice/models/iris.onnx (voice mode will refuse to start; no fallback)")
    out.info("Copy your trained iris.onnx there (e.g. Taildrop from the device you trained on), or build one:")
    out.info("  python voice/training/train_iris.py     (see docs/voice/wakeword.md)")


def npm_install(ctx: Ctx) -> None:
    out.step("6/6  App dependencies (npm)")
    node = shutil.which("node")
    targets = [ROOT / "clients" / "laptop"]
    if not ctx.args.client_only:
        targets.append(ROOT / "clients" / "hub-dashboard")
    targets = [t for t in targets if (t / "package.json").is_file()]
    if not targets:
        return
    script = CODE_DIR / "scripts" / "ensure-deps.mjs"
    if ctx.dry:
        out.dry("would verify/install dependencies in: " + ", ".join(rel(t) for t in targets))
        return
    if not node:
        out.warn("node not found; run `npm install` in each app folder later")
        return
    # ensure-deps checks EVERY dependency (not just that node_modules exists), so a package.json that
    # gained packages since the last install is repaired instead of skipped.
    sys.stdout.flush()
    if subprocess.run([node, str(script), *map(str, targets)], check=False).returncode == 0:
        out.ok("app dependencies are installed and up to date")
    else:
        out.fail("app dependencies are not installed; fix the error above (usually: be online) and re-run setup")


ROLE_FILE = ROOT / ".iris-role"
CODE_DIR = Path(__file__).resolve().parent.parent  # where the hub package lives (ROOT may be a test root)


def write_role_marker(ctx: Ctx) -> None:
    """Record whether this checkout is a client-only device or the hub machine."""
    role = "client" if ctx.args.client_only else "hub"
    if ctx.dry:
        out.dry(f"would write {ROLE_FILE.name} = {role}")
        return
    try:
        ROLE_FILE.write_text(role + "\n", encoding="utf-8")
    except OSError as e:
        out.warn(f"could not write {ROLE_FILE.name} ({e}); the doctor will detect the role from config instead")


def _norm_dist(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name.strip()).lower()


def parse_requirement_names(text: str) -> list[str]:
    """Distribution names in a requirements file (comments, blanks, options and version specs ignored)."""
    names = []
    for line in text.splitlines():
        line = line.split("#", 1)[0].strip()
        if line and not line.startswith("-"):
            names.append(_norm_dist(re.split(r"[<>=!~\[ ;]", line, maxsplit=1)[0]))
    return names


def parse_voice_lock(text: str) -> tuple[dict[str, str], list[str]]:
    """(pins, unpinned) from voice/requirements.lock.txt. ``# unpinned: a, b`` lists names with no pin yet."""
    pins: dict[str, str] = {}
    unpinned: list[str] = []
    for raw in text.splitlines():
        line = raw.strip()
        if line.startswith("# unpinned:"):
            body = line[len("# unpinned:"):].split("(", 1)[0]
            unpinned += [_norm_dist(n) for n in body.split(",") if n.strip()]
            continue
        line = line.split("#", 1)[0].strip()
        if "==" in line:
            name, ver = line.split("==", 1)
            pins[_norm_dist(name)] = ver.strip()
    return pins, unpinned


def voice_dep_report(pins: dict[str, str], unpinned: list[str], installed: dict[str, str]) -> tuple[list[str], list[str]]:
    """(missing, drifted): packages not installed at all, and ``name installed!=locked`` strings."""
    missing = [n for n in [*pins, *unpinned] if n not in installed]
    drifted = [f"{n} {installed[n]} (locked {v})" for n, v in pins.items() if n in installed and installed[n] != v]
    return missing, drifted


def check_voice_deps(ctx: Ctx) -> None:
    """Compare the installed voice packages with voice/requirements.lock.txt. Never fails setup: warnings only."""
    req, lock = ROOT / "voice" / "requirements.txt", ROOT / "voice" / "requirements.lock.txt"
    if not (req.is_file() and lock.is_file()):
        return
    out.step("Voice packages (optional: only needed for the voice assistant)")
    from importlib import metadata
    installed = {}
    for dist in metadata.distributions():
        name = dist.metadata["Name"]
        if name:
            installed[_norm_dist(name)] = dist.version
    pins, unpinned = parse_voice_lock(lock.read_text(encoding="utf-8"))
    missing, drifted = voice_dep_report(pins, unpinned, installed)
    if not missing and not drifted:
        out.ok("voice packages match voice/requirements.lock.txt")
        return
    if missing:
        out.warn("voice packages not installed: " + ", ".join(sorted(missing)))
    if drifted:
        out.warn("voice packages differ from the tested versions: " + "; ".join(drifted))
    out.info("To fix: python -m pip install -r voice/requirements.txt")
    out.info("then:   python -m pip install --no-deps -r voice/requirements-moonshine.txt")
    out.info("Tested versions are listed in voice/requirements.lock.txt. Text chat works without them.")


def run_doctor(ctx: Ctx) -> tuple[int, bool]:
    """Run the doctor. Returns (exit code, hub_unreachable) - the latter only matters for client-only."""
    out.step("Final check (python -m hub doctor)")
    if ctx.dry:
        out.dry("would run: python -m hub doctor")
        return 0, False
    sys.stdout.flush()  # keep our lines ahead of the child process output
    env = dict(os.environ, IRIS_ROOT=str(ROOT))
    cmd = [sys.executable, "-m", "hub", "doctor"]
    if ctx.args.client_only:
        # A powered-off desktop must not make setup fail: unreachable hub is a warning here.
        cmd += ["--role", "client", "--hub-optional"]
    code = subprocess.run(cmd, cwd=CODE_DIR, env=env, check=False).returncode
    unreachable = False
    if ctx.args.client_only and code == 0:
        probe = subprocess.run(cmd + ["--json"], cwd=CODE_DIR, env=env, check=False, capture_output=True, text=True)
        try:
            checks = json.loads(probe.stdout).get("checks", [])
            unreachable = any(c.get("name") == "Hub reachable" and c.get("status") != "PASS" for c in checks)
        except ValueError:
            unreachable = False
    return code, unreachable


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    ap = argparse.ArgumentParser(description="Set up IRIS: token, configs, models, dependencies.")
    ap.add_argument("--dry-run", action="store_true", help="print what would happen; change nothing")
    ap.add_argument("--yes", "-y", action="store_true", help="accept all prompts (including large model downloads)")
    ap.add_argument("--force", action="store_true", help="rotate IRIS_TOKEN even if the current one is valid")
    ap.add_argument("--token", help="use this token instead of generating one (required with --client-only)")
    ap.add_argument("--token-file", metavar="PATH", help="read the hub token (or a pairing file) from PATH")
    ap.add_argument("--pair-code", metavar="CODE", help="the 6-digit pairing code printed by `python scripts/pair.py` (prompted if omitted)")
    ap.add_argument("--pair-file", action="store_true",
                    help="take the pairing file sent by `python scripts/pair.py` from the Tailscale inbox (implied by --client-only without a token)")
    ap.add_argument("--pair", action="store_true",
                    help="pair with the hub using the code from Settings > Devices & access > Pair a device on the hub "
                         "(asks for the hub address and the code; no shared token is copied here)")
    ap.add_argument("--insecure", action="store_true", help="with --pair: allow plaintext ws:// to a non-Tailscale address")
    ap.add_argument("--code", metavar="CODE", help="with --pair: the code (or pasted QR payload) instead of being asked")
    ap.add_argument("--hub-url", help="hub address for the clients, e.g. ws://100.x.y.z:7865/ws (default: this machine)")
    ap.add_argument("--device-name", help="friendly name for this device, e.g. laptop")
    ap.add_argument("--client-only", action="store_true",
                    help="remote device: configure the clients only (implied by a non-local --hub-url)")
    ap.add_argument("--oauth", action="store_true",
                    help="pair this device with the hub via the OAuth device-code flow: no shared token is copied "
                         "(default for --client-only --hub-url ... without --token/--pair)")
    ap.add_argument("--skip-login", action="store_true", help="with --oauth: write the config but do not pair the agent now")
    ap.add_argument("--skip-models", action="store_true", help="do not check/pull Ollama models")
    ap.add_argument("--skip-npm", action="store_true", help="do not run npm install")
    ap.add_argument("--skip-pip", action="store_true", help="do not install Python packages")
    ap.add_argument("--skip-doctor", action="store_true", help="do not run the doctor at the end")
    args = ap.parse_args(argv)
    if args.pair and (args.token or args.token_file or args.pair_file or args.oauth):
        ap.error("--pair cannot be combined with --token / --token-file / --pair-file / --oauth")
    if args.pair:
        args.client_only = True
    if (not args.oauth and not args.pair and args.hub_url and not (args.token or args.token_file or args.pair_file)
            and not is_local_url(normalize_ws_url(args.hub_url))):
        args.oauth = True  # remote device with just a hub address: the device-code flow is the default
    if args.oauth and not args.hub_url:
        ap.error("--oauth needs --hub-url ws://<hub-ip>:7865/ws (where this device should connect)")
    if args.oauth and (args.token or args.token_file or args.pair_file):
        ap.error("--oauth cannot be combined with --token / --token-file / --pair-file (those are the legacy shared-token path)")
    if args.hub_url:
        try:
            args.hub_url = normalize_ws_url(args.hub_url)
        except ValueError as e:
            ap.error(str(e))
        if not is_local_url(args.hub_url):
            args.client_only = True
    return args


def _trust_pairing(ctx: Ctx, data: dict) -> None:
    """Verify a pairing file end to end (code HMAC, Tailscale address, own machine) and get the user's consent."""
    args = ctx.args
    try:
        status = pair.tailscale_status()
    except pair.PairError as e:
        out.fail(f"cannot verify the pairing file without Tailscale: {e}")
        sys.exit(2)
    machine = data.get("hub_device_name") or "the hub"
    attempts = 3 if sys.stdin.isatty() and not args.pair_code else 1
    same_host = False
    for i in range(attempts):
        code = args.pair_code
        if not code:
            if not sys.stdin.isatty():
                out.fail("a pairing code is required: pass --pair-code <6 digits> (printed by `python scripts/pair.py` on the hub)")
                sys.exit(2)
            try:
                code = input(f"      Pairing code shown on {machine}: ").strip()
            except EOFError:
                code = ""
        try:
            same_host = pair.verify_pairing(data, status, code)
            break
        except pair.PairError as e:
            out.fail(str(e))
            if i == attempts - 1 or "code does not match" not in str(e):
                sys.exit(2)
    when = data["_created"].astimezone().strftime("%Y-%m-%d %H:%M")
    if not same_host:
        out.warn(f"the hub address is not {machine}'s own Tailscale address - only continue if you set that up on purpose.")
        if args.yes:
            out.fail("refusing to auto-accept a hub address that is not the sender's own (drop --yes to confirm by hand)")
            sys.exit(2)
    if not ctx.confirm(f"Pair with {machine} (created {when}) and send your token to {data['hub_url']} ?", same_host):
        out.fail("pairing declined. Re-run with --token / --hub-url, or ask for a new file with: python scripts/pair.py")
        sys.exit(2)


def resolve_pairing(ctx: Ctx) -> list:
    """Fill args.token/hub_url/device_name from --token-file or the Tailscale inbox. Returns the files to delete."""
    args = ctx.args
    if args.token_file:
        path = Path(args.token_file).expanduser()
        try:
            text = path.read_text(encoding="utf-8").strip()
        except OSError as e:
            out.fail(f"cannot read --token-file {path}: {e}")
            sys.exit(2)
        if text.startswith("{"):
            try:
                data = pair.load_pair_file(path)
            except pair.PairError as e:
                out.fail(str(e))
                sys.exit(2)
            _trust_pairing(ctx, data)
            _apply_pairing(args, data)
            return [(path, data)]
        args.token = text
        return []
    if args.pair:
        _pair_with_code(ctx)
        return []
    wants = args.pair_file or (args.client_only and not args.token and not args.hub_url and not args.oauth)
    if not wants:
        return []
    out.step("0/6  Looking for a pairing file from the hub (Tailscale inbox)")
    found, notes = pair.find_pair_files() if not ctx.dry else ([], [])
    for n in notes:
        out.warn(n)
    if not found:
        out.fail("no pairing file found. On the hub machine run: python scripts/pair.py   (it sends one over Tailscale)")
        out.info("Only the Tailscale inbox is searched. Or save the file yourself and pass: --token-file PATH --pair-code <code>")
        sys.exit(2)
    path, data = found[0]
    _trust_pairing(ctx, data)
    _apply_pairing(ctx.args, data)
    out.ok(f"using the pairing file from {data.get('hub_device_name') or 'the hub'} (hub at {args.hub_url})")
    return found


def _pair_with_code(ctx: Ctx) -> None:
    """--pair: redeem the hub UI's one-time code for this machine's app/CLI grant AND its device-agent grant.
    Afterwards setup runs the normal OAuth client-only path (no shared token is written anywhere)."""
    args = ctx.args
    out.step("0/6  Pairing with the hub using the code from its Settings > Devices & access > Pair a device window")
    if ctx.dry:
        out.dry("would ask for the hub address and the code, redeem it, and save the credentials (nothing changed now)")
        args.oauth, args.skip_login = True, True
        args.hub_url = args.hub_url or DEFAULT_HUB_URL
        return
    sys.path.insert(0, str(ROOT / "clients" / "laptop"))
    import oauth_client  # noqa: PLC0415
    name = args.device_name or socket.gethostname().split(".")[0].lower()
    try:
        mgr = oauth_client.pair_interactive({"device_name": name}, "client", ask=input, prompt=lambda m: out.info(m),
                                            hub_url=args.hub_url, code=args.code, also_agent=True,
                                            insecure=args.insecure)
    except oauth_client.OAuthFlowError as e:
        out.fail(str(e))
        sys.exit(2)
    args.hub_url = normalize_ws_url(mgr.base.replace("http", "ws", 1) + "/ws")
    args.device_name = name
    args.oauth, args.skip_login = True, True   # configs get auth=oauth; the agent grant was redeemed with the same code
    out.ok("this device is paired (credentials are in your OS credential store or ~/.iris, mode 0600)")


def _apply_pairing(args: argparse.Namespace, data: dict) -> None:
    args.token = str(data["token"]).strip()
    args.hub_url = normalize_ws_url(str(data["hub_url"]))
    args.client_only = True
    if not args.device_name:
        args.device_name = socket.gethostname().split(".")[0].lower()


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    ctx = Ctx(args)
    used_pair_files = resolve_pairing(ctx)
    print(f"IRIS setup{' (dry run: nothing will be changed)' if ctx.dry else ''}  -  {ROOT}")
    if not check_tools(ctx):
        out.fail("Fix the items above and run setup again.")
        return 1
    if not args.skip_pip:
        ensure_python_deps(ctx)
        if not ctx.dry:
            check_voice_deps(ctx)
    token = setup_hub_env(ctx)
    if not args.client_only:
        offer_remove_legacy_model(ctx)
        warn_wildcard_host()
    setup_clients(ctx, token or "")
    if args.oauth:
        oauth_pair_agent(ctx)
    if used_pair_files and not ctx.dry:
        pair.cleanup_inbox_copies(used_pair_files)  # the file held the token: remove it now that configs are written
        out.ok("deleted the pairing file")
    check_models(ctx)
    check_wake_model(ctx)
    if not args.skip_npm:
        npm_install(ctx)
    write_role_marker(ctx)
    code, unreachable = (0, False) if args.skip_doctor else run_doctor(ctx)
    print()
    if ctx.dry:
        out.ok("Dry run finished: nothing was changed. Run it again without --dry-run to set IRIS up.")
        return code
    if code == 0 and unreachable:
        out.ok("Setup complete; the hub is not reachable right now.")
        out.info("Start it on the desktop (npm run hub), then re-run: python -m hub doctor")
        out.info("Then start the app with: npm run client   (and the device agent with: npm run agent)")
    elif code == 0:
        out.ok("Setup complete." + ("" if args.client_only else " Start IRIS with: npm run all"))
        if args.client_only:
            out.info("Start the app with: npm run client   (and the device agent with: npm run agent)")
    else:
        out.warn("Setup finished, but the doctor found problems. Fix the FAIL lines above and re-run: npm run doctor")
    return code


if __name__ == "__main__":
    sys.exit(main())
