"""First-run bootstrap: give a fresh hub a strong ``IRIS_TOKEN`` and persist it in the hub env file.

Runs at hub startup (before auth is initialised). If ``IRIS_TOKEN`` is missing or blank it generates
``secrets.token_urlsafe(32)`` and rewrites ONLY that one line of the env file (creating the file when absent),
preserving every other line, comment and the ordering. Safety rules:

* an existing non-empty token is never overwritten (idempotent);
* the previous file is copied to ``.env.bak-<timestamp>`` first, then a temp file is written beside it and
  ``os.replace``d over it (atomic); 0600 on a best-effort basis (POSIX chmod, Windows icacls);
* a symlink, a non-regular file, or (POSIX) a file owned by someone else is refused, never followed;
* skipped under pytest and when ``IRIS_NO_BOOTSTRAP`` is set. ``ensure_token`` takes an explicit path so tests use a
  temp file; under pytest it additionally refuses the real hub env file.

The token value is never logged. It is shown once on the local console only when stdout is a terminal.
"""
from __future__ import annotations

import logging
import os
import re
import secrets
import shutil
import stat
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

log = logging.getLogger("iris.bootstrap")

_local_announced = False
_TOKEN_LINE = re.compile(r"^\s*(?:export\s+)?IRIS_TOKEN\s*=(.*)$")


def _key_line(key: str):
    return re.compile(r"^\s*(?:export\s+)?" + re.escape(key) + r"\s*=(.*)$")


@dataclass
class Result:
    status: str            # exists | generated | refused | skipped
    path: Path | None = None
    reason: str = ""
    backup: Path | None = None
    token: str | None = None   # only for status == "generated"; callers must not log it


def _value_of(rest: str) -> str:
    """The value part of ``IRIS_TOKEN=<rest>``: strip an inline comment and quotes, as dotenv would."""
    v = rest.strip()
    if v[:1] in ("'", '"'):
        q = v[0]
        end = v.find(q, 1)
        return v[1:end] if end > 0 else v[1:]
    return re.split(r"\s+#", v, maxsplit=1)[0].strip()


def _under_pytest() -> bool:
    return "PYTEST_CURRENT_TEST" in os.environ or "pytest" in sys.modules


def _owned_by_me(st: os.stat_result) -> bool:
    geteuid = getattr(os, "geteuid", None)
    return True if geteuid is None else st.st_uid == geteuid()  # Windows: ACL-based, enforced by the OS


def _restrict(path: Path) -> None:
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    if os.name == "nt" and os.environ.get("USERNAME"):
        try:
            import subprocess
            # QW-01: icacls gets a minimal env, not the hub's full one (stdlib-only module, so the
            # allowlist is inline, same as hub.paths).
            _allow = {"PATH", "SYSTEMROOT", "WINDIR", "SYSTEMDRIVE", "COMSPEC", "PATHEXT",
                      "TEMP", "TMP", "USERNAME", "USERPROFILE", "HOMEDRIVE", "HOMEPATH"}
            subprocess.run(["icacls", str(path), "/inheritance:r", "/grant:r", f"{os.environ['USERNAME']}:F"],
                           capture_output=True, timeout=10, check=False,
                           env={k: v for k, v in os.environ.items() if k in _allow})
        except Exception:  # noqa: BLE001 - best effort; never block startup
            log.debug("could not tighten ACL on %s", path)


def _rewrite(text: str, token: str, key: str = "IRIS_TOKEN", overwrite: bool = False) -> str:
    """Replace the last blank (or, with ``overwrite``, the last) KEY line, or append one. Nothing else changes."""
    line_re = _key_line(key)
    nl = "\r\n" if "\r\n" in text else "\n"
    lines = text.splitlines(keepends=True)
    blank_idx = None
    for i, line in enumerate(lines):
        m = line_re.match(line.rstrip("\r\n"))
        if m and (overwrite or not _value_of(m.group(1))):
            blank_idx = i
    if blank_idx is not None:
        ending = lines[blank_idx][len(lines[blank_idx].rstrip("\r\n")):] or nl
        lines[blank_idx] = f"{key}={token}{ending}"
        return "".join(lines)
    if lines and not lines[-1].endswith(("\n", "\r")):
        lines[-1] += nl
    lines.append(f"{key}={token}{nl}")
    return "".join(lines)


