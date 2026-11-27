"""git_local: read-only status / diff / log / branch of a LOCAL repository.

Like github_read: the model never supplies argv. It picks an ``action`` and a ``repo_path`` (inside the
file sandbox or the IRIS repo); we build the argv from a fixed table, run it without a shell, and re-check
the final argv against an allowlist of read-only subcommands.

Commit messages and diffs are third-party text, so results are flagged untrusted (source 'private',
the strict gate, like pdf_text and github).

A hostile repo must not be able to make git run a program. Defence in depth:
 1. DISCOVERY IS PINNED: git is told the repo explicitly (GIT_CEILING_DIRECTORIES stops it walking up into a
    parent repo); ``git rev-parse --absolute-git-dir --git-common-dir --show-toplevel`` (with every
    config source disabled) reports the git directories git will ACTUALLY use, they must belong to the
    requested folder, and every later call sets GIT_DIR / GIT_WORK_TREE to exactly those.
 2. PRE-SCAN: the config files of BOTH the git dir and the common dir (linked worktrees, ``gitdir:`` files,
    ``commondir``), ``config.worktree``, ``info/attributes`` and every ``.gitattributes`` in the worktree are
    read, and the repo is REFUSED if anything could make git run a program (filters, textconv, diff/merge
    commands, sshCommand, fsmonitor, pagers, editors, gpg programs, includes, '!' aliases, attribute drivers).
 3. RUNTIME: system/global config and attributes are disabled, HOME is an empty temp dir, every exec hook
    is overridden off, and diff/log run with --no-ext-diff --no-textconv.
"""
from __future__ import annotations

import asyncio
import logging
import os
import re
import shutil
import tempfile
import time
from pathlib import Path

from hub.tools import file_system
from hub.tools.safe_env import build_minimal_env
from hub.tools.web_fetch import clean_echo

log = logging.getLogger("iris.git_local")

ACTIONS = ("status", "diff", "log", "branch")
MAX_OUTPUT_CHARS = 20_000
MAX_LOG = 50
TIMEOUT_S = 20
PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
ALLOWED_SUBCOMMANDS = frozenset({"status", "diff", "log", "branch", "rev-parse"})
# Flags we ever pass (the model supplies none of them).
ALLOWED_FLAGS = frozenset({
    "--short", "--branch", "--no-color", "--no-ext-diff", "--no-textconv", "--stat", "-n", "--date=short",
    "--pretty=format:%h %ad %an: %s", "-vv", "--show-current", "--show-toplevel", "--staged", "--cached",
    "--porcelain=v1", "--absolute-git-dir", "--git-common-dir",
})
_NULL = os.devnull
# -c overrides placed BEFORE the subcommand; these only ever switch dangerous behavior off.
SAFE_CONFIG = ("-c", "core.fsmonitor=false", "-c", "core.pager=cat", "-c", "diff.external=",
               "-c", "protocol.ext.allow=never", "-c", f"core.hooksPath={_NULL}",
               "-c", f"core.attributesFile={_NULL}", "-c", "log.showSignature=false",
               "-c", "gpg.program=false", "-c", "gpg.ssh.program=false", "-c", "gpg.x509.program=false",
               "-c", "gpg.openpgp.program=false", "-c", "core.sshCommand=false", "-c", "core.editor=false",
               "-c", "core.askPass=false", "-c", "core.untrackedCache=false")
MAX_CONFIG_BYTES = 1_000_000
MAX_ATTR_FILES = 2000
ATTR_WALK_SECONDS = 8.0
MAX_WALK_ENTRIES = 300_000
INSTALL_HINT = "git is not installed or not on PATH (install Git for Windows: https://git-scm.com)"
_SECTION = re.compile(r'^\s*\[\s*([A-Za-z0-9-]+)(?:\s+"((?:[^"\\]|\\.)*)"|\.([^\s\]]+))?\s*\](.*)$')
_EXEC_KEYS = frozenset({"core.sshcommand", "core.fsmonitor", "core.pager", "core.editor", "core.askpass",
                        "core.gitproxy", "diff.external", "diff.tool", "merge.tool", "sequence.editor",
                        "gpg.program", "gpg.ssh.program", "gpg.x509.program", "gpg.openpgp.program",
                        "credential.helper"})
_ATTR_DRIVER = re.compile(r"(?im)(^|\s)(filter|diff|merge)\s*=")


