"""git_write (W4-a): local git WRITE tools - ``git_commit``, ``git_branch`` and their undo ``git_undo``.

These are the write counterpart of ``git_local`` and reuse its hardening unchanged (``SAFE_CONFIG``,
``scan_repo_config``, ``discover``, minimal env, empty HOME, no system/global config). A hostile repo must never make
git run a program, and a model-influenced call must never run a repo hook:

 * the repo must be the TOP folder of a plain repository: ``.git`` is a real directory (no ``gitdir:`` file, no linked
   worktree, no submodule checkout, no ``commondir``/alternates, no ``core.worktree``), inside the file sandbox
   (never the IRIS repo itself), not a protected path;
 * ``git_local.scan_repo_config`` refuses fsmonitor / sshCommand / aliases with ``!`` / filters / includes / drivers;
 * every call adds ``-c`` overrides on top of ``SAFE_CONFIG``: hooks path is a fresh EMPTY directory (hooks cannot run),
   ``commit.gpgsign=false``, no template, no editor, ``protocol.allow=never``, ``diff.external`` unset;
 * the argv is built from fixed templates: the model supplies only validated paths, a validated message and a validated
   branch name, always AFTER ``--`` (or as the value of ``-m``), with ``GIT_LITERAL_PATHSPECS=1`` (no pathspec magic).

Never done here: ``-A`` / globs, ``--amend``, ``--force``, ``--no-verify`` (hooks are disabled instead), signing, setting
``user.name`` / ``user.email`` (the identity comes from the repo's own config, else the owner's global ``[user]`` section,
read as text and handed over through the environment), commits on a detached HEAD or on a protected branch
(main / master / prod / staging / release*) unless the owner listed it, branch deletion by the model, and anything about
remotes (push / pull / fetch is W5).

Undo (``hub.autonomy.undo``): commit -> ``git_undo kind=commit`` runs ``git reset --soft <previous HEAD>`` only while HEAD
is still the commit we made (same parent, same message hash, same file list). branch create -> ``git_undo kind=branch``
deletes the branch only while it still points at the commit it was created on and is not checked out. switch ->
``git_undo kind=switch`` switches back. NOT COVERED (no inverse, said so in the result): the first commit of a repo
(no previous HEAD), a switch away from a detached HEAD, a ``list``. Undoing is an ordinary attended call that goes
through the gate like any other tool.

Commit messages and paths are third-party text: results are marked untrusted (source ``private``, strict gate).
"""
from __future__ import annotations

import asyncio
import fnmatch
import hashlib
import json
import logging
import os
import re
import secrets
import shutil
import subprocess
import tempfile
import threading
import time
from pathlib import Path

from hub.tools import file_system, git_local, policy_decl
from hub.tools.safe_env import build_minimal_env
from hub.tools.web_fetch import clean_echo, mark_untrusted

log = logging.getLogger("iris.git_write")

TIMEOUT_S = 30
MAX_PATHS = 50
MAX_PATH_CHARS = 400
MAX_MESSAGE_CHARS = 4000
MAX_NAME_CHARS = 100
MAX_OUTPUT = 4000
MAX_BRANCHES = 200
BRANCH_ACTIONS = ("list", "create", "switch")
UNDO_KINDS = ("commit", "branch", "switch")
PROTECTED_BRANCHES = ("main", "master", "prod", "staging", "release*")
_GLOBAL_CONFIG_MAX = 200_000
_SHA = re.compile(r"[0-9a-f]{40}")
_CTRL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f​-‏‪-‮⁠-⁯﻿]")
_PATH_BAD = re.compile(r"[\x00-\x1f\x7f-\x9f*?\[\]{}:\\\"<>|`$!]|^~|^-|^/")
_NAME_OK = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/+-]*")
_RESERVED_FIRST = frozenset({"head", "refs", "remotes", "origin", "tags", "heads"})
_REPO_REDIRECT = re.compile(r"(?im)^\s*(worktree|gitdir)\s*=")


# ------------------------------------------------------------------------------------------------ owner policy
def owner_allowed_branches() -> frozenset[str]:
    """Protected branch names the owner explicitly allowed commits on (setting ``git_write_allow_branches``, a list of
    exact names). Fails closed: an unknown setting / any error means none."""
    try:
        from hub import settings
        raw = settings.get("git_write_allow_branches")
    except Exception:  # noqa: BLE001 - not set up yet: nothing is allowed
        return frozenset()
    if isinstance(raw, str):        # registered as a JSON-list string setting (W6-00b)
        try:
            raw = json.loads(raw or "[]")
        except ValueError:
            return frozenset()
    if not isinstance(raw, (list, tuple)):
        return frozenset()
    return frozenset(str(x) for x in raw if isinstance(x, str))


def is_protected_branch(name: str) -> bool:
    low = name.lower()
    if name in owner_allowed_branches():
        return False
    return any(fnmatch.fnmatchcase(low, pat) for pat in PROTECTED_BRANCHES)


