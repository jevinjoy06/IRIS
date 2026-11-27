"""The single hardened way for a tool to run an external program (W0-b).

Every tool that needs a fixed CLI (ping, git writes, winget, pytest, rg, tailscale, serial ...) goes through
:func:`run`. The guarantees, all enforced here and pinned by ``tests/test_argv_runner.py``:

* NO SHELL. The program is started directly from an argv list (``create_subprocess_exec``); ``cmd /c``,
  PowerShell, ``.bat`` / ``.cmd`` / ``.ps1`` launchers and anything that re-parses a command line are refused.
* EXACT-BINARY ALLOWLIST. A call names an :class:`ArgvSpec`; ``argv[0]`` must be that spec's logical name (or its
  absolute path) and the program that runs is the absolute path resolved ONCE when the spec was built
  (:meth:`ArgvSpec.resolve`): never a PATH lookup at run time, never the current directory, never a relative
  PATH entry. The file is re-checked (same real path) right before launch.
* ARGUMENT GRAMMAR. Every argument is checked against the spec: an optional sub-command allow-list, exact allowed
  flags, flags that take a typed value (``text`` / ``int`` / ``path``), and typed positionals. Anything starting
  with ``-`` that the spec did not list is refused (option injection), as are ``--`` (the runner adds its own when
  the spec asks), a leading ``@`` (response files), NUL / control characters and double quotes (Windows command-line
  quoting), over-long or too many arguments.
* PATH ARGUMENTS (:func:`validate_path_arg`): no traversal, no ``~``, no UNC / device (``\\\\?\\``) prefixes, no
  alternate data streams, no reserved device names (CON, NUL, ...), no wildcards, resolved through symlinks and
  confined to the spec's ``path_root``.
* CLEAN ENVIRONMENT. The child gets ``safe_env.build_minimal_env`` plus the spec's own fixed, non-secret extras
  (names that look like secrets are refused when the spec is built); the hub's tokens are never inherited. stdin is
  closed.
* CWD. Never the hub's working directory (it holds ``.env`` / the database): an explicit directory inside the
  spec's ``cwd_root``, else a fresh owner-only scratch directory per run (removed afterwards).
* LIMITS. Wall-clock timeout (clamped to ``MAX_TIMEOUT_S``) with a tree kill, a hard per-stream output cap (the
  child is killed when it exceeds it), and the result is redacted with ``hub.logs.redact_command_result``.

``run`` never raises for a refused call: it returns ``RunResult(ok=False, returncode=-1, refused=True, error=...)``
with the reason (callers must test ``ok``; a refusal is never an empty success). Tests swap
the low-level executor with :func:`set_runner` / :func:`reset_runner`; validation, env and redaction still run.
"""
from __future__ import annotations

import asyncio
import contextvars
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable, Iterable, Mapping

from hub.tools.safe_env import build_minimal_env

log = logging.getLogger("iris.tools.argv_runner")

MAX_TIMEOUT_S = 300.0
ABSOLUTE_MAX_TIMEOUT_S = 900.0      # ceiling for a caller that passes ``max_timeout_s`` (test runners); never above this
DEFAULT_MAX_OUTPUT = 64_000
HARD_MAX_OUTPUT = 4_000_000
MAX_ARGS = 64
MAX_ARG_LEN = 4096
MAX_PATH_LEN = 1024
_WIN = sys.platform == "win32"
_WIN_EXEC_EXT = (".exe",)
_SECRET_NAME = re.compile(r"(?i)(token|secret|passw|passwd|pwd|api[_-]?key|credential|auth|cookie|session|private|"
                          r"^iris_|bearer|oauth|signature)")
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")
_DEVICE_NAMES = frozenset({"con", "prn", "aux", "nul", "conin$", "conout$", "clock$",
                           *(f"com{i}" for i in range(0, 10)), *(f"lpt{i}" for i in range(0, 10)),
                           *(f"{d}{s}" for d in ("com", "lpt") for s in "¹²³")})
# text positionals: %VAR% expansion and cmd metacharacters (SA-W0 M1)
_PCT_VAR = re.compile(r"%[^%]*%")
_TEXT_META = frozenset("^&|<>")
_WILDCARDS = frozenset('*?<>|"')
_INT = re.compile(r"\d{1,9}")
VALUE_KINDS = ("text", "int", "path")


class ArgvRejected(ValueError):
    """The call was refused before anything ran. The message names the rule, never a secret."""