def _git() -> str | None:
    return shutil.which("git")


# ------------------------------------------------------------------ pre-scan
def _scan_config_text(name: str, text: str) -> str | None:
    section = sub_ = ""
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line[0] in "#;":
            continue
        rest = line
        m = _SECTION.match(line)
        if m:
            section = m.group(1).lower()
            sub_ = (m.group(2) if m.group(2) is not None else (m.group(3) or "")).lower()
            rest = m.group(4).strip()
            if section in ("include", "includeif"):
                return f"{name} uses include/includeIf (can pull in other config); refusing this repo"
            if section in ("filter", "pager"):
                return f"{name} defines [{section}] settings that can run programs; refusing this repo"
            if not rest:
                continue
        key, _, value = rest.partition("=")
        key, value = key.strip().lower(), value.strip()
        full = f"{section}.{key}" if not sub_ else f"{section}.{sub_}.{key}"
        if (full in _EXEC_KEYS or key in ("textconv", "command", "cmd", "program", "sshcommand", "fsmonitor")
                or full.endswith((".textconv", ".command", ".cmd", ".program"))
                or (section == "alias" and value.lstrip('"').startswith("!"))
                or (section == "core" and key in ("pager", "editor", "fsmonitor", "sshcommand", "askpass"))):
            return (f"{name} sets '{full}', which makes git run a program; refusing to inspect this "
                    "repo with the git tool (inspect it yourself in a terminal if you trust it)")
    return None


def _read_small(f: Path) -> tuple[str | None, str | None]:
    try:
        if f.stat().st_size > MAX_CONFIG_BYTES:
            return None, f"{f.name} is unusually large; refusing to read this repo"
        return f.read_text(encoding="utf-8", errors="replace"), None
    except OSError as e:
        return None, f"cannot read {f}: {e}"


def _fallback_gitdirs(repo: Path) -> tuple[list[Path], str | None]:
    """Git dirs from the .git entry itself (used when git's own discovery result is not supplied)."""
    dot = repo / ".git"
    if dot.is_dir():
        return [dot], None
    if dot.is_file():
        try:
            line = dot.read_text(encoding="utf-8", errors="replace").strip()
        except OSError as e:
            return [], f"cannot read {dot}: {e}"
        if not line.lower().startswith("gitdir:"):
            return [], f"{dot} is not a valid git file"
        gd = Path(line.split(":", 1)[1].strip())
        gd = (gd if gd.is_absolute() else repo / gd).resolve()
        dirs = [gd]
        common = gd / "commondir"
        if common.is_file():
            try:
                cd = Path(common.read_text(encoding="utf-8", errors="replace").strip())
                dirs.append((cd if cd.is_absolute() else gd / cd).resolve())
            except OSError:
                pass
        return dirs, None
    return [], None


def scan_repo_config(repo: Path, gitdirs: list[Path] | None = None) -> str | None:
    """None when everything git will read for ``repo`` defines nothing it could execute, else the refusal.
    ``gitdirs`` are the directories git reported using (git dir + common dir)."""
    if gitdirs is None:
        gitdirs, err = _fallback_gitdirs(repo)
        if err:
            return err
    seen: set[str] = set()
    files: list[Path] = []
    for g in gitdirs:
        for name in ("config", "config.worktree", "info/attributes"):
            f = g / name
            if str(f) not in seen and f.exists():
                seen.add(str(f))
                files.append(f)
    for f in files:
        text, err = _read_small(f)
        if err:
            return err
        if f.name == "attributes":
            if _ATTR_DRIVER.search(text):
                return ("info/attributes references a filter/diff/merge driver, which can run programs; "
                        "refusing to inspect this repo with the git tool")
            continue
        refusal = _scan_config_text(f.name, text)
        if refusal:
            return refusal
    # every .gitattributes in the worktree (nested ones count)
    deadline = time.monotonic() + ATTR_WALK_SECONDS
    entries = found = 0
    for dirpath, dirnames, filenames in os.walk(repo, followlinks=False):
        dirnames[:] = [d for d in dirnames if d not in (".git", "node_modules")]
        entries += len(filenames) + len(dirnames)
        if entries > MAX_WALK_ENTRIES or time.monotonic() > deadline:
            return "this repo is too large to verify as safe for the git tool; refusing"
        if ".gitattributes" in filenames:
            found += 1
            if found > MAX_ATTR_FILES:
                return "this repo has too many .gitattributes files to verify; refusing"
            text, err = _read_small(Path(dirpath) / ".gitattributes")
            if err:
                return err
            if _ATTR_DRIVER.search(text):
                return (".gitattributes references a filter/diff/merge driver, which can run programs; "
                        "refusing to inspect this repo with the git tool")
    return None