def ensure_token(path: Path, environ: dict | None = None, *, announce=None) -> Result:
    """Make sure ``path`` carries a non-empty IRIS_TOKEN. ``environ`` (default ``os.environ``) is updated on generation."""
    env = os.environ if environ is None else environ
    path = Path(path)
    if _under_pytest():
        from hub import paths
        try:
            if path.resolve() in {(paths.HUB_DIR / '.env').resolve(), (paths.default_home() / '.env').resolve()}:
                return Result("refused", path, "tests may not touch the real hub env file")
        except OSError:
            pass
    if (env.get("IRIS_TOKEN") or "").strip():
        return Result("exists", path, "IRIS_TOKEN is already set")
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        st = None
    except OSError as exc:
        return Result("refused", path, f"cannot stat the env file: {exc}")
    if st is not None:
        if stat.S_ISLNK(st.st_mode):
            return Result("refused", path, "the env file is a symlink; not touching it")
        if not stat.S_ISREG(st.st_mode):
            return Result("refused", path, "the env file is not a regular file")
        if not _owned_by_me(st):
            return Result("refused", path, "the env file is owned by another user")
    parent = path.parent
    try:
        parent.mkdir(parents=True, exist_ok=True)
        original = path.read_bytes().decode("utf-8", errors="surrogateescape") if st is not None else ""
    except OSError as exc:
        return Result("refused", path, f"cannot read the env file: {exc}")
    for line in original.splitlines():
        m = _TOKEN_LINE.match(line)
        if m and _value_of(m.group(1)):
            return Result("exists", path, "IRIS_TOKEN is already in the env file")  # a real token: never overwrite
    token = secrets.token_urlsafe(32)
    new_text = _rewrite(original, token)
    res = _safe_write(path, st, original, new_text)
    if res.status != "generated":
        return res
    env["IRIS_TOKEN"] = token
    log.warning("first run: generated a new IRIS_TOKEN and saved it to %s%s", path,
                f" (previous file backed up as {res.backup.name})" if res.backup else "")
    res.token = token
    if announce is not None:
        announce(res)
    return res


def _safe_write(path: Path, st, original: str, new_text: str) -> Result:
    """Back up, write a temp file beside ``path``, fsync, os.replace. status 'generated' on success (the word is
    historical: it means "written"), else 'refused' / 'skipped'."""
    backup = None
    tmp_name = None
    try:
        if st is not None:
            stamp = time.strftime("%Y%m%d-%H%M%S")
            backup = path.with_name(f"{path.name}.bak-{stamp}")
            n = 0
            while backup.exists():
                n += 1
                backup = path.with_name(f"{path.name}.bak-{stamp}-{n}")
            shutil.copy2(path, backup)
            _restrict(backup)
        fd, tmp_name = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=str(path.parent))
        with os.fdopen(fd, "wb") as f:
            f.write(new_text.encode("utf-8", errors="surrogateescape"))
            f.flush()
            os.fsync(f.fileno())
        _restrict(Path(tmp_name))
        # lost a race with another writer (e.g. the reloader's second process)? back off and keep theirs.
        if st is not None and path.read_bytes().decode("utf-8", errors="surrogateescape") != original:
            os.unlink(tmp_name)
            tmp_name = None
            return Result("skipped", path, "the env file changed while bootstrapping; not overwriting")
        os.replace(tmp_name, path)
        tmp_name = None
    except OSError as exc:
        if tmp_name:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
        return Result("refused", path, f"could not write the env file: {exc}")
    return Result("generated", path, "written", backup)


def set_env_key(path: Path, key: str, value: str, environ: dict | None = None) -> Result:
    """Set ``key`` to ``value`` in the env file with the same safety rules as the token bootstrap (symlink/ownership
    refusal, backup, atomic replace, nothing else changes). Used for the opt-in IRIS_TAILSCALE_OWNER; ``value`` must be
    a single printable line. Updates ``environ`` on success."""
    path = Path(path)
    env = os.environ if environ is None else environ
    if not re.fullmatch(r"[A-Z][A-Z0-9_]*", key) or not value or not value.isprintable():
        return Result("refused", path, "invalid key or value")
    if _under_pytest():
        from hub import paths
        try:
            if path.resolve() in {(paths.HUB_DIR / '.env').resolve(), (paths.default_home() / '.env').resolve()}:
                return Result("refused", path, "tests may not touch the real hub env file")
        except OSError:
            pass
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        st = None
    except OSError as exc:
        return Result("refused", path, f"cannot stat the env file: {exc}")
    if st is not None:
        if stat.S_ISLNK(st.st_mode):
            return Result("refused", path, "the env file is a symlink; not touching it")
        if not stat.S_ISREG(st.st_mode) or not _owned_by_me(st):
            return Result("refused", path, "the env file is not a regular file of yours")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        original = path.read_bytes().decode("utf-8", errors="surrogateescape") if st is not None else ""
    except OSError as exc:
        return Result("refused", path, f"cannot read the env file: {exc}")
    res = _safe_write(path, st, original, _rewrite(original, value, key, overwrite=True))
    if res.status == "generated":
        env[key] = value
        log.warning("set %s in %s (owner opt-in)", key, path)
    return res


