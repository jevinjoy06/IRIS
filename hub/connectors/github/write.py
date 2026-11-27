"""GitHub WRITE actions through the `gh` CLI (every call asks the user first).

Safety model
* The model never supplies argv. It names an ``action`` from a fixed table plus typed fields; we build the argv
  ourselves, run it without a shell, and re-check the final argv against a strict per-subcommand allowlist
  (``check_argv``). ``gh api``, ``--admin``, ``--auto``, ``--force`` and anything not listed are unreachable.
* Free text (comment/PR/issue body, release notes) never goes on the command line: it is fed on stdin
  (``--body-file -``), so it cannot be parsed as a flag and cannot reach a shell. Titles go as ``--title=<text>``.
* Every write is risk class ``outbound`` (merge and release: ``destructive``), so it always asks, even under a
  standing "allow for this task" and in autonomous mode. The approval card (``summarize``) shows the COMPLETE
  text; oversized text is refused rather than truncated.
* Results are third-party text (gh echoes URLs and server messages): flagged untrusted, source 'private'.
* No token is ever read or logged here: ``gh`` owns its own credentials.
"""
from __future__ import annotations

import asyncio
import logging
import os
import re
import time
from collections import deque

from hub.tools import github_read
from hub.tools.http_request import visible
from hub.tools.web_fetch import clean_echo, mark_untrusted

log = logging.getLogger("iris.connectors.github")

ACTIONS = ("pr_comment", "pr_review", "pr_create", "pr_merge", "issue_create", "issue_comment", "issue_close",
           "issue_reopen", "issue_label", "run_rerun", "release_create")
REVIEW_EVENTS = ("comment", "approve", "request_changes")
MERGE_METHODS = ("squash", "merge", "rebase")
CLOSE_REASONS = ("completed", "not_planned")

MAX_BODY = 8000          # the card shows it all, so over-long text is refused
MAX_TITLE = 200
MAX_LABELS = 10
LABEL_RE = re.compile(r"^[\w][\w .:/-]{0,49}$", re.ASCII)
BRANCH_RE = re.compile(r"^(?:[\w.-]{1,39}:)?[\w][\w./-]{0,99}$", re.ASCII)
TAG_RE = re.compile(r"^[\w][\w.+-]{0,79}$", re.ASCII)
RUN_ID_RE = re.compile(r"^\d{1,15}$")
TIMEOUT_S = 45
WRITES_PER_HOUR = 20

# subcommand -> flags allowed with it ("=" flags carry their value in the same argv item).
_ALLOWED: dict[tuple[str, str], frozenset[str]] = {
    ("pr", "comment"): frozenset({"--repo", "--body-file"}),
    ("pr", "review"): frozenset({"--repo", "--body-file", "--comment", "--approve", "--request-changes"}),
    ("pr", "create"): frozenset({"--repo", "--title", "--body-file", "--base", "--head", "--draft"}),
    ("pr", "merge"): frozenset({"--repo", "--squash", "--merge", "--rebase"}),
    ("issue", "create"): frozenset({"--repo", "--title", "--body-file", "--label"}),
    ("issue", "comment"): frozenset({"--repo", "--body-file"}),
    ("issue", "close"): frozenset({"--repo", "--reason"}),
    ("issue", "reopen"): frozenset({"--repo"}),
    ("issue", "edit"): frozenset({"--repo", "--add-label", "--remove-label"}),
    ("run", "rerun"): frozenset({"--repo", "--failed"}),
    ("release", "create"): frozenset({"--repo", "--title", "--notes-file", "--draft", "--prerelease"}),
}
_NO_VALUE = frozenset({"--comment", "--approve", "--request-changes", "--draft", "--prerelease", "--squash",
                       "--merge", "--rebase", "--failed"})

_recent: deque[float] = deque()
_now = time.monotonic


class WriteError(Exception):
    """Expected, user-facing validation failure."""


