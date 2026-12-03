"""Where the hub keeps its mutable data: dev (source tree) vs production (per-user).

Dev (default): everything stays beside the code in ``hub/`` -- unchanged behaviour.
Production (``IRIS_ENV=production`` or an explicit ``IRIS_HOME``): everything lives under
``%LOCALAPPDATA%/IRIS`` (``~/.local/share/iris`` elsewhere) so the install dir can be
read-only and an upgrade or uninstall never touches user data.

Standard library only (imported by the doctor, the backup CLI and the bootstrap).
"""
from __future__ import annotations

import os
import shutil
import sys
from pathlib import Path

HUB_DIR = Path(__file__).resolve().parent


def _env(name: str, env: dict[str, str] | None) -> str:
    return (env if env is not None else os.environ).get(name, "").strip()


def env_name(env: dict[str, str] | None = None) -> str:
    """The runtime: ``production`` | ``staging`` | ``dev``.

    ``IRIS_ENV`` picks it (``prod`` is an alias); an explicit ``IRIS_HOME`` alone implies
    production (the pre-staging behaviour); anything else is ``dev``.
    """
    v = _env("IRIS_ENV", env).lower()
    if v in ("production", "prod"):
        return "production"
    if v in ("staging", "stage"):
        return "staging"
    if v in ("", "dev", "development", "local"):
        return "production" if _env("IRIS_HOME", env) else "dev"
    return "dev"


def is_staging(env: dict[str, str] | None = None) -> bool:
    return env_name(env) == "staging"


def is_production(env: dict[str, str] | None = None) -> bool:
    """True for every installed-style runtime (production AND staging): per-user data dir,
    no auto-reload. Use ``env_name()`` to tell them apart."""
    return env_name(env) in ("production", "staging")


def dev_reload(env: dict[str, str] | None = None, platform: str | None = None) -> bool:
    """Should ``python -m hub`` restart itself when the source changes? Never in production. In dev: yes, except on
    Windows, where it must be asked for with ``IRIS_RELOAD=1``: uvicorn runs a reloading app on a SelectorEventLoop
    there, which cannot start subprocesses, so every tool that runs a program (battery, processes, git ...) fails."""
    if is_production(env):
        return False
    return (platform or sys.platform) != "win32" or _env("IRIS_RELOAD", env).lower() in _TRUTHY


def default_port(env: dict[str, str] | None = None) -> int:
    """Production/dev hub 7865; the staging hub 7866 so both can run side by side."""
    return 7866 if is_staging(env) else 7865


def default_home(env: dict[str, str] | None = None) -> Path:
    e = env if env is not None else os.environ
    leaf, xdg_leaf = ("IRIS-staging", "iris-staging") if is_staging(env) else ("IRIS", "iris")
    if sys.platform == "win32":
        base = e.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        return Path(base) / leaf
    return Path(e.get("XDG_DATA_HOME") or Path.home() / ".local" / "share") / xdg_leaf


def data_dir(env: dict[str, str] | None = None) -> Path:
    """The directory holding iris.db, .env, models.json, backups/, runtime/, logs/."""
    override = _env("IRIS_HOME", env)
    if override:
        return Path(override).expanduser()
    if is_production(env):
        return default_home(env)
    return HUB_DIR


def sqlite_ro_uri(path: Path | str) -> str:
    """A read-only SQLite URI for ``path``. The path is percent-encoded: pasted in raw, a ``#`` or ``?`` in a folder
    name would cut it short and open a different, empty database. Never build a SQLite ``file:`` URI any other way."""
    uri = Path(path).resolve().as_uri()
    if not uri.startswith("file:///"):  # a network share: SQLite wants an empty authority before it
        uri = "file:////" + uri[len("file://"):]
    return uri + "?mode=ro"


def env_file(env: dict[str, str] | None = None) -> Path:
    return data_dir(env) / ".env"


# These keys describe WHERE this hub lives. An explicit process value always beats the env file, so a launcher (QA,
# tests, a second isolated copy) is never overridden by a file that happens to say HUB_PORT=7865.
PROCESS_WINS = ("HUB_PORT", "HUB_HOST", "IRIS_HOME", "IRIS_ISOLATED", "IRIS_ENV")
# Secrets: a NON-EMPTY process value also beats the file (an empty string counts as unset, so it can never blank
# out auth or shadow the file's token). The process value is never written to disk by us.
PROCESS_WINS_IF_NONEMPTY = ("IRIS_TOKEN",)
TOKEN_OPT_IN_VAR = "IRIS_TOKEN_FROM_ENV"   # a staging/isolated hub only honours an inherited process IRIS_TOKEN with this set
TOKEN_SOURCE_VAR = "IRIS_TOKEN_SOURCE"     # "process environment" | "env file" (never the value)
_TRUTHY = ("1", "true", "yes", "on")
PORT_SOURCE_VAR = "IRIS_HUB_PORT_SOURCE"   # inherited by the reload worker: "env file" | "process environment"