def tailscale_login(run=None) -> str | None:
    """The tailnet login of THIS machine's Tailscale user (``tailscale status --json``), or None when Tailscale is
    absent, logged out, or answers oddly. ``run(argv) -> str|None`` is injectable for tests."""
    import json
    if run is None:
        from hub import doctor
        exe = doctor._tailscale_exe()
        if not exe:
            return None
        run = lambda argv: doctor._run([exe, *argv])  # noqa: E731
    try:
        data = json.loads(run(["status", "--json"]) or "")
        uid = str(data["Self"]["UserID"])
        login = data["User"][uid]["LoginName"]
    except (ValueError, KeyError, TypeError):
        return None
    return login.strip() if isinstance(login, str) and re.fullmatch(r"[^\s<>\"'`,;]{3,254}", login.strip()) else None


def ensure_local_secret(path: Path | None = None) -> str | None:
    """Create (if absent) the owner-only local-owner secret file and return its value; None if it cannot be made.
    Same refusals as the token bootstrap (symlink, not a regular file, foreign owner). Never logged or printed."""
    from hub import paths
    path = Path(path) if path else paths.local_owner_file()
    try:
        try:
            st = os.lstat(path)
        except FileNotFoundError:
            st = None
        if st is not None:
            if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode) or not _owned_by_me(st):
                log.warning("local-owner secret file %s is not a plain file of yours; local owner access stays off", path)
                return None
            value = path.read_text(encoding="utf-8").strip()
            return value if len(value) >= 32 else None
        path.parent.mkdir(parents=True, exist_ok=True)
        value = secrets.token_urlsafe(32)
        fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(value + chr(10))
        _restrict(path)
        return value
    except OSError as exc:
        log.warning("could not create the local-owner secret file: %s", exc)
        return None


def _deliver_browser_link(url: str, api_auth) -> None:
    """The one-time browser link goes ONLY to an interactive console (never to a redirected stdout such as hub.out.log).
    Otherwise it is written to an owner-only file in the data dir that is deleted when the link is used or expires."""
    try:
        interactive = sys.stdout is not None and sys.stdout.isatty() and sys.stderr is not None and sys.stderr.isatty()
    except (AttributeError, ValueError):
        interactive = False
    if interactive:
        print(f"[iris] To open the hub UI in a browser on THIS machine without typing, visit once (10 minutes): {url}", flush=True)
        return
    path = api_auth.link_file()
    try:
        fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(url + chr(10))
        _restrict(path)
        log.warning("one-time browser link for this machine written to %s (owner-only; deleted when used; the link stops working after 10 minutes)", path)
    except OSError as exc:
        log.warning("could not write the one-time browser link file: %s", exc)


def _console_announce(res: Result) -> None:
    print(f"[iris] First run: generated a hub token and saved it to {res.path}. "
          "It is the owner credential; keep that file private.", flush=True)
    if sys.stdout is not None and sys.stdout.isatty():
        print(f"[iris] IRIS_TOKEN={res.token}  (shown once, on this console only)", flush=True)


def run_at_startup(environ: dict | None = None) -> Result:
    """Called from the hub lifespan before auth init. Never raises: a failure leaves the hub in its old behaviour."""
    env = os.environ if environ is None else environ
    if _under_pytest() or (env.get("IRIS_NO_BOOTSTRAP") or "").strip().lower() in ("1", "true", "yes", "on"):
        return Result("skipped", None, "bootstrap disabled")
    try:
        from hub import paths
        res = ensure_token(paths.env_file(), env, announce=_console_announce)
    except Exception:  # noqa: BLE001 - first-run convenience must never stop the hub from starting
        log.exception("first-run token bootstrap failed")
        return Result("refused", None, "unexpected error")
    if res.status in ("refused", "skipped"):
        log.warning("first-run token bootstrap did not run: %s", res.reason)
    global _local_announced
    try:
        from hub import hub_key
        hub_key._load()  # create the identity signing key on first run (owner-only file in the data dir)
    except Exception:  # noqa: BLE001 - identity key problems must not stop the hub; the endpoint will say so
        log.exception("hub signing key setup failed")
    try:
        from hub import api_auth
        if not _local_announced and ensure_local_secret() and api_auth.local_owner_enabled():
            _local_announced = True
            code = api_auth.new_browser_code()
            port = env.get("HUB_PORT") or str(paths.default_port())
            _deliver_browser_link(f"http://localhost:{port}/local-owner?code={code}", api_auth)
    except Exception:  # noqa: BLE001 - convenience only
        log.exception("local-owner setup failed")
    return res