# --------------------------------------------------------------------------- paths
def validate_path_arg(value: object, *, root: "str | os.PathLike[str] | None", must_exist: bool = False,
                      allow_absolute: bool = False) -> str:
    """Return the absolute, symlink-resolved path for ``value`` or raise ArgvRejected.

    ``root`` is required: the result must be ``root`` or inside it (compared on real paths, case-insensitively on
    Windows). A relative value is resolved against ``root``; an absolute one only when ``allow_absolute``.
    """
    if root is None:
        raise ArgvRejected("path arguments need a path_root")
    if not isinstance(value, str) or not value:
        raise ArgvRejected("path must be a non-empty string")
    if len(value) > MAX_PATH_LEN:
        raise ArgvRejected("path is too long")
    value = unicodedata.normalize("NFKC", value)      # COM¹ -> COM1; fullwidth '*' '/' '.' -> ASCII (SA-W0 L3)
    if _CONTROL.search(value):
        raise ArgvRejected("path contains a control character")
    if value != value.strip():
        raise ArgvRejected("path has leading or trailing whitespace")
    if value[0] in "-@~+":
        raise ArgvRejected("path must not start with '-', '@', '~' or '+' (option injection / expansion)")
    if any(c in _WILDCARDS for c in value):
        raise ArgvRejected("path contains a wildcard or shell character")
    norm = value.replace("\\", "/")
    if norm.startswith("//"):
        raise ArgvRejected("UNC and device paths are not allowed")
    # drive letter (C:/x) is the only ':' allowed; anything else is an alternate data stream or a device
    rest = norm[2:] if re.match(r"^[A-Za-z]:", norm) else norm
    if ":" in rest:
        raise ArgvRejected("':' is not allowed in a path (alternate data streams)")
    absolute = bool(re.match(r"^[A-Za-z]:/", norm)) or norm.startswith("/")
    if re.match(r"^[A-Za-z]:(?!/)", norm):
        raise ArgvRejected("drive-relative paths are not allowed")
    if absolute and not allow_absolute:
        raise ArgvRejected("absolute paths are not allowed here")
    for seg in norm.split("/"):
        if seg in ("..",):
            raise ArgvRejected("'..' is not allowed in a path")
        if seg.endswith((".", " ")) and seg not in (".", "") :
            raise ArgvRejected("path segment ends with a dot or space")
        stem = seg.split(".", 1)[0].strip(" .").lower()
        if stem in _DEVICE_NAMES:
            raise ArgvRejected("reserved device name in path")
    try:
        base = Path(os.path.realpath(os.fspath(root)))
        joined = Path(value) if absolute else base / value
        real = Path(os.path.realpath(joined))
    except (OSError, ValueError) as e:
        raise ArgvRejected(f"path cannot be resolved: {type(e).__name__}") from e
    n_real, n_base = os.path.normcase(str(real)), os.path.normcase(str(base))
    try:
        inside = os.path.commonpath([n_real, n_base]) == n_base
    except ValueError:
        inside = False        # different drives
    if not inside:
        raise ArgvRejected("path is outside the allowed folder")
    if must_exist and not real.exists():
        raise ArgvRejected("path does not exist")
    return str(real)


def _check_text(value: object, what: str) -> str:
    if not isinstance(value, str):
        raise ArgvRejected(f"{what} must be a string")
    if len(value) > MAX_ARG_LEN:
        raise ArgvRejected(f"{what} is too long")
    if _CONTROL.search(value):
        raise ArgvRejected(f"{what} contains a control character")
    if '"' in value:
        raise ArgvRejected(f"{what} contains a double quote")
    return value


# --------------------------------------------------------------------------- spec
def _safe_dirs() -> list[str]:
    """Absolute, existing PATH entries only: '' / '.' / relative entries would let the current directory win."""
    out = []
    for d in (os.environ.get("PATH") or "").split(os.pathsep):
        d = d.strip().strip('"')
        if d and os.path.isabs(d) and os.path.isdir(d):
            out.append(d)
    return out