def is_isolated(env: dict[str, str] | None = None) -> bool:
    return _env("IRIS_ISOLATED", env).lower() in _TRUTHY


def ignores_inherited_token(env: dict[str, str] | None = None) -> bool:
    """A staging (IRIS_ENV=staging) or isolated (IRIS_ISOLATED=1) hub must not silently run on a credential it merely
    inherited from the shell (typically the PROD token): the process IRIS_TOKEN is ignored unless the operator also sets
    ``IRIS_TOKEN_FROM_ENV=1``. The env file's own token (or a generated one) is used instead."""
    if _env(TOKEN_OPT_IN_VAR, env).lower() in _TRUTHY:
        return False
    return is_staging(env) or is_isolated(env)


def effective_token(file_values: dict | None, env: dict[str, str] | None = None) -> tuple[str, str]:
    """(token, source) the hub will use, given the env file's values and the process env. source is one of
    ``process environment`` | ``env file`` | ``none``. Pure; never logs or writes the value."""
    e = env if env is not None else os.environ
    proc = (e.get("IRIS_TOKEN") or "").strip()
    filev = ((file_values or {}).get("IRIS_TOKEN") or "").strip()
    if proc and not ignores_inherited_token(env):
        return proc, "process environment"
    if filev:
        return filev, "env file"
    return "", "none"


def token_source(env: dict[str, str] | None = None) -> str:
    e = env if env is not None else os.environ
    return e.get(TOKEN_SOURCE_VAR) or ("process environment" if (e.get("IRIS_TOKEN") or "").strip() else "none")


def load_env_file(path: Path | None = None) -> Path:
    """Load the hub env file into the process. Every key is overridden by the file (as before) EXCEPT ``PROCESS_WINS``
    keys that the process already has. Records where the port came from for the refusal message."""
    from dotenv import dotenv_values
    path = Path(path) if path else env_file()
    try:
        values = dotenv_values(path) if path.exists() else {}
    except OSError:
        values = {}
    if ignores_inherited_token() and (os.environ.get("IRIS_TOKEN") or "").strip():
        # drop the inherited credential so the file's token (below) is what loads; the value is never printed
        del os.environ["IRIS_TOKEN"]
        print(f"[iris] ignoring an inherited IRIS_TOKEN from the process environment: this is a "
              f"{'staging' if is_staging() else 'isolated'} hub (set {TOKEN_OPT_IN_VAR}=1 to use it deliberately)",
              file=sys.stderr, flush=True)
    if "HUB_PORT" in os.environ and PORT_SOURCE_VAR not in os.environ:
        os.environ[PORT_SOURCE_VAR] = "process environment"
    for key, value in values.items():
        if value is None:
            continue
        if key in PROCESS_WINS and key in os.environ:
            continue
        if key in PROCESS_WINS_IF_NONEMPTY and (os.environ.get(key) or "").strip():
            continue
        os.environ[key] = value
        if key == "HUB_PORT":
            os.environ[PORT_SOURCE_VAR] = "env file"
    if (os.environ.get("IRIS_TOKEN") or "").strip():
        ftok = (values.get("IRIS_TOKEN") or "").strip()
        os.environ[TOKEN_SOURCE_VAR] = "env file" if ftok and os.environ["IRIS_TOKEN"].strip() == ftok else "process environment"
    else:
        os.environ.pop(TOKEN_SOURCE_VAR, None)
    return path


def port_source(env: dict[str, str] | None = None) -> str:
    e = env if env is not None else os.environ
    if not e.get("HUB_PORT", "").strip():
        return "built-in default (HUB_PORT is not set anywhere)"
    return e.get(PORT_SOURCE_VAR) or "process environment"


def isolated_port_problem(env: dict[str, str] | None = None) -> str | None:
    """An isolated hub (``IRIS_ISOLATED=1``: QA, tests, a second copy with its own IRIS_HOME / env file) must never
    listen on the real hub's default ports 7865 / 7866: if its resolved port equals one of them, it would collide with
    (or, worse, be mistaken for) the real hub. Returns the refusal message, or None when fine."""
    e = env if env is not None else os.environ
    if e.get("IRIS_ISOLATED", "").strip().lower() not in ("1", "true", "yes", "on"):
        return None
    raw = e.get("HUB_PORT", "").strip()
    try:
        port = int(raw) if raw else default_port(env)
    except ValueError:
        return f"IRIS_ISOLATED=1 but HUB_PORT={raw!r} (from the {port_source(env)}) is not a port number"
    if port in (7865, 7866):
        return (f"IRIS_ISOLATED=1 but the hub would listen on {port}, the real hub's default port, taken from the "
                f"{port_source(env)}: set HUB_PORT to another port in the launcher (the process environment wins over the "
                "env file for HUB_PORT / HUB_HOST / IRIS_HOME)")
    return None