def _text(value: object, what: str, *, required: bool, limit: int, multiline: bool) -> str | None:
    if value in (None, ""):
        if required:
            raise WriteError(f"{what} is required")
        return None
    if not isinstance(value, str):
        raise WriteError(f"{what} must be text")
    if "\x00" in value:
        raise WriteError(f"{what} contains a NUL byte")
    if len(value) > limit:
        raise WriteError(f"{what} is too long ({len(value)} characters; max {limit}); "
                         "it must fit in full on the approval card")
    if not multiline and re.search(r"[\r\n]", value):
        raise WriteError(f"{what} must be a single line")
    if not value.strip():
        if required:
            raise WriteError(f"{what} is required")
        return None
    return value


STRICT_REPO = re.compile(r"^[\w.-]+/[\w.-]+$", re.ASCII)


def allowed_repos() -> list[str]:
    """Repos the owner enabled for writing (connector config ``allowed_repos``). Empty = no allowlist: every
    write still asks, with the repo shown prominently. Failure to read the config means 'no allowlist'
    (the ask remains), never 'allow'."""
    try:
        from hub.connectors import configstore
        from hub.connectors.github import MANIFEST
        raw = configstore.get_value(MANIFEST, "allowed_repos", [])
    except Exception as e:  # noqa: BLE001
        log.debug("allowed_repos unavailable: %s", type(e).__name__)
        return []
    return [r.strip().lower() for r in raw if isinstance(r, str) and STRICT_REPO.match(r.strip())]         if isinstance(raw, list) else []


def _repo(raw: object) -> str:
    if isinstance(raw, str) and raw != raw.strip():
        raise WriteError("repo must be exactly 'owner/name' with no surrounding whitespace")
    repo, err = github_read.validate_repo(raw)
    if err or not repo or not STRICT_REPO.match(repo):
        raise WriteError(err or "repo is required, as 'owner/name' (ASCII letters, digits, . _ -)")
    allow = allowed_repos()
    if allow and repo.lower() not in allow:
        raise WriteError(f"{repo} is not one of the repositories you enabled for IRIS to write to "
                         f"({', '.join(allow)}). Add it in the GitHub connector settings first.")
    return repo


def _num(raw: object, what: str = "number") -> int:
    n, err = github_read._number(raw)
    if err or n is None:
        raise WriteError(f"{what} must be a positive whole number")
    return n


def _labels(raw: object) -> list[str]:
    if raw in (None, "", []):
        return []
    items = [s.strip() for s in raw.split(",")] if isinstance(raw, str) else raw
    if not isinstance(items, list) or len(items) > MAX_LABELS:
        raise WriteError(f"labels must be a list of at most {MAX_LABELS} names")
    out = []
    for it in items:
        if not isinstance(it, str) or not LABEL_RE.match(it.strip()):
            raise WriteError(f"invalid label {clean_echo(it, 40)!r} (letters, digits, space, . : / _ - only)")
        out.append(it.strip())
    return out


def _bool(raw: object) -> bool:
    return raw is True or (isinstance(raw, str) and raw.strip().lower() in ("true", "yes", "1"))


def _branch(what: str, v: object) -> str:
    if not isinstance(v, str) or not BRANCH_RE.match(v) or ".." in v or v.endswith(("/", ".lock")):
        raise WriteError(f"{what} must be a branch name (letters, digits, . _ - /; optional 'owner:' prefix on head)")
    return v