def _global_gitconfig_path() -> Path:
    return Path(os.environ.get("USERPROFILE") or os.path.expanduser("~")) / ".gitconfig"


def _global_identity() -> dict[str, str]:
    """``user.name`` / ``user.email`` from the owner's global gitconfig, parsed as TEXT only (the file is never given to
    git, so nothing else in it can execute). Empty on any problem."""
    out: dict[str, str] = {}
    try:
        p = _global_gitconfig_path()
        if not p.is_file() or p.stat().st_size > _GLOBAL_CONFIG_MAX:
            return out
        section = ""
        for raw in p.read_text(encoding="utf-8", errors="replace").splitlines():
            line = raw.strip()
            if line.startswith("["):
                section = line.strip("[] ").split()[0].lower() if line.strip("[] ") else ""
                continue
            if section != "user" or "=" not in line:
                continue
            key, _, val = line.partition("=")
            key, val = key.strip().lower(), val.strip().strip('"')
            if key in ("name", "email") and val and len(val) <= 200 and not _CTRL.search(val) and not any(c in val for c in "<>"):
                out.setdefault(key, val)
    except OSError:
        return {}
    return out


# ------------------------------------------------------------------------------------------------ git runner
def _build_env(repo: Path, git_dir: str | None, home: str, identity: dict[str, str] | None) -> dict[str, str]:
    env = build_minimal_env({
        "GIT_OPTIONAL_LOCKS": "0", "GIT_TERMINAL_PROMPT": "0", "GIT_PAGER": "cat", "LC_ALL": "C",
        "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": git_local._NULL, "GIT_ATTR_NOSYSTEM": "1",
        "GIT_CEILING_DIRECTORIES": str(repo.parent), "GIT_LITERAL_PATHSPECS": "1", "GIT_EDITOR": "false",
        "HOME": home, "USERPROFILE": home, "XDG_CONFIG_HOME": home, "APPDATA": home, "LOCALAPPDATA": home,
    })
    if git_dir:
        env["GIT_DIR"] = git_dir
        env["GIT_WORK_TREE"] = str(repo)
    if identity:
        for k, v in (("name", "NAME"), ("email", "EMAIL")):
            if identity.get(k):
                env[f"GIT_AUTHOR_{v}"] = env[f"GIT_COMMITTER_{v}"] = identity[k]
    return env


def _config_args(hooks_dir: str) -> list[str]:
    return [*git_local.SAFE_CONFIG, "-c", f"core.hooksPath={hooks_dir}", "-c", "commit.gpgsign=false",
            "-c", "tag.gpgsign=false", "-c", "commit.template=", "-c", "commit.verbose=false",
            "-c", "protocol.allow=never", "-c", "core.fsmonitor=false", "-c", "diff.external=",
            "-c", "core.editor=false", "-c", "advice.detachedHead=false", "-c", "core.autocrlf=false"]


def _git_sync(argv: list[str], repo: Path, git_dir: str | None, *, identity: dict[str, str] | None = None) -> tuple[int, str, str]:
    exe = git_local._git()
    if exe is None:
        return 127, "", git_local.INSTALL_HINT
    if not argv or not all(isinstance(a, str) and a and "\x00" not in a for a in argv):
        return 2, "", "empty or malformed git arguments"
    home = tempfile.mkdtemp(prefix="iris-git-home-")
    hooks = tempfile.mkdtemp(prefix="iris-git-nohooks-")           # an EMPTY directory: no hook can be found there
    try:
        env = _build_env(repo, git_dir, home, identity)
        try:
            p = subprocess.run([exe, *_config_args(hooks), "-C", str(repo), *argv], stdin=subprocess.DEVNULL,
                               capture_output=True, env=env, timeout=TIMEOUT_S, check=False)
        except subprocess.TimeoutExpired:
            return 124, "", f"git timed out after {TIMEOUT_S}s"
        except OSError as e:
            return 127, "", f"could not start git: {e}"
        return p.returncode, p.stdout.decode("utf-8", "replace"), p.stderr.decode("utf-8", "replace")
    finally:
        shutil.rmtree(home, ignore_errors=True)
        shutil.rmtree(hooks, ignore_errors=True)


async def _git(argv: list[str], ctx: "Repo", *, identity: dict[str, str] | None = None) -> tuple[int, str, str]:
    return await asyncio.to_thread(_git_sync, argv, ctx.path, ctx.git_dir, identity=identity)


class Repo:
    def __init__(self, path: Path, git_dir: str) -> None:
        self.path = path
        self.git_dir = git_dir