def local_owner_file(env: dict[str, str] | None = None) -> Path:
    """The owner-only secret that proves same-user access on the hub machine (see hub/api_auth.is_local_owner)."""
    override = _env("IRIS_LOCAL_OWNER_FILE", env)
    return Path(override).expanduser() if override else data_dir(env) / "local_owner.key"


def db_path(env: dict[str, str] | None = None) -> Path:
    p = Path(_env("DB_PATH", env) or "iris.db")
    return p if p.is_absolute() else data_dir(env) / p


def backup_dir(env: dict[str, str] | None = None) -> Path:
    return data_dir(env) / "backups"


def models_json(env: dict[str, str] | None = None) -> Path:
    """Role/model config. In production a writable copy is seeded from the bundled default."""
    target = data_dir(env) / "models.json"
    bundled = HUB_DIR / "models.json"
    if target != bundled and not target.exists() and bundled.exists():
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(bundled, target)
        except OSError:
            return bundled  # read-only data dir: fall back to the bundled default
    return target


def restrict_to_owner(path: Path) -> bool:
    """Best effort owner-only permissions (0600 / icacls ACL). Returns True when applied."""
    try:
        if sys.platform == "win32":
            import subprocess

            user = os.environ.get("USERNAME", "")
            if not user:
                return False
            # QW-01: icacls gets a minimal env, not this module's full os.environ. Built
            # inline (same allowlist as hub.tools.safe_env.build_minimal_env) because this
            # module stays standard-library-only for the doctor/backup-CLI/bootstrap callers.
            _env_allow = {"PATH", "SYSTEMROOT", "WINDIR", "SYSTEMDRIVE", "COMSPEC", "PATHEXT",
                          "TEMP", "TMP", "USERNAME", "USERPROFILE", "HOMEDRIVE", "HOMEPATH"}
            minimal_env = {k: v for k, v in os.environ.items() if k in _env_allow}
            subprocess.run(
                ["icacls", str(path), "/inheritance:r", "/grant:r",
                 f"{user}:(OI)(CI)(F)" if path.is_dir() else f"{user}:(F)"],
                check=True, capture_output=True, timeout=15, env=minimal_env,
            )
        else:
            os.chmod(path, 0o700 if path.is_dir() else 0o600)
        return True
    except Exception as exc:  # noqa: BLE001 - never fatal; reported to the caller as False
        print(f"[iris] could not restrict permissions on {path}: {exc}", file=sys.stderr)
        return False


def lock_down_data_dir(env: dict[str, str] | None = None) -> bool:
    """Production data dir (iris.db, hub.log, backups, .env) owner-only on POSIX (default umask leaves it
    world-readable). Windows keeps the per-user %LOCALAPPDATA% ACL: re-ACLing a live tree is riskier than useful."""
    if sys.platform == "win32" or not is_production(env):
        return False
    d = data_dir(env)
    try:
        d.mkdir(parents=True, exist_ok=True)
        os.chmod(d, 0o700)
        return True
    except OSError as exc:
        print(f"[iris] could not restrict {d}: {exc}", file=sys.stderr)
        return False


def ensure_env_file(env: dict[str, str] | None = None) -> Path:
    """Create the production .env (owner-only) with a fresh token if it does not exist."""
    path = env_file(env)
    if path.exists():
        return path
    import secrets

    source = os.environ if env is None else env
    provided = bool((source.get("IRIS_TOKEN") or "").strip()) and not ignores_inherited_token(env)  # explicit process token: never generate/persist another
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "# IRIS hub configuration (owner-only). Never commit or share this file.\n"
        + ("# IRIS_TOKEN comes from the process environment and is not stored here; add IRIS_TOKEN=... to persist it.\n"
           if provided else f"IRIS_TOKEN={secrets.token_urlsafe(32)}\n")
        # HUB_HOST / HUB_PORT are deliberately NOT written: they come from the defaults (127.0.0.1, 7865 / 7866 for
        # staging) unless the owner or a launcher sets them, and a generated file must never pin a port.
        ,
        encoding="utf-8",
    )
    restrict_to_owner(path)
    return path