# ------------------------------------------------------------------ resolve / run
def resolve_repo(repo_path: object) -> tuple[Path | None, str | None]:
    """The repo directory (inside the file sandbox or the IRIS project) or an error."""
    if repo_path in (None, ""):
        return PROJECT_ROOT, None
    if not isinstance(repo_path, str) or "\x00" in repo_path:
        return None, "repo_path must be a folder path"
    try:
        p = file_system._safe_path(repo_path.strip())
    except PermissionError:
        cand = Path(repo_path.strip()).resolve()
        if cand == PROJECT_ROOT or PROJECT_ROOT in cand.parents:
            p = cand
        else:
            return None, "repo_path must be inside the home folder (or the IRIS repo)"
    except (OSError, ValueError) as e:
        return None, f"invalid repo_path: {e}"
    if not p.is_dir():
        return None, f"repo_path is not a folder: {repo_path}"
    return p, None


def build_argvs(action: object, limit: object = None) -> tuple[list[list[str]] | None, str | None]:
    """The git argv lists (after ``git -C <repo>``) for ``action``, or an error."""
    if action not in ACTIONS:
        return None, "action must be one of: " + ", ".join(ACTIONS)
    if action == "status":
        return [["status", "--short", "--branch"]], None
    if action == "diff":
        base = ["--no-color", "--no-ext-diff", "--no-textconv"]
        return [["diff", *base, "--stat"], ["diff", *base]], None
    if action == "log":
        n = 15
        if limit not in (None, ""):
            try:
                n = max(1, min(MAX_LOG, int(limit)))
            except (TypeError, ValueError):
                return None, "limit must be a whole number"
        return [["log", "--no-color", "-n", str(n), "--date=short", "--pretty=format:%h %ad %an: %s"]], None
    return [["branch", "--no-color", "-vv"], ["branch", "--show-current"]], None


def check_argv(argv: list[str]) -> str | None:
    """Defence in depth: refuse anything that is not an allowlisted read-only call."""
    if not argv or not all(isinstance(a, str) and a and "\x00" not in a for a in argv):
        return "empty or malformed git arguments"
    if argv[0] not in ALLOWED_SUBCOMMANDS:
        return f"git {argv[0]} is not allowed (read-only status/diff/log/branch only)"
    skip_value = False
    for a in argv[1:]:
        if skip_value:
            skip_value = False
            continue
        if a == "-n":
            skip_value = True
            continue
        if a.startswith("-") and a not in ALLOWED_FLAGS:
            return f"git flag {a} is not allowed"
    return None


def _same(a: str | Path, b: str | Path) -> bool:
    return os.path.normcase(os.path.realpath(a)).casefold() == os.path.normcase(os.path.realpath(b)).casefold()


async def _run_git(argv: list[str], repo: Path, git_dir: str | None = None) -> tuple[int, str, str]:
    exe = _git()
    if exe is None:
        return 127, "", INSTALL_HINT
    err = check_argv(argv)
    if err:
        return 2, "", err
    empty_home = tempfile.mkdtemp(prefix="iris-git-home-")
    # QW-01: start from the minimal allowlist (no secrets), not a filtered copy of the
    # hub's real os.environ — the old filter only dropped GIT_*/GCM_INTERACTIVE and let
    # everything else (IRIS_TOKEN, TAVILY_API_KEY, ...) straight through to git.
    env = build_minimal_env({
        "GIT_OPTIONAL_LOCKS": "0", "GIT_TERMINAL_PROMPT": "0", "GIT_PAGER": "cat", "LC_ALL": "C",
        "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": _NULL, "GIT_ATTR_NOSYSTEM": "1",
        "GIT_CEILING_DIRECTORIES": str(repo.parent),          # never discover a parent repository
        "HOME": empty_home, "USERPROFILE": empty_home, "XDG_CONFIG_HOME": empty_home,
        "APPDATA": empty_home, "LOCALAPPDATA": empty_home,
    })
    if git_dir:
        env["GIT_DIR"] = git_dir
        env["GIT_WORK_TREE"] = str(repo)
    try:
        try:
            proc = await asyncio.create_subprocess_exec(
                exe, *SAFE_CONFIG, "-C", str(repo), *argv, stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, env=env)
        except OSError as e:
            return 127, "", f"could not start git: {e}"
        try:
            out, errb = await asyncio.wait_for(proc.communicate(), TIMEOUT_S)
        except asyncio.TimeoutError:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
            return 124, "", f"git timed out after {TIMEOUT_S}s"
    finally:
        shutil.rmtree(empty_home, ignore_errors=True)
    return proc.returncode or 0, out.decode("utf-8", "replace"), errb.decode("utf-8", "replace")