# ------------------------------------------------------------------------------------------------ repo validation
def _resolve_repo(repo_path: object) -> tuple[Path | None, str | None]:
    """Sandbox folder only (never the IRIS repo, never a protected location)."""
    if not isinstance(repo_path, str) or not repo_path.strip() or "\x00" in repo_path or _CTRL.search(repo_path):
        return None, "repo_path is required (a folder inside the home folder)"
    try:
        p = file_system._safe_path(repo_path.strip())
    except PermissionError as e:
        return None, clean_echo(str(e), 200)
    except (OSError, ValueError) as e:
        return None, f"invalid repo_path: {clean_echo(str(e), 120)}"
    if not p.is_dir():
        return None, "repo_path is not a folder"
    proj = git_local.PROJECT_ROOT
    if p == proj or proj in p.parents or p in proj.parents:
        return None, "git_commit / git_branch never write to the IRIS repository itself"
    return p, None


def _plain_git_dir(repo: Path) -> str | None:
    dot = repo / ".git"
    try:
        if dot.is_symlink() or not dot.is_dir():
            return "the repo's .git must be a real folder (gitdir files, worktrees, submodule checkouts and links are refused)"
        for extra in ("commondir", "worktrees", "objects/info/alternates"):
            if (dot / extra).exists():
                return f".git/{extra} is present (linked worktree or alternates); refusing"
        cfg = dot / "config"
        if cfg.is_file():
            text, err = git_local._read_small(cfg)
            if err:
                return err
            if _REPO_REDIRECT.search(text or ""):
                return "the repo config redirects the work tree (core.worktree / gitdir); refusing"
    except OSError as e:
        return f"cannot inspect .git: {clean_echo(str(e), 120)}"
    return None


async def prepare(repo_path: object) -> tuple[Repo | None, str | None]:
    repo, err = _resolve_repo(repo_path)
    if err:
        return None, err
    err = await asyncio.to_thread(_plain_git_dir, repo)
    if err:
        return None, err
    early = await asyncio.to_thread(git_local.scan_repo_config, repo)
    if early:
        return None, early
    info, err = await git_local.discover(repo)
    if err:
        return None, err
    if not git_local._same(info["gitdir"], repo / ".git") or not git_local._same(info["common"], repo / ".git"):
        return None, "git does not use this folder's own .git directory; refusing"
    refusal = await asyncio.to_thread(git_local.scan_repo_config, repo, [info["gitdir"]])
    if refusal:
        return None, refusal
    return Repo(repo, str(info["gitdir"])), None


def _prepare_sync(repo_path: object) -> Repo | None:
    """Same checks, blocking (the undo capture adapter is synchronous). None when anything is off."""
    repo, err = _resolve_repo(repo_path)
    if err or _plain_git_dir(repo) or git_local.scan_repo_config(repo):
        return None
    code, out, _ = _git_sync(["rev-parse", "--absolute-git-dir", "--git-common-dir", "--show-toplevel"], repo, None)
    lines = [x.strip() for x in out.splitlines() if x.strip()]
    if code != 0 or len(lines) < 3 or not git_local._same(lines[2], repo) or not git_local._same(lines[0], repo / ".git"):
        return None
    common = Path(lines[1])
    if not git_local._same(common if common.is_absolute() else repo / common, repo / ".git"):
        return None
    if git_local.scan_repo_config(repo, [Path(lines[0])]):
        return None
    return Repo(repo, lines[0])