def plan(args: dict) -> dict:
    """Validate the request and return ``{argv, stdin, fields}``; raises WriteError. ``argv`` excludes the
    executable. ``fields`` is what the approval card shows."""
    if not isinstance(args, dict):
        raise WriteError("arguments must be an object")
    action = args.get("action")
    if action not in ACTIONS:
        raise WriteError("action must be one of: " + ", ".join(ACTIONS))
    repo = _repo(args.get("repo"))
    R = ["--repo", repo]
    f: dict = {"action": action, "repo": repo}
    stdin: str | None = None

    if action == "pr_comment":
        f["number"] = n = _num(args.get("number"))
        stdin = f["body"] = _text(args.get("body"), "body", required=True, limit=MAX_BODY, multiline=True)
        argv = ["pr", "comment", str(n), *R, "--body-file", "-"]
    elif action == "pr_review":
        f["number"] = n = _num(args.get("number"))
        ev = str(args.get("event") or "").strip().lower().replace("-", "_")
        if ev not in REVIEW_EVENTS:
            raise WriteError("event must be one of: " + ", ".join(REVIEW_EVENTS))
        f["event"] = ev
        body = _text(args.get("body"), "body", required=ev != "approve", limit=MAX_BODY, multiline=True)
        argv = ["pr", "review", str(n), *R, "--" + ev.replace("_", "-")]
        if body:
            f["body"] = stdin = body
            argv += ["--body-file", "-"]
    elif action == "pr_create":
        f["title"] = t = _text(args.get("title"), "title", required=True, limit=MAX_TITLE, multiline=False)
        stdin = f["body"] = _text(args.get("body"), "body", required=True, limit=MAX_BODY, multiline=True)
        f["base"], f["head"] = base, head = _branch("base", args.get("base")), _branch("head", args.get("head"))
        f["draft"] = _bool(args.get("draft"))
        argv = ["pr", "create", *R, f"--title={t}", "--body-file", "-", "--base", base, "--head", head]
        if f["draft"]:
            argv.append("--draft")
    elif action == "pr_merge":
        f["number"] = n = _num(args.get("number"))
        m = str(args.get("method") or "squash").strip().lower()
        if m not in MERGE_METHODS:
            raise WriteError("method must be one of: " + ", ".join(MERGE_METHODS))
        f["method"] = m
        argv = ["pr", "merge", str(n), *R, "--" + m]
    elif action == "issue_create":
        f["title"] = t = _text(args.get("title"), "title", required=True, limit=MAX_TITLE, multiline=False)
        stdin = f["body"] = _text(args.get("body"), "body", required=False, limit=MAX_BODY, multiline=True) or ""
        f["labels"] = labels = _labels(args.get("labels"))
        argv = ["issue", "create", *R, f"--title={t}", "--body-file", "-"]
        argv += [f"--label={lb}" for lb in labels]
    elif action == "issue_comment":
        f["number"] = n = _num(args.get("number"))
        stdin = f["body"] = _text(args.get("body"), "body", required=True, limit=MAX_BODY, multiline=True)
        argv = ["issue", "comment", str(n), *R, "--body-file", "-"]
    elif action in ("issue_close", "issue_reopen"):
        f["number"] = n = _num(args.get("number"))
        argv = ["issue", "close" if action == "issue_close" else "reopen", str(n), *R]
        if action == "issue_close" and args.get("reason") not in (None, ""):
            reason = str(args["reason"]).strip().lower().replace(" ", "_")
            if reason not in CLOSE_REASONS:
                raise WriteError("reason must be 'completed' or 'not_planned'")
            f["reason"] = reason
            argv.append("--reason=" + ("not planned" if reason == "not_planned" else "completed"))
    elif action == "issue_label":
        f["number"] = n = _num(args.get("number"))
        f["add"], f["remove"] = _labels(args.get("add")), _labels(args.get("remove"))
        if not f["add"] and not f["remove"]:
            raise WriteError("give labels to add and/or remove")
        argv = ["issue", "edit", str(n), *R]
        argv += [f"--add-label={x}" for x in f["add"]] + [f"--remove-label={x}" for x in f["remove"]]
    elif action == "run_rerun":
        rid = str(args.get("run_id") or "").strip().lstrip("#")
        if not RUN_ID_RE.match(rid):
            raise WriteError("run_id must be a numeric workflow run id")
        f["run_id"], f["failed_only"] = rid, _bool(args.get("failed_only"))
        argv = ["run", "rerun", rid, *R] + (["--failed"] if f["failed_only"] else [])
    else:  # release_create
        tag = args.get("tag")
        if not isinstance(tag, str) or not TAG_RE.match(tag):
            raise WriteError("tag must look like v1.2.3 (letters, digits, . _ + -)")
        f["tag"] = tag
        f["title"] = t = _text(args.get("title"), "title", required=False, limit=MAX_TITLE, multiline=False) or tag
        stdin = f["body"] = _text(args.get("body"), "body", required=True, limit=MAX_BODY, multiline=True)
        f["draft"] = args.get("draft") is None or _bool(args.get("draft"))      # drafts unless told otherwise
        f["prerelease"] = _bool(args.get("prerelease"))
        argv = ["release", "create", tag, *R, f"--title={t}", "--notes-file", "-"]
        if f["draft"]:
            argv.append("--draft")
        if f["prerelease"]:
            argv.append("--prerelease")
    problem = check_argv(argv)
    if problem:
        raise WriteError(problem)
    return {"argv": argv, "stdin": stdin, "fields": f}