def trusted_system_exe(name: str) -> "Path | None":
    """Absolute path of an OS-supplied tool from a FIXED system location (never PATH, so a same-named binary dropped
    in a user-writable PATH entry cannot win; SA-W2b L8). Windows: System32 under SystemRoot (PowerShell: its v1.0 folder).
    POSIX: /bin /usr/bin /sbin /usr/sbin. None when it is not there."""
    if not re.fullmatch(r"[A-Za-z0-9._+-]{1,64}", name or "") or name.startswith("-"):
        return None
    if _WIN:
        root = os.environ.get("SystemRoot") or os.environ.get("windir") or r"C:\Windows"
        if not os.path.isabs(root):
            return None
        base = Path(root) / "System32"
        cand = (base / "WindowsPowerShell" / "v1.0" / "powershell.exe") if name.lower() in ("powershell", "powershell.exe")             else base / (name if name.lower().endswith(".exe") else name + ".exe")
        return cand if cand.is_file() else None
    for d in ("/bin", "/usr/bin", "/sbin", "/usr/sbin"):
        c = Path(d) / name
        if c.is_file() and os.access(c, os.X_OK):
            return c
    return None


@dataclass(frozen=True, eq=False)
class ArgvSpec:
    """One allowed program and the exact argument grammar a tool may use with it."""
    name: str                                   # logical name callers put in argv[0], e.g. "git"
    exe: Path                                   # ABSOLUTE path, fixed when the spec is built
    subcommands: frozenset = frozenset()        # allowed argv[1] values (empty: no sub-command)
    lead_words: frozenset = frozenset()         # nested sub-command words (kicad-cli "pcb export gerbers"): emitted right after
                                                # the sub-command, before the flags, while no real positional has been seen
    flags: frozenset = frozenset()              # exact flags allowed without a value, e.g. "-n", "--short"
    value_flags: Mapping[str, str] = field(default_factory=dict)   # flag -> "text" | "int" | "path" (next token)
    fixed_values: Mapping[str, frozenset] = field(default_factory=dict)   # flag -> the ONLY literal values it may take
                                                # (may start with '-', e.g. ffmpeg "-map_metadata" "-1")
    flag_patterns: tuple = ()                   # fullmatch regexes for compact flags, e.g. r"-n\d{1,3}"
    positionals: str = "none"                   # "none" | "text" | "path"
    max_positionals: int = 4
    separator: bool = False                     # insert "--" before the positionals
    path_root: Path | None = None               # confines every path value / positional
    allow_absolute_paths: bool = False
    cwd_root: Path | None = None                # an explicit cwd must be inside it (else a private scratch dir)
    env_extra: Mapping[str, str] = field(default_factory=dict)     # fixed, non-secret extras
    exe_real: str = field(default="", init=False)

    def __post_init__(self) -> None:
        if not self.name or not re.fullmatch(r"[A-Za-z0-9._+-]{1,64}", self.name) or self.name.startswith("-"):
            raise ValueError(f"bad program name {self.name!r}")
        exe = Path(self.exe)
        if not exe.is_absolute():
            raise ValueError(f"{self.name}: the executable must be an absolute path")
        if _WIN and exe.suffix.lower() not in _WIN_EXEC_EXT:
            raise ValueError(f"{self.name}: only .exe programs may be run (never .bat/.cmd/.ps1/.com launchers)")
        if not exe.is_file():
            raise ValueError(f"{self.name}: executable not found")
        if not _WIN and not os.access(exe, os.X_OK):
            raise ValueError(f"{self.name}: file is not executable")
        object.__setattr__(self, "exe", exe)
        object.__setattr__(self, "exe_real", os.path.realpath(exe))
        if self.positionals not in ("none", "text", "path"):
            raise ValueError("positionals must be none | text | path")
        for k, kind in dict(self.value_flags).items():
            if kind not in VALUE_KINDS:
                raise ValueError(f"value flag {k}: kind must be one of {VALUE_KINDS}")
        for k, vals in dict(self.fixed_values).items():
            if k in self.flags or k in dict(self.value_flags) or not vals or not all(
                    isinstance(v, str) and v and not _CONTROL.search(v) and '"' not in v and "%" not in v for v in vals):
                raise ValueError(f"bad fixed-value flag {k!r}")
        for f in (*self.flags, *dict(self.value_flags), *dict(self.fixed_values)):
            if (not isinstance(f, str) or not (f.startswith("-") or (f.startswith("/") and len(f) > 1))
                    or f == "--" or _CONTROL.search(f) or '"' in f or "%" in f):
                raise ValueError(f"bad flag {f!r}")
        for s in self.subcommands:
            if not isinstance(s, str) or not s or s.startswith("-") or _CONTROL.search(s) or '"' in s:
                raise ValueError(f"bad sub-command {s!r}")
        needs_root = self.positionals == "path" or "path" in dict(self.value_flags).values()
        if needs_root and self.path_root is None:
            raise ValueError(f"{self.name}: path arguments need a path_root")
        for k, v in dict(self.env_extra).items():
            if _SECRET_NAME.search(str(k)):
                raise ValueError(f"env var {k!r} looks like a secret and may not be passed to a child")
        object.__setattr__(self, "flag_patterns", tuple(re.compile(p) for p in self.flag_patterns))

    @classmethod
    def resolve_system(cls, name: str, **kw: Any) -> "ArgvSpec | None":
        """Like :meth:`resolve` but only from the trusted system directories (:func:`trusted_system_exe`)."""
        exe = trusted_system_exe(name)
        if exe is None:
            return None
        try:
            return cls(name=name, exe=exe, **kw)
        except ValueError as e:
            log.warning("argv spec for %s refused: %s", name, e)
            return None

    @classmethod
    def resolve(cls, name: str, **kw: Any) -> "ArgvSpec | None":
        """Resolve ``name`` to an absolute program NOW (absolute PATH entries only; never the current directory) and
        build the spec; None when the program is not installed. Call once, at import / registration."""
        found = shutil.which(name, path=os.pathsep.join(_safe_dirs()))
        if not found or not os.path.isabs(found):
            return None
        try:
            return cls(name=name, exe=Path(found), **kw)
        except ValueError as e:
            log.warning("argv spec for %s refused: %s", name, e)
            return None