def _state_busy(ctx: Repo) -> str | None:
    gd = Path(ctx.git_dir)
    for name in ("MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "rebase-merge", "rebase-apply", "BISECT_LOG"):
        if (gd / name).exists():
            return f"the repo is in the middle of an operation ({name.replace('_', ' ').lower()}); finish it yourself first"
    return None


# ------------------------------------------------------------------------------------------------ validation
def validate_message(message: object) -> tuple[str | None, str | None]:
    if not isinstance(message, str):
        return None, "message must be text"
    msg = message.replace("\r\n", "\n").strip()
    if not msg:
        return None, "message must not be empty"
    if len(msg) > MAX_MESSAGE_CHARS:
        return None, f"message is too long (max {MAX_MESSAGE_CHARS} characters)"
    if _CTRL.search(msg.replace("\n", "").replace("\t", "")):
        return None, "message contains control or invisible characters"
    return msg, None


def validate_branch_name(name: object) -> tuple[str | None, str | None]:
    if not isinstance(name, str) or not name:
        return None, "name is required"
    if len(name) > MAX_NAME_CHARS:
        return None, "branch name is too long"
    if name != name.strip() or not _NAME_OK.fullmatch(name):
        return None, "branch names may use letters, digits and . _ / + - only, and must start with a letter or digit"
    bad = ("..", "//", "@{", ".lock/", "/.", "\\")
    if any(b in name for b in bad) or name.endswith(("/", ".", ".lock")) or name == "@":
        return None, "invalid branch name"
    if any(part.startswith(".") or part.endswith(".lock") for part in name.split("/")):
        return None, "invalid branch name"
    if name.split("/")[0].lower() in _RESERVED_FIRST:
        return None, "that branch name is reserved (HEAD, refs, remotes, origin, tags)"
    return name, None


def validate_paths(ctx: Repo, paths: object) -> tuple[list[str] | None, str | None]:
    """Repo-relative POSIX file paths: no glob / pathspec magic, no traversal, no .git, no links, no secrets."""
    if not isinstance(paths, list) or not paths:
        return None, "paths must be a non-empty list of files to commit (never everything: list each file)"
    if len(paths) > MAX_PATHS:
        return None, f"too many paths (max {MAX_PATHS})"
    root = ctx.path
    out: list[str] = []
    for raw in paths:
        if not isinstance(raw, str) or not raw.strip() or raw != raw.strip():
            return None, "every path must be a non-empty text value"
        if len(raw) > MAX_PATH_CHARS or _PATH_BAD.search(raw) or _CTRL.search(raw):
            return None, f"path not allowed: {clean_echo(raw, 80)!r}"
        rel = raw.replace("\\", "/")
        parts = rel.split("/")
        if any(p in ("", ".", "..") or p.lower().rstrip(". ") in (".git", ".gitmodules") or p.lower().startswith("git~")
               for p in parts):
            return None, f"path not allowed: {clean_echo(raw, 80)!r}"
        cur = root
        for i, part in enumerate(parts):
            cur = cur / part
            if cur.is_symlink():
                return None, f"path goes through a link (refused): {clean_echo(raw, 80)!r}"
            if i < len(parts) - 1 and (cur / ".git").exists():
                return None, f"path is inside a nested repository / submodule: {clean_echo(raw, 80)!r}"
        try:
            real = cur.resolve()
            real.relative_to(root.resolve())
        except (OSError, ValueError):
            return None, f"path is outside the repo: {clean_echo(raw, 80)!r}"
        if file_system.is_protected(real):
            return None, f"path is a protected location: {clean_echo(raw, 80)!r}"
        if cur.is_dir():
            return None, f"{clean_echo(raw, 80)!r} is a folder; list the individual files"
        if rel in out:
            continue
        out.append(rel)
    return out, None


# ------------------------------------------------------------------------------------------------ small helpers
async def _out(ctx: Repo, argv: list[str]) -> str | None:
    code, out, _ = await _git(argv, ctx)
    return out.strip() if code == 0 else None


async def _current_branch(ctx: Repo) -> str | None:
    code, out, _ = await _git(["symbolic-ref", "-q", "--short", "HEAD"], ctx)
    return out.strip() if code == 0 and out.strip() else None


async def _head(ctx: Repo) -> str | None:
    h = await _out(ctx, ["rev-parse", "-q", "--verify", "HEAD^{commit}"])
    return h if h and _SHA.fullmatch(h) else None


def _fail(msg: str) -> dict:
    return {"ok": False, "error": clean_echo(msg, 300)}


def _mark(result: dict) -> dict:
    return mark_untrusted(result, file_system.FILE_UNTRUSTED_NOTICE, "private")


def _msg_hash(msg: str) -> str:
    return hashlib.sha256(msg.encode("utf-8")).hexdigest()[:24]


def _first_line(text: str, n: int = 100) -> str:
    return clean_echo((text.strip().splitlines() or [""])[0], n)


# ------------------------------------------------------------------------------------------------ git_commit
async def git_commit(repo_path: object, paths: object, message: object) -> dict:
    msg, err = validate_message(message)
    if err:
        return _fail(err)
    ctx, err = await prepare(repo_path)
    if err:
        return _fail(err)
    rels, err = validate_paths(ctx, paths)
    if err:
        return _fail(err)
    busy = _state_busy(ctx)
    if busy:
        return _fail(busy)
    branch = await _current_branch(ctx)
    if branch is None:
        return _fail("HEAD is detached: switch to a branch first (git_branch) before committing")
    if is_protected_branch(branch):
        return _fail(f"'{clean_echo(branch, 60)}' is a protected branch; commit on a feature branch (git_branch create) "
                     "or ask the owner to allow it")
    prev = await _head(ctx)
    local = {}
    for key in ("name", "email"):
        code, out, _ = await _git(["config", "--local", f"user.{key}"], ctx)
        if code == 0 and out.strip():
            local[key] = out.strip()
    glob = _global_identity()
    identity = {k: glob[k] for k in ("name", "email") if k not in local and k in glob}
    if not ({**glob, **local}.get("name") and {**glob, **local}.get("email")):
        return _fail("no git user.name / user.email is configured for this repo; set it yourself (IRIS never sets it)")
    code, out, _ = await _git(["diff", "--cached", "--name-only", "-z"], ctx)
    if code != 0:
        return _fail("could not read the staging area")
    already = {x for x in out.split("\0") if x}
    extra = already - set(rels)
    if extra:
        return _fail(f"{len(extra)} other file(s) are already staged ({clean_echo(sorted(extra)[0], 60)}...); "
                     "unstage them yourself first so only the listed files are committed")
    for rel in rels:
        if not os.path.lexists(ctx.path / rel):
            code, out, _ = await _git(["ls-files", "--", rel], ctx)
            if code != 0 or not out.strip():
                return _fail(f"{clean_echo(rel, 80)!r} does not exist and is not tracked")
    code, _, e = await _git(["add", "--all", "--", *rels], ctx)
    if code != 0:
        return _fail(f"git add failed: {e.strip() or code}")
    code, out, _ = await _git(["diff", "--cached", "--name-only", "-z"], ctx)
    staged = {x for x in out.split("\0") if x}
    if code != 0 or not staged:
        await _git(["reset", "-q", "--", *rels], ctx)
        return _fail("nothing to commit: the listed files have no changes")
    if staged - set(rels):
        await _git(["reset", "-q", "--", *rels], ctx)
        return _fail("the staging area contains files that were not listed; nothing was committed")
    code, out, e = await _git(["commit", "--no-gpg-sign", "--cleanup=whitespace", "-m", msg], ctx, identity=identity)
    if code != 0:
        await _git(["reset", "-q", "--", *rels], ctx)
        return _fail(f"git commit failed: {e.strip() or out.strip() or code}")
    new = await _head(ctx)
    if prev and new:
        _arm("commit", ctx, _msg_hash(msg), {"head": new})
    res = {"ok": True, "commit": new, "branch": branch, "files": sorted(staged)[:MAX_PATHS],
           "subject": _first_line(msg),
           "undo": "available: git reset --soft to the previous HEAD" if prev else "not covered: first commit of the repo"}
    return _mark(res)


# ------------------------------------------------------------------------------------------------ git_branch
async def git_branch(repo_path: object, action: object, name: object = None) -> dict:
    if action in ("delete", "remove", "rm", "prune") or (isinstance(action, str) and "delete" in action.lower()):
        return _fail("deleting branches is not allowed here (do it yourself)")
    if action not in BRANCH_ACTIONS:
        return _fail("action must be one of: " + ", ".join(BRANCH_ACTIONS) + " (no remotes, push, pull or fetch)")
    ctx, err = await prepare(repo_path)
    if err:
        return _fail(err)
    cur = await _current_branch(ctx)
    if action == "list":
        code, out, e = await _git(["for-each-ref", "--format=%(refname:short) %(objectname:short)", "refs/heads"], ctx)
        if code != 0:
            return _fail(f"git failed: {e.strip() or code}")
        rows = [ln.strip() for ln in out.splitlines() if ln.strip()][:MAX_BRANCHES]
        return _mark({"ok": True, "action": "list", "current": cur or "(detached HEAD)", "branches": rows})
    nm, err = validate_branch_name(name)
    if err:
        return _fail(err)
    busy = _state_busy(ctx)
    if busy:
        return _fail(busy)
    exists = (await _git(["show-ref", "--verify", "--quiet", f"refs/heads/{nm}"], ctx))[0] == 0
    ok_ref = (await _git(["check-ref-format", "--branch", nm], ctx))[0] == 0
    if not ok_ref:
        return _fail("invalid branch name")
    if action == "create":
        if exists:
            return _fail("a branch with that name already exists")
        tip = await _head(ctx)
        if tip is None:
            return _fail("the repo has no commits yet; make a first commit before creating branches")
        code, _, e = await _git(["branch", "--no-track", "--", nm], ctx)
        if code != 0:
            return _fail(f"git branch failed: {e.strip() or code}")
        _arm("branch", ctx, nm, {})
        return _mark({"ok": True, "action": "create", "name": nm, "at": tip, "current": cur or "(detached HEAD)",
                      "undo": "available: delete the new branch while it is untouched"})
    # switch
    if not exists:
        return _fail("no such local branch (git_branch only switches to existing local branches)")
    if cur == nm:
        return _mark({"ok": True, "action": "switch", "name": nm, "note": "already on this branch"})
    prior = await _head(ctx)
    asked = bool(await asyncio.to_thread(_switch_ask_reason_sync, ctx, nm))
    code, _, e = await _git(["switch", "--no-guess", "--no-recurse-submodules", nm], ctx)
    if code != 0:
        return _fail(f"git switch failed (local changes in the way?): {e.strip() or code}")
    if cur and not asked:
        _arm("switch", ctx, nm, {"head": await _head(ctx)})
    return _mark({"ok": True, "action": "switch", "name": nm, "from": cur or "(detached HEAD)", "at": prior,
                  "undo": ("not covered: previous HEAD was detached" if not cur else
                           "not covered: a switch to a protected branch or with local changes asks first and is not journaled"
                           if asked else "available: switch back")})


def _switch_ask_reason_sync(ctx: "Repo", name: str) -> str | None:
    """L1: a switch to a protected branch name, or with uncommitted tracked changes, needs a card."""
    if is_protected_branch(name):
        return f"switches to the protected branch '{clean_echo(name, 60)}'"
    code, out, _ = _git_sync(["status", "--porcelain", "--untracked-files=no"], ctx.path, ctx.git_dir)
    if code != 0:
        return "could not check whether the work tree has uncommitted changes"
    if out.strip():
        return "switches branch while the work tree has uncommitted changes"
    return None


def _assess_branch(args: dict) -> "tuple[str, str] | None":
    """Args-derived risk for git_branch: only a risky ``switch`` asks (never raises)."""
    try:
        if not isinstance(args, dict) or args.get("action") != "switch":
            return None
        nm, err = validate_branch_name(args.get("name"))
        if err:
            return None
        ctx = _prepare_sync(args.get("repo_path"))
        if ctx is None:
            return None
        why = _switch_ask_reason_sync(ctx, nm)
        return ("destructive", why) if why else None
    except Exception:  # noqa: BLE001 - an assessor bug must not open the gate; asking is the safe side
        return "destructive", "could not assess this branch switch"


# ------------------------------------------------------------------------------------------------ undo records
# M1 (SA-W4): ``git_undo`` takes ONLY a hub-issued record id. The real arguments live here, in memory, keyed by an
# unguessable id that never reaches the model (the journal row holds it, the tool results do not). A record is created
# by the undo capture adapter BEFORE the original call, ARMED by the original call when it succeeds (with the state it
# left behind), single use, expires after 24 h, bound to the repo path, and dead the moment HEAD / the branch moved.
UNDO_TTL_S = 24 * 3600
MAX_UNDO_RECORDS = 200
_RECORDS: dict[str, dict] = {}
_REC_LOCK = threading.Lock()


def _now() -> float:
    return time.time()


def _new_record(kind: str, ctx: "Repo", match: str, fields: dict) -> str:
    rid = "gu_" + secrets.token_urlsafe(32)
    now = _now()
    with _REC_LOCK:
        for k in [k for k, r in _RECORDS.items() if r["expires"] <= now]:
            _RECORDS.pop(k, None)
        while len(_RECORDS) >= MAX_UNDO_RECORDS:
            _RECORDS.pop(next(iter(_RECORDS)), None)
        _RECORDS[rid] = {"kind": kind, "repo": str(ctx.path), "match": match, "fields": dict(fields), "armed": False,
                         "post": {}, "expires": now + UNDO_TTL_S}
    return rid


def _arm(kind: str, ctx: "Repo", match: str, post: dict) -> None:
    """The original call succeeded: arm the newest unarmed record that was captured for exactly this call."""
    with _REC_LOCK:
        for rid in reversed(list(_RECORDS)):
            r = _RECORDS[rid]
            if not r["armed"] and r["kind"] == kind and r["repo"] == str(ctx.path) and r["match"] == match:
                r["armed"], r["post"] = True, dict(post)
                return


def _take_record(rid: object) -> tuple[dict | None, str | None]:
    """Single use: the record is removed here, whatever happens next."""
    if not isinstance(rid, str) or not rid.startswith("gu_") or len(rid) > 80:
        return None, "git_undo needs the id of an undo record issued by IRIS; it does not take any other arguments"
    with _REC_LOCK:
        r = _RECORDS.pop(rid, None)
    if r is None:
        return None, "unknown, already used, or expired undo record; nothing was changed"
    if r["expires"] <= _now():
        return None, "that undo record has expired; nothing was changed"
    if not r["armed"]:
        return None, "the original git action did not complete; there is nothing to undo"
    return r, None


def _peek_record(rid: object) -> dict | None:
    if not isinstance(rid, str):
        return None
    with _REC_LOCK:
        r = _RECORDS.get(rid)
        return dict(r) if r else None


def _assess_undo(args: dict) -> "tuple[str, str]":
    """git_undo always asks; the card says exactly what will be reverted (read from the hub-side record only)."""
    rec = _peek_record(args.get("record_id")) if isinstance(args, dict) else None
    if rec is None or not rec["armed"]:
        return "destructive", ("reverses a git change in a repo (no valid undo record was issued by IRIS: this will be "
                               "refused unless the record is still valid)")
    f, repo = rec["fields"], clean_echo(Path(rec["repo"]).name, 60)
    if rec["kind"] == "commit":
        what = (f"undo the commit '{clean_echo(str(f.get('subject', '')), 60)}' in {repo}: soft reset to "
                f"{str(f.get('restore_head', ''))[:10]} (files: {', '.join(clean_echo(x, 40) for x in f.get('files', [])[:5])}; "
                "your working files stay as they are)")
    elif rec["kind"] == "branch":
        what = f"delete the branch '{clean_echo(str(f.get('name')), 60)}' in {repo} (created by IRIS, untouched since)"
    else:
        what = f"switch {repo} back from '{clean_echo(str(f.get('name')), 60)}' to '{clean_echo(str(f.get('back_to')), 60)}'"
    return "destructive", what


# ------------------------------------------------------------------------------------------------ git_undo
async def git_undo(record_id: object = None, **extra: object) -> dict:
    """The inverse of git_commit / git_branch. Takes ONLY the id of a hub-issued undo record (M1): any other argument is
    refused, the real arguments come from the hub-side record, which is single use, expires, is bound to the repo and
    dies when HEAD / the branch moved. Every check is repeated against the live repo."""
    if any(v is not None for v in extra.values()):
        _take_record(record_id)                                   # a forged call burns the record it names
        return _fail("git_undo accepts only an undo record id issued by IRIS; the other arguments were refused")
    rec, err = _take_record(record_id)
    if err or rec is None:
        return _fail(err or "no undo record")
    kind, a = rec["kind"], rec["fields"]
    if kind not in UNDO_KINDS:
        return _fail("kind must be commit, branch or switch")
    ctx, err = await prepare(a.get("repo_path"))
    if err:
        return _fail(err)
    if str(ctx.path) != rec["repo"]:
        return _fail("the undo record belongs to a different repo; not undoing")
    busy = _state_busy(ctx)
    if busy:
        return _fail(busy)
    cur = await _current_branch(ctx)
    head = await _head(ctx)
    if kind == "commit":
        prev, mh, files = a.get("restore_head"), a.get("message_hash"), a.get("files")
        if not (isinstance(prev, str) and _SHA.fullmatch(prev) and isinstance(mh, str) and isinstance(files, list)):
            return _fail("undo information is incomplete")
        if cur is None or head is None:
            return _fail("HEAD is detached or empty; not undoing")
        if head != rec["post"].get("head") or cur != a.get("branch"):
            return _fail("HEAD has moved since that commit (or is not the commit IRIS made); not undoing")
        parent = await _out(ctx, ["rev-parse", "-q", "--verify", "HEAD^"])
        body = await _out(ctx, ["log", "-1", "--format=%B"])
        changed = await _out(ctx, ["diff-tree", "--no-commit-id", "--name-only", "-r", "--no-renames", "HEAD"])
        if (parent != prev or body is None or _msg_hash(body.strip()) != mh
                or not set(x for x in (changed or "").splitlines() if x) <= set(str(f) for f in files)
                or not changed):
            return _fail("HEAD has moved since that commit (or is not the commit IRIS made); not undoing")
        code, _, e = await _git(["reset", "--soft", prev], ctx)
        if code != 0:
            return _fail(f"git reset failed: {e.strip() or code}")
        return {"ok": True, "undone": "commit", "head": prev}
    if kind == "branch":
        nm, tip = a.get("name"), a.get("tip")
        nm, err = validate_branch_name(nm)
        if err or not (isinstance(tip, str) and _SHA.fullmatch(tip)):
            return _fail("undo information is incomplete")
        if cur == nm:
            return _fail("that branch is checked out; not deleting it")
        code, _, e = await _git(["update-ref", "-d", f"refs/heads/{nm}", tip], ctx)     # compare-and-delete: only at tip
        if code != 0:
            return _fail("the branch has moved or no longer exists; not deleting it")
        return {"ok": True, "undone": "branch", "name": nm}
    nm, back = a.get("name"), a.get("back_to")                                     # switch
    nm, err = validate_branch_name(nm)
    back, err2 = validate_branch_name(back)
    if err or err2:
        return _fail("undo information is incomplete")
    if cur != nm:
        return _fail("the current branch is no longer the one IRIS switched to; not switching back")
    if head != rec["post"].get("head"):
        return _fail("the branch has moved since IRIS switched to it; not switching back")
    if (await _git(["show-ref", "--verify", "--quiet", f"refs/heads/{back}"], ctx))[0] != 0:
        return _fail("the previous branch no longer exists")
    code, _, e = await _git(["switch", "--no-guess", "--no-recurse-submodules", back], ctx)
    if code != 0:
        return _fail(f"git switch failed: {e.strip() or code}")
    return {"ok": True, "undone": "switch", "name": back}


# ------------------------------------------------------------------------------------------------ undo capture
def _inv_git_commit(args: dict, device: str | None) -> dict | None:
    if args.get("target_device"):
        return None
    msg, err = validate_message(args.get("message"))
    ctx = _prepare_sync(args.get("repo_path")) if not err else None
    if ctx is None:
        return None
    code, out, _ = _git_sync(["rev-parse", "-q", "--verify", "HEAD^{commit}"], ctx.path, ctx.git_dir)
    prev = out.strip()
    if code != 0 or not _SHA.fullmatch(prev):
        return None                                   # first commit of a repo: NOT COVERED
    rels, err = validate_paths(ctx, args.get("paths"))
    if err:
        return None
    branch = _git_sync(["symbolic-ref", "-q", "--short", "HEAD"], ctx.path, ctx.git_dir)[1].strip()
    rid = _new_record("commit", ctx, _msg_hash(msg),
                      {"repo_path": args["repo_path"], "restore_head": prev, "message_hash": _msg_hash(msg),
                       "files": sorted(rels), "branch": branch, "subject": _first_line(msg)})
    return {"pre_state": {"head": prev},
            "inverse": {"tool": "git_undo", "window_min": 1440, "args": {"record_id": rid}}}


def _inv_git_branch(args: dict, device: str | None) -> dict | None:
    if args.get("target_device") or args.get("action") not in ("create", "switch"):
        return None
    nm, err = validate_branch_name(args.get("name"))
    ctx = _prepare_sync(args.get("repo_path")) if not err else None
    if ctx is None:
        return None
    code, out, _ = _git_sync(["rev-parse", "-q", "--verify", "HEAD^{commit}"], ctx.path, ctx.git_dir)
    head = out.strip()
    if code != 0 or not _SHA.fullmatch(head):
        return None
    if args["action"] == "create":
        rid = _new_record("branch", ctx, nm, {"repo_path": args["repo_path"], "name": nm, "tip": head})
        return {"pre_state": {"head": head},
                "inverse": {"tool": "git_undo", "window_min": 1440, "args": {"record_id": rid}}}
    code, out, _ = _git_sync(["symbolic-ref", "-q", "--short", "HEAD"], ctx.path, ctx.git_dir)
    prior = out.strip()
    if code != 0 or not prior or prior == nm or validate_branch_name(prior)[1]:
        return None                                   # detached start: NOT COVERED
    if _switch_ask_reason_sync(ctx, nm):
        return None                                   # such a switch always asks, so it has no journaled inverse
    rid = _new_record("switch", ctx, nm, {"repo_path": args["repo_path"], "name": nm, "back_to": prior})
    return {"pre_state": {"branch": prior},
            "inverse": {"tool": "git_undo", "window_min": 1440, "args": {"record_id": rid}}}


def _register_undo() -> None:
    try:
        from hub.autonomy import undo
        undo.register_inverse("git_commit", _inv_git_commit)
        undo.register_inverse("git_branch", _inv_git_branch)
    except Exception:  # noqa: BLE001 - without the undo facility the tools simply have no inverse
        log.warning("git_write: could not register undo inverses", exc_info=True)


# ------------------------------------------------------------------------------------------------ tool plumbing
TOOL_DEFINITIONS = [
    {"type": "function", "function": {
        "name": "git_commit",
        "description": "Commit named files in a LOCAL git repo inside the home folder. Stages ONLY the listed files "
                       "(never everything), uses the repo's own git identity, never amends, signs, force-pushes or "
                       "skips checks, and refuses on a detached HEAD or a protected branch (main/master/prod/staging/"
                       "release*). Repo hooks do not run. Needs approval when content from the web/files/email is in "
                       "play. Undoable. No push (that is separate).",
        "parameters": {"type": "object", "properties": {
            "repo_path": {"type": "string", "description": "Top folder of the repo, relative to the home folder"},
            "paths": {"type": "array", "items": {"type": "string"},
                      "description": "Repo-relative files to commit, one entry per file (no folders, no wildcards)"},
            "message": {"type": "string", "description": "Commit message (plain text, at most 4000 characters)"}},
            "required": ["repo_path", "paths", "message"]}}},
    {"type": "function", "function": {
        "name": "git_branch",
        "description": "List, create or switch LOCAL git branches in a repo inside the home folder. Create makes a new "
                       "branch at the current commit; switch moves to an existing local branch (git refuses if local "
                       "changes are in the way). Never deletes, never touches remotes (no push/pull/fetch). Undoable.",
        "parameters": {"type": "object", "properties": {
            "repo_path": {"type": "string", "description": "Top folder of the repo, relative to the home folder"},
            "action": {"type": "string", "enum": list(BRANCH_ACTIONS)},
            "name": {"type": "string", "description": "Branch name (for create / switch)"}},
            "required": ["repo_path", "action"]}}},
    {"type": "function", "function": {
        "name": "git_undo",
        "description": "Internal (the undo window only; hidden from the model): reverses a git_commit, a branch create or "
                       "a switch. Takes only a record id issued by IRIS, always asks, single use, refuses if the repo "
                       "has moved.",
        "parameters": {"type": "object", "properties": {"record_id": {"type": "string"}},
                       "required": ["record_id"]}}},
]


async def run(name: str, args: dict, origin_device_id: str | None = None) -> dict:
    a = args if isinstance(args, dict) else {}
    try:
        if name == "git_commit":
            return await git_commit(a.get("repo_path"), a.get("paths"), a.get("message"))
        if name == "git_branch":
            return await git_branch(a.get("repo_path"), a.get("action"), a.get("name"))
        if name == "git_undo":
            return await git_undo(a.get("record_id"), **{k: v for k, v in a.items() if k != "record_id"})
    except Exception as e:  # noqa: BLE001 - never raise into the agent loop
        log.warning("git_write %s failed: %s", name, type(e).__name__)
        return _fail(f"{name} failed: {type(e).__name__}")
    return _fail(f"unknown git tool '{name}'")


for _name in ("git_commit", "git_branch", "git_undo"):
    policy_decl.declare(_name, policy_decl.ToolPolicy(
        policy="gated", egress="local", domain="exec",
        static_assess={"git_undo": _assess_undo, "git_branch": _assess_branch}.get(_name),
        runs_on="hub machine (local git, hooks disabled, repo inside the file sandbox)",
        result_taint="private" if _name != "git_undo" else "-"))
_register_undo()