def check_argv(argv: list[str]) -> str | None:
    """Defence in depth: refuse anything that is not exactly one allowlisted write call."""
    if not argv or not all(isinstance(a, str) and a and "\x00" not in a for a in argv):
        return "empty or malformed gh arguments"
    flags = _ALLOWED.get((argv[0], argv[1]) if len(argv) > 1 else ("", ""))
    if flags is None:
        return f"gh {' '.join(argv[:2])} is not an allowed write command"
    rest, i, positional = argv[2:], 0, 0
    while i < len(rest):
        item = rest[i]
        if item.startswith("-"):
            name, eq, _val = item.partition("=")
            if name not in flags:
                return f"gh flag {name} is not allowed"
            if name in _NO_VALUE:
                if eq:
                    return f"gh flag {name} takes no value"
                i += 1
            elif eq:
                i += 1
            else:
                if i + 1 >= len(rest):
                    return f"gh flag {name} needs a value"
                val = rest[i + 1]
                if name == "--repo" and github_read.validate_repo(val)[1]:
                    return "invalid repo"
                if name in ("--body-file", "--notes-file") and val != "-":
                    return "text must be passed on stdin only"
                if name in ("--base", "--head") and not BRANCH_RE.match(val):
                    return f"invalid {name[2:]}"
                if name == "--title":
                    return "title must use the --title=<text> form"
                i += 2
        else:
            positional += 1
            if positional > 1 or not (item.isdigit() or TAG_RE.match(item)):
                return "unexpected gh argument"
            i += 1
    return None


def assess(args: dict) -> tuple[str, str]:
    """(risk class, reason). Writes always ask; merge and release are 'destructive' (cannot be undone from
    IRIS). Never returns 'none'."""
    a = args if isinstance(args, dict) else {}
    action, repo = a.get("action"), clean_echo(a.get("repo"), 60)
    if action == "pr_merge":
        return "destructive", f"merges a pull request into the base branch of {repo}"
    if action == "release_create":
        return "destructive", f"publishes a release on {repo} (visible to everyone with access)"
    if action == "run_rerun":
        return "outbound", f"re-runs CI on {repo} (uses your Actions minutes)"
    return "outbound", f"posts to GitHub ({repo}) as you; others will see it"


def _line(label: str, value: object) -> str:
    return f"{label}: {visible(str(value))}"


def summarize(args: dict) -> str:
    """Approval-card text: the COMPLETE action. Invisible/bidi characters are made visible, nothing is truncated."""
    try:
        p = plan(args)
    except WriteError as e:
        return f"github_write (invalid request, nothing will be sent): {visible(str(e))}"
    f = p["fields"]
    note = "" if allowed_repos() else "  (no allowlist set: check this is the right repository)"
    lines = [f"REPOSITORY: {visible(f['repo'])}{note}",
             f"ACTION: {f['action'].replace('_', ' ')}"]
    for key in ("number", "run_id", "tag", "title", "event", "method", "base", "head", "reason"):
        if key in f:
            lines.append(_line(key, f[key]))
    for key in ("draft", "prerelease", "failed_only"):
        if f.get(key):
            lines.append(f"{key}: yes")
    for key in ("labels", "add", "remove"):
        if f.get(key):
            lines.append(_line(key, ", ".join(f[key])))
    if f.get("body"):
        lines += ["Text (complete):", visible(f["body"])]
    if isinstance(args, dict):
        # Supplied arguments this action does not use: show them in full (nothing hidden) and say they are not sent.
        extra = [k for k in args if k not in f and k not in ("action", "repo") and args[k] not in (None, "", [], False)]
        for k in extra:
            lines.append(f"(not used by this action, NOT sent) {visible(str(k))}: {visible(str(args[k]))}")
    return "\n".join(lines)