# --------------------------------------------------------------------------- validation
def build_argv(argv: Iterable[object], allow: ArgvSpec) -> list[str]:
    """Validate ``argv`` (argv[0] = the spec's logical name) against ``allow`` and return the absolute-path argv
    that will actually run. Raises ArgvRejected."""
    if not isinstance(allow, ArgvSpec):
        raise ArgvRejected("no ArgvSpec given")
    if isinstance(argv, (str, bytes)) or not isinstance(argv, (list, tuple)):
        raise ArgvRejected("argv must be a list (a string would invite a shell)")
    items = list(argv)
    if not items:
        raise ArgvRejected("empty argv")
    head, args = items[0], items[1:]
    if head != allow.name and not (isinstance(head, str) and os.path.isabs(head)
                                   and os.path.normcase(os.path.realpath(head)) == os.path.normcase(allow.exe_real)):
        raise ArgvRejected(f"program {str(head)[:40]!r} is not the allowed binary {allow.name!r}")
    if len(args) > MAX_ARGS:
        raise ArgvRejected("too many arguments")
    if os.path.normcase(os.path.realpath(allow.exe)) != os.path.normcase(allow.exe_real) or not allow.exe.is_file():
        raise ArgvRejected(f"{allow.name} changed on disk since it was resolved")
    out: list[str] = []
    flag_out: list[str] = []
    pos_out: list[str] = []
    i = 0
    if allow.subcommands:
        if not args or not isinstance(args[0], str) or args[0] not in allow.subcommands:
            raise ArgvRejected(f"sub-command must be one of {sorted(allow.subcommands)}")
        out.append(args[0])
        i = 1
    lead_out: list[str] = []
    values = dict(allow.value_flags)
    while i < len(args):
        tok = _check_text(args[i], "argument")
        i += 1
        if tok == "--":
            raise ArgvRejected("'--' is added by the runner; do not pass it")
        declared = tok in allow.flags or tok in values or tok in allow.fixed_values or any(p.fullmatch(tok) for p in allow.flag_patterns)
        # '-x' is always an option; '/x' is an option when declared, and is NEVER a text positional (Windows tools
        # take '/s host' style options: ping /t, tasklist /s, net use ...) (SA-W0 M1)
        if tok.startswith("-") or (tok.startswith("/") and (declared or allow.positionals != "path")):
            if tok in allow.flags:
                flag_out.append(tok)
            elif tok in allow.fixed_values:
                if i >= len(args):
                    raise ArgvRejected(f"{tok} needs a value")
                val = _check_text(args[i], f"value of {tok}")
                i += 1
                if val not in allow.fixed_values[tok]:
                    raise ArgvRejected(f"value of {tok} is not one of the allowed literals")
                flag_out += [tok, val]
            elif tok in values:
                if i >= len(args):
                    raise ArgvRejected(f"{tok} needs a value")
                val = _check_text(args[i], f"value of {tok}")
                i += 1
                flag_out += [tok, _typed(val, values[tok], allow, f"value of {tok}")]
            elif any(p.fullmatch(tok) for p in allow.flag_patterns):
                flag_out.append(tok)
            else:
                raise ArgvRejected(f"option {tok[:30]!r} is not allowed")
        elif tok in allow.lead_words and not pos_out and len(lead_out) < 2:
            lead_out.append(tok)
        else:
            if allow.positionals == "none":
                raise ArgvRejected("this command takes no positional arguments")
            if len(pos_out) >= allow.max_positionals:
                raise ArgvRejected("too many positional arguments")
            if tok[:1] == "@":
                raise ArgvRejected("arguments starting with '@' (response files) are not allowed")
            if _WIN and tok[:1] == "/":
                raise ArgvRejected("arguments starting with '/' are not allowed (Windows option syntax)")
            if allow.positionals == "text":
                _check_text_positional(tok)
            pos_out.append(_typed(tok, allow.positionals, allow, "argument"))
    out += lead_out + flag_out
    if pos_out:
        out += (["--"] if allow.separator else []) + pos_out
    return [str(allow.exe), *out]