async def discover(repo: Path) -> tuple[dict | None, str | None]:
    """Ask git (config disabled, no parent discovery) which git dirs it will use for ``repo``."""
    code, out, err = await _run_git(["rev-parse", "--absolute-git-dir", "--git-common-dir", "--show-toplevel"], repo)
    if code != 0:
        if "not a git repository" in err or "not a git repository" in out:
            return None, f"{repo} is not a git repository (it must be the top folder of the repo)"
        return None, clean_echo(err.strip() or f"git exited with code {code}", 300)
    lines = [ln.strip() for ln in out.splitlines() if ln.strip()]
    if len(lines) < 3:
        return None, f"{repo} is not a usable git repository"
    gitdir = Path(lines[0])
    common = Path(lines[1])
    common = common if common.is_absolute() else (repo / common)
    if not _same(lines[2], repo):
        return None, (f"{repo} is not the top folder of a git repository (git reports {clean_echo(lines[2], 120)}); "
                      "point repo_path at the repo's top folder")
    return {"gitdir": gitdir, "common": common.resolve()}, None


async def git_local(action: object, repo_path: object = None, limit: object = None) -> dict:
    from hub.tools.web_fetch import mark_untrusted
    repo, err = resolve_repo(repo_path)
    if err:
        return {"ok": False, "error": err}
    argvs, err = build_argvs(action, limit)
    if err:
        return {"ok": False, "error": err}
    early = await asyncio.to_thread(scan_repo_config, repo)     # cheap pre-check of repo/.git (clear message first)
    if early:
        return {"ok": False, "error": early}
    info, err = await discover(repo)
    if err:
        return {"ok": False, "error": err}
    dirs = [info["gitdir"]] + ([info["common"]] if not _same(info["common"], info["gitdir"]) else [])
    refusal = await asyncio.to_thread(scan_repo_config, repo, dirs)
    if refusal:
        return {"ok": False, "error": refusal}
    pieces: list[str] = []
    for argv in argvs:
        code, out, errtxt = await _run_git(argv, repo, str(info["gitdir"]))
        if code != 0:
            return {"ok": False, "error": clean_echo(errtxt.strip() or f"git exited with code {code}", 300)}
        pieces.append(out.strip("\n"))
    text = "\n\n".join(p for p in pieces if p)
    truncated = len(text) > MAX_OUTPUT_CHARS
    result = {"ok": True, "action": action, "repo": str(repo),
              "output": (text[:MAX_OUTPUT_CHARS] or "(nothing to report: clean / empty)"),
              "truncated": truncated}
    return mark_untrusted(result, file_system.FILE_UNTRUSTED_NOTICE, "private")


TOOL_DEFINITIONS = [{"type": "function", "function": {
    "name": "git_local",
    "description": "Read-only look at a LOCAL git repository: status (changed files, branch), diff (uncommitted "
                   "changes), log (recent commits), branch (branches). Use for 'what's in git status for this repo', "
                   "'what changed', 'recent commits'. Never changes anything. For GitHub PRs/issues use `github`.",
    "parameters": {"type": "object", "properties": {
        "action": {"type": "string", "enum": list(ACTIONS)},
        "repo_path": {"type": "string", "description": "Folder of the repo, relative to the home folder. Omit for the IRIS repo."},
        "limit": {"type": "integer", "description": "Only for log: how many commits (default 15, max 50)"}},
        "required": ["action"]}}}]


async def run(name: str, args: dict, origin_device_id: str | None = None) -> dict:
    a = args if isinstance(args, dict) else {}
    return await git_local(a.get("action"), a.get("repo_path"), a.get("limit"))
