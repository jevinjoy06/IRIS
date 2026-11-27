"""github: read-only GitHub status via the `gh` CLI.

The model never supplies argv. It picks an ``action`` from a fixed set and
optionally a ``repo`` (``owner/name``, regex-validated) and an issue/PR/run
``number`` (bounded int). We build the argv ourselves from a fixed table, run it
without a shell, and re-check the final argv against an allowlist of read-only
subcommands (``gh pr list|view``, ``gh issue list|view``, ``gh run list|view``,
``gh repo view``, ``gh status``). ``gh api`` and everything that writes are not
reachable. Issue/PR bodies are third-party text (an injection vector), so every
result is flagged untrusted with source 'private' (strict gate).
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import shutil
from pathlib import Path

from hub.tools.safe_env import build_minimal_env
from hub.tools.web_fetch import clean_echo, mark_untrusted

log = logging.getLogger("iris.github")

ACTIONS = ("repo_status", "prs", "issues", "checks", "notifications")
REPO_RE = re.compile(r"[\w.-]{1,100}/[\w.-]{1,100}", re.ASCII)
STATES = ("open", "closed", "merged", "all")
MAX_OUTPUT_CHARS = 20_000
MAX_NUMBER = 10_000_000
LIST_LIMIT = 20
TIMEOUT_S = 25
AUTH_HINT = "run: gh auth login"
INSTALL_HINT = "install the GitHub CLI (https://cli.github.com) then run: gh auth login"

# The ONLY gh subcommands that may ever be executed.
ALLOWED_SUBCOMMANDS = frozenset({
    ("pr", "list"), ("pr", "view"), ("issue", "list"), ("issue", "view"),
    ("run", "list"), ("run", "view"), ("repo", "view"), ("status",),
})
# Flags we ever pass (the model supplies none of them).
ALLOWED_FLAGS = frozenset({"--repo", "--json", "--limit", "--state"})

_FIELDS = {
    ("repo", "view"): "nameWithOwner,description,visibility,defaultBranchRef,pushedAt,stargazerCount,url,isArchived",
    ("pr", "list"): "number,title,state,isDraft,author,headRefName,updatedAt,url",
    ("pr", "view"): "number,title,state,isDraft,author,body,headRefName,baseRefName,mergeable,reviewDecision,statusCheckRollup,url",
    ("issue", "list"): "number,title,state,author,labels,updatedAt,url",
    ("issue", "view"): "number,title,state,author,labels,body,comments,url",
    ("run", "list"): "databaseId,name,displayTitle,status,conclusion,headBranch,event,createdAt,url",
    ("run", "view"): "databaseId,name,displayTitle,status,conclusion,headBranch,jobs,url",
}


def validate_repo(repo: object) -> tuple[str | None, str | None]:
    """(repo, error). Empty/None means 'the repo of the hub's working directory'."""
    if repo in (None, ""):
        return None, None
    if not isinstance(repo, str):
        return None, "repo must be a string like 'owner/name'"
    text = repo.strip()
    if not REPO_RE.fullmatch(text) or any(set(part) <= {"."} or part.startswith("-") for part in text.split("/")):
        return None, "repo must look like 'owner/name' (letters, digits, '.', '_' and '-' only)"
    return text, None


def _number(value: object) -> tuple[int | None, str | None]:
    if value in (None, ""):
        return None, None
    if isinstance(value, bool):
        return None, "number must be a positive whole number"
    try:
        n = int(str(value).strip().lstrip("#"))
    except ValueError:
        return None, "number must be a positive whole number"
    if not 1 <= n <= MAX_NUMBER:
        return None, "number must be a positive whole number"
    return n, None


def build_argv(action: object, repo: object = None, number: object = None,
               state: object = None) -> tuple[list[str] | None, str | None]:
    """The gh argv (after the executable) for a request, or an error string."""
    if action not in ACTIONS:
        return None, "action must be one of: " + ", ".join(ACTIONS)
    repo_s, err = validate_repo(repo)
    if err:
        return None, err
    num, err = _number(number)
    if err:
        return None, err
    st = None
    if state not in (None, ""):
        st = str(state).strip().lower()
        if st not in STATES:
            return None, "state must be one of: " + ", ".join(STATES)
    repo_args = ["--repo", repo_s] if repo_s else []

    if action == "notifications":
        return ["status"], None
    if action == "repo_status":
        sub: tuple[str, ...] = ("repo", "view")
        argv = [*sub, *([repo_s] if repo_s else []), "--json", _FIELDS[sub]]
    else:
        noun = {"prs": "pr", "issues": "issue", "checks": "run"}[action]
        if num is not None:
            sub = (noun, "view")
            argv = [*sub, str(num), *repo_args, "--json", _FIELDS[sub]]
        else:
            sub = (noun, "list")
            argv = [*sub, *repo_args, "--json", _FIELDS[sub], "--limit", str(LIST_LIMIT)]
            if st and noun != "run":
                argv += ["--state", st]
    return argv, None