def _check_text_positional(tok: str) -> None:
    """Text positionals reach native programs that may re-parse them (cmd-style): refuse ``%VAR%`` and ``^ & | < >``."""
    if _PCT_VAR.search(tok):
        raise ArgvRejected("argument contains a %VAR% expansion")
    if any(c in _TEXT_META for c in tok):
        raise ArgvRejected("argument contains a shell metacharacter (^ & | < >)")


def _typed(val: str, kind: str, allow: ArgvSpec, what: str) -> str:
    if kind == "int":
        if not _INT.fullmatch(val):
            raise ArgvRejected(f"{what} must be a small integer")
        return val
    if kind == "path":
        return validate_path_arg(val, root=allow.path_root, allow_absolute=allow.allow_absolute_paths)
    if val.startswith(("-", "@", "/")):
        raise ArgvRejected(f"{what} must not start with '-', '/' or '@'")
    return val


def _private_cwd() -> str:
    """A fresh, empty, owner-only directory for ONE run (SA-W0 L5): never a fixed, pre-creatable path. ``mkdtemp``
    creates it atomically with mode 0700; on POSIX the owner and mode are verified anyway."""
    d = tempfile.mkdtemp(prefix="iris-argv-")
    try:
        if hasattr(os, "geteuid"):
            st = os.stat(d)
            if st.st_uid != os.geteuid() or (st.st_mode & 0o077):
                raise ArgvRejected("private working directory is not owner-only")
    except BaseException:
        shutil.rmtree(d, ignore_errors=True)
        raise
    return d


def _check_cwd(cwd: "Path | str | None", allow: ArgvSpec) -> "tuple[str, bool]":
    """(directory, is_private_scratch). A private scratch directory is removed by ``run`` after the child exits."""
    if cwd is None:
        return _private_cwd(), True
    if allow.cwd_root is None:
        raise ArgvRejected("this program may not choose a working directory")
    real = validate_path_arg(os.fspath(cwd), root=allow.cwd_root, must_exist=True, allow_absolute=True)
    if not Path(real).is_dir():
        raise ArgvRejected("cwd is not a directory")
    return real, False


# --------------------------------------------------------------------------- execution
@dataclass
class RunResult:
    ok: bool
    returncode: int | None = None
    stdout: str = ""
    stderr: str = ""
    timed_out: bool = False
    truncated: bool = False
    error: str = ""
    argv: list = field(default_factory=list)      # what was validated (display only; the exe is its basename)
    refused: bool = False                         # True: nothing ran (validation refused the call); returncode == -1

    def as_dict(self) -> dict:
        d = {"ok": self.ok, "returncode": self.returncode, "stdout": self.stdout, "stderr": self.stderr,
             "timed_out": self.timed_out, "truncated": self.truncated, "refused": self.refused}
        if self.error:
            d["error"] = self.error
        return d


@dataclass
class RawResult:
    returncode: int | None
    stdout: bytes = b""
    stderr: bytes = b""
    timed_out: bool = False
    truncated: bool = False
    quota_exceeded: bool = False