def log_summary(args: dict) -> str:
    """Persistable twin of ``summarize``: no body or title text, only shape."""
    a = args if isinstance(args, dict) else {}
    body = a.get("body")
    n = f" #{a['number']}" if a.get("number") not in (None, "") else ""
    size = f" (text {len(body)} chars)" if isinstance(body, str) else ""
    return visible(f"github_write {clean_echo(a.get('action'), 20)} {clean_echo(a.get('repo'), 80)}{n}{size}")


def loggable_args(args: dict) -> dict:
    out = dict(args) if isinstance(args, dict) else {}
    for k in ("body", "title"):
        if isinstance(out.get(k), str):
            out[k] = f"[{len(out[k])} chars]"
    return out


def _launcher() -> list[str] | None:
    exe = github_read._gh_path()
    return [exe] if exe else None


async def _exec(argv: list[str], stdin: str | None) -> tuple[int, str, str]:
    base = _launcher()
    if base is None:
        raise FileNotFoundError("gh")
    env = {**os.environ, "GH_PROMPT_DISABLED": "1", "NO_COLOR": "1", "GH_NO_UPDATE_NOTIFIER": "1", "GH_PAGER": "cat"}
    proc = await asyncio.create_subprocess_exec(
        *base, *argv, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE, env=env, cwd=github_read._cwd())
    try:
        out, err = await asyncio.wait_for(
            proc.communicate(stdin.encode("utf-8") if stdin is not None else b""), TIMEOUT_S)
    except asyncio.TimeoutError:
        try:
            proc.kill()
        except ProcessLookupError:
            pass
        raise
    return proc.returncode or 0, out.decode("utf-8", "replace"), err.decode("utf-8", "replace")


def _rate_ok() -> bool:
    now = _now()
    while _recent and now - _recent[0] > 3600:
        _recent.popleft()
    return len(_recent) < WRITES_PER_HOUR


def _safe(text: str, limit: int = 300) -> str:
    from hub import logs
    return clean_echo(str(logs.redact(text)).strip(), limit)


async def github_write(args: dict) -> dict:
    """Run one approved write. The agent runner has already shown ``summarize`` and obtained a yes."""
    try:
        p = plan(args)
    except WriteError as e:
        return {"ok": False, "error": str(e)}
    if not _rate_ok():
        return {"ok": False, "error": f"GitHub write limit reached ({WRITES_PER_HOUR} per hour); try again later"}
    _recent.append(_now())
    try:
        code, out, err = await _exec(p["argv"], p["stdin"])
    except FileNotFoundError:
        return {"ok": False, "error": f"GitHub CLI (gh) is not installed; {github_read.INSTALL_HINT}"}
    except asyncio.TimeoutError:
        return {"ok": False, "error": f"gh took longer than {TIMEOUT_S}s; check GitHub before retrying"}
    except OSError as e:
        return {"ok": False, "error": f"could not run gh: {e}"}
    if code != 0:
        low = err.lower()
        if "auth login" in low or "not logged in" in low or "gh_token" in low:
            return {"ok": False, "error": f"GitHub CLI is not signed in; {github_read.AUTH_HINT}"}
        if "scope" in low or "403" in low or "permission" in low or "resource not accessible" in low:
            return mark_untrusted({"ok": False, "detail": _safe(err),
                                   "error": "GitHub refused: the signed-in token lacks permission for this action "
                                            "(re-run: gh auth refresh -s repo)"}, source="private")
        return mark_untrusted({"ok": False, "error": _safe(err) or f"gh exited with code {code}"}, source="private")
    return mark_untrusted({"ok": True, "action": p["fields"]["action"], "repo": p["fields"]["repo"],
                           "result": _safe(out, 500)}, source="private")