def check_argv(argv: list[str]) -> str | None:
    """Defence in depth: refuse anything that is not an allowlisted read-only call."""
    if not argv or not all(isinstance(a, str) and a and "\x00" not in a for a in argv):
        return "empty or malformed gh arguments"
    n = 1 if argv[0] == "status" else 2
    if tuple(argv[:n]) not in ALLOWED_SUBCOMMANDS:
        return f"gh {' '.join(argv[:n])} is not an allowed read-only command"
    rest = argv[n:]
    i = 0
    while i < len(rest):
        item = rest[i]
        if item.startswith("-"):
            if item not in ALLOWED_FLAGS or i + 1 >= len(rest):
                return f"gh flag {item} is not allowed"
            if item == "--repo" and validate_repo(rest[i + 1])[1]:
                return "invalid repo"
            i += 2
        else:
            if item.startswith("-") or not (item.isdigit() or REPO_RE.fullmatch(item)):
                return "unexpected gh argument"
            i += 1
    return None


def _gh_path() -> str | None:
    return shutil.which("gh")


def _cwd() -> str:
    return str(Path(__file__).resolve().parent.parent.parent)


async def _run_gh(argv: list[str]) -> tuple[int, str, str]:
    exe = _gh_path()
    if exe is None:
        raise FileNotFoundError("gh")
    # QW-01: minimal allowlist, not a full os.environ copy — `gh` only needs PATH/HOME-ish
    # plumbing plus its own stored credentials (~/.config/gh), never the hub's secrets.
    env = build_minimal_env({"GH_PROMPT_DISABLED": "1", "NO_COLOR": "1", "GH_NO_UPDATE_NOTIFIER": "1",
                             "GH_PAGER": "cat"})
    proc = await asyncio.create_subprocess_exec(
        exe, *argv, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE, env=env, cwd=_cwd())
    try:
        out, err = await asyncio.wait_for(proc.communicate(), TIMEOUT_S)
    except asyncio.TimeoutError:
        try:
            proc.kill()
        except ProcessLookupError:
            pass
        raise
    return proc.returncode or 0, out.decode("utf-8", "replace"), err.decode("utf-8", "replace")


def _cap(value, limit: int = MAX_OUTPUT_CHARS):
    text = json.dumps(value, ensure_ascii=False)
    if len(text) <= limit:
        return value, False
    return text[:limit], True


async def github(action: object, repo: object = None, number: object = None, state: object = None) -> dict:
    """Read-only GitHub lookup. Always returns a dict with ``ok``; third-party text in
    the result is flagged untrusted (source 'private')."""
    argv, err = build_argv(action, repo, number, state)
    if err or argv is None:
        return {"ok": False, "error": err or "invalid request"}
    bad = check_argv(argv)
    if bad:
        return {"ok": False, "error": bad}
    try:
        code, out, errtxt = await _run_gh(argv)
    except FileNotFoundError:
        return {"ok": False, "error": f"GitHub CLI (gh) is not installed; {INSTALL_HINT}"}
    except asyncio.TimeoutError:
        return {"ok": False, "error": f"gh took longer than {TIMEOUT_S}s"}
    except OSError as e:
        return {"ok": False, "error": f"could not run gh: {e}"}
    if code != 0:
        low = errtxt.lower()
        if "auth login" in low or "not logged in" in low or "authentication" in low or "gh_token" in low:
            return {"ok": False, "error": f"GitHub CLI is not signed in; {AUTH_HINT}"}
        msg = clean_echo(errtxt.strip() or f"gh exited with code {code}", 300)
        return mark_untrusted({"ok": False, "error": msg}, source="private")
    if argv[0] == "status":
        text, truncated = out.strip(), False
        if len(text) > MAX_OUTPUT_CHARS:
            text, truncated = text[:MAX_OUTPUT_CHARS], True
        return mark_untrusted({"ok": True, "action": action, "text": text, "truncated": truncated},
                              source="private")
    try:
        data = json.loads(out)
    except json.JSONDecodeError:
        return {"ok": False, "error": "gh returned output that is not JSON: " + clean_echo(out, 120)}
    data, truncated = _cap(data)
    return mark_untrusted({"ok": True, "action": action, "repo": repo or None, "data": data,
                           "truncated": truncated}, source="private")