# SA-W6-B M9: optional per-call resource limits for toolchain children (set by hub.tools.toolchain around ar.run, never by
# model input): a Windows Job Object (memory / process caps, kill-on-close) and a cap on the total bytes under the scratch cwd.
@dataclass(frozen=True)
class ChildLimits:
    memory_bytes: int = 2 << 30
    max_processes: int = 16
    quota_dir: str = ""
    quota_bytes: int = 200 * 1024 * 1024


_limits: "contextvars.ContextVar[ChildLimits | None]" = contextvars.ContextVar("argv_child_limits", default=None)


def child_limits(lim: "ChildLimits | None"):
    """Context manager: ``with child_limits(ChildLimits(...)): await run(...)``."""
    class _Ctx:
        def __enter__(self):
            self.tok = _limits.set(lim)
            return lim

        def __exit__(self, *a):
            _limits.reset(self.tok)
    return _Ctx()


def dir_bytes(path: str, stop_after: int = 1 << 62) -> int:
    """Total size of the files under ``path`` (stops early once above ``stop_after``)."""
    total = 0
    for dp, _dn, fns in os.walk(path):
        for fn in fns:
            try:
                total += os.lstat(os.path.join(dp, fn)).st_size
            except OSError:
                continue
            if total > stop_after:
                return total
    return total


Runner = Callable[..., Awaitable[RawResult]]


async def _kill_tree(proc: "asyncio.subprocess.Process") -> None:
    """Kill ``proc`` and its children without blocking the event loop (SA-W0 L4). Does nothing when the child has
    already exited, so a recycled PID is never signalled."""
    if proc.returncode is not None:
        return
    pid = proc.pid
    try:
        if _WIN:
            root = os.environ.get("SystemRoot") or r"C:\Windows"
            tk = os.path.join(root, "System32", "taskkill.exe")
            if os.path.isfile(tk):
                killer = await asyncio.create_subprocess_exec(
                    tk, "/PID", str(pid), "/T", "/F", stdin=asyncio.subprocess.DEVNULL,
                    stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
                    env={"SystemRoot": root, "PATH": os.path.join(root, "System32")})  # minimal env: never the hub's secrets
                try:
                    await asyncio.wait_for(killer.wait(), timeout=10)
                except asyncio.TimeoutError:
                    killer.kill()
        else:
            import signal
            os.killpg(os.getpgid(pid), signal.SIGKILL)
    except Exception as e:  # noqa: BLE001 - fall back to killing the direct child
        log.debug("tree kill failed: %s", type(e).__name__)
    if proc.returncode is not None:
        return
    try:
        proc.kill()
    except ProcessLookupError:
        pass
    except Exception as e:  # noqa: BLE001
        log.debug("kill failed: %s", type(e).__name__)


async def _exec(argv: list[str], *, cwd: str, env: dict, timeout_s: float, max_output: int) -> RawResult:
    kw: dict[str, Any] = dict(stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
                              stderr=asyncio.subprocess.PIPE, cwd=cwd)
    if _WIN:
        kw["creationflags"] = (getattr(subprocess, "CREATE_NO_WINDOW", 0)
                               | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0))
    else:
        kw["start_new_session"] = True
    proc = await asyncio.create_subprocess_exec(*argv, env=env, **kw)  # env= explicit: the child never inherits the hub environment
    lim = _limits.get()
    job = None
    if lim is not None and _WIN:
        from hub.sandbox import job as _job
        job = _job.child_job(lim.memory_bytes, lim.max_processes)
        if job is not None and not _job.assign_pid(job, proc.pid):
            _job.close_job(job)
            job = None
    bufs = {"out": bytearray(), "err": bytearray()}
    flags = {"truncated": False, "timed_out": False, "quota": False}

    async def watch_quota() -> None:
        while True:
            await asyncio.sleep(0.25)
            if await asyncio.to_thread(dir_bytes, lim.quota_dir, lim.quota_bytes) > lim.quota_bytes:
                flags["quota"] = True
                await _kill_tree(proc)
                return

    async def pump(stream: asyncio.StreamReader, key: str) -> None:
        buf = bufs[key]
        while True:
            chunk = await stream.read(65536)
            if not chunk:
                return
            room = max_output - len(buf)
            if room > 0:
                buf += chunk[:room]
            if len(chunk) > room and not flags["truncated"]:
                flags["truncated"] = True
                await _kill_tree(proc)

    async def drain() -> None:
        await asyncio.gather(pump(proc.stdout, "out"), pump(proc.stderr, "err"))
        await proc.wait()

    task = asyncio.ensure_future(drain())
    quota_task = asyncio.ensure_future(watch_quota()) if lim is not None and lim.quota_dir else None
    try:
        await asyncio.wait_for(asyncio.shield(task), timeout=timeout_s)
    except asyncio.TimeoutError:
        flags["timed_out"] = True
        await _kill_tree(proc)
        try:
            await asyncio.wait_for(task, timeout=5)
        except (asyncio.TimeoutError, Exception):  # noqa: BLE001 - the pipes may be held by an orphan: stop waiting
            task.cancel()
    except asyncio.CancelledError:
        task.cancel()
        await asyncio.shield(_kill_tree(proc))
        raise
    finally:
        if quota_task is not None:
            quota_task.cancel()
        if job is not None:
            from hub.sandbox import job as _job
            _job.close_job(job)
    return RawResult(returncode=proc.returncode, stdout=bytes(bufs["out"]), stderr=bytes(bufs["err"]),
                     timed_out=flags["timed_out"], truncated=flags["truncated"], quota_exceeded=flags["quota"])


_runner: Runner = _exec


def set_runner(fake: Runner) -> None:
    """Test seam: replace the process executor. ``fake(argv, *, cwd, env, timeout_s, max_output) -> RawResult``.
    Validation, env construction, caps and redaction still run."""
    global _runner
    _runner = fake


def reset_runner() -> None:
    global _runner
    _runner = _exec


def _decode(b: bytes) -> str:
    return b.decode("utf-8", errors="replace").replace("\r\n", "\n").strip()


async def run(argv: Iterable[object], *, allow: ArgvSpec, timeout_s: float = 30.0, cwd: "Path | str | None" = None,
              max_output: int = DEFAULT_MAX_OUTPUT, max_timeout_s: float = MAX_TIMEOUT_S) -> RunResult:
    """Run ``argv`` (``argv[0]`` = ``allow.name``) under ``allow``. See the module docstring for the guarantees."""
    try:
        timeout = float(timeout_s)
        if not (0 < timeout):
            raise ValueError
    except (TypeError, ValueError):
        return RunResult(ok=False, returncode=-1, refused=True, error="refused: timeout must be a positive number")
    timeout = min(timeout, max(1.0, min(float(max_timeout_s), ABSOLUTE_MAX_TIMEOUT_S)))
    try:
        cap = max(1, min(int(max_output), HARD_MAX_OUTPUT))
    except (TypeError, ValueError):
        return RunResult(ok=False, returncode=-1, refused=True, error="refused: max_output must be an integer")
    try:
        real_argv = build_argv(argv, allow)
        workdir, private = _check_cwd(cwd, allow)
    except ArgvRejected as e:
        return RunResult(ok=False, returncode=-1, refused=True, error=f"refused: {e}")
    shown = [os.path.basename(real_argv[0]), *real_argv[1:]]
    env = build_minimal_env(dict(allow.env_extra) or None)
    try:
        raw = await _runner(real_argv, cwd=workdir, env=env, timeout_s=timeout, max_output=cap)
    except asyncio.CancelledError:
        raise
    except (OSError, ValueError) as e:
        return RunResult(ok=False, returncode=-1, error=f"could not start {allow.name}: {type(e).__name__}",
                         argv=shown)
    finally:
        if private:
            shutil.rmtree(workdir, ignore_errors=True)
    res = RunResult(ok=(raw.returncode == 0 and not raw.timed_out and not raw.truncated and not getattr(raw, "quota_exceeded", False)), returncode=raw.returncode,
                    stdout=_decode(raw.stdout), stderr=_decode(raw.stderr), timed_out=raw.timed_out,
                    truncated=raw.truncated, argv=shown)
    if raw.timed_out:
        res.error = f"{allow.name} timed out after {timeout:g}s and was stopped"
    elif raw.truncated:
        res.error = f"{allow.name} produced more than {cap} bytes of output and was stopped"
    elif getattr(raw, "quota_exceeded", False):
        res.error = f"{allow.name} wrote more than the working-folder disk quota and was stopped"
    from hub import logs
    red = logs.redact_command_result({"stdout": res.stdout, "stderr": res.stderr, "error": res.error})
    res.stdout, res.stderr, res.error = red["stdout"], red["stderr"], red["error"]
    return res
