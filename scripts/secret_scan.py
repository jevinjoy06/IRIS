#!/usr/bin/env python
"""Secret scan for release gates and CI.

    python scripts/secret_scan.py [--range A..B] [--tree]

Default scans the lines ADDED by ``--range`` (a git diff); ``--tree`` scans every tracked file.
Also fails when a file that must never be committed is tracked (.env, config.json, *.db, keys).
Exit 0 clean, 1 findings. Findings print file:line and the rule, never the secret itself.

Standard library only.
"""
from __future__ import annotations

import argparse
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

RULES: list[tuple[str, re.Pattern[str]]] = [
    ("private key block", re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH |DSA |PGP )?PRIVATE KEY")),
    ("AWS access key id", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
    ("GitHub token", re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr|github_pat)_[A-Za-z0-9_]{30,}\b")),
    ("OpenAI/Anthropic style key", re.compile(r"\bsk-(?:ant-)?[A-Za-z0-9_\-]{32,}\b")),
    ("Slack token", re.compile(r"\bxox[abprs]-[A-Za-z0-9\-]{10,}\b")),
    ("Google API key", re.compile(r"\bAIza[0-9A-Za-z_\-]{35}\b")),
    ("hard-coded token assignment",
     re.compile(r"""(?i)\b(?:iris_token|api[_-]?key|secret|passw(?:or)?d|client_secret|hub_token)\b\s*[:=]\s*['"]?[A-Za-z0-9_\-+/=]{24,}['"]?""")),
]
# Lines that are obviously placeholders/tests.
ALLOW = re.compile(r"(?i)(example|placeholder|changeme|your[_-]|<.*>|xxxx|test|fake|dummy|\$\{|os\.environ|getenv|token_urlsafe)")

FORBIDDEN_TRACKED = [
    re.compile(r"(^|/)\.env$"), re.compile(r"(^|/)\.env\.(?!template|example)"),
    re.compile(r"^hub/iris\.db"), re.compile(r"\.db$"), re.compile(r"\.(pem|pfx|p12|key)$"),
    re.compile(r"^voice/config\.json$"), re.compile(r"^clients/[^/]+/config\.json$"),
    re.compile(r"^hub/mcp\.json$"), re.compile(r"\.oauth_secret$"),
    re.compile(r"(^|/)(local_owner\.key|local_owner_link\.txt|hub_signing\.(key|pub))$"), re.compile(r"\.bak-"),
]
SKIP_FILES = re.compile(r"(^|/)(node_modules|dist|tests?|e2e|docs)/|\.(png|jpg|ico|onnx|bin|zip|lock|svg)$|^scripts/secret_scan\.py$|requirements\.lock\.txt$")


def _git(repo: Path, *args: str) -> str:
    r = subprocess.run(["git", *args], cwd=repo, capture_output=True, text=True, encoding="utf-8", errors="replace")
    if r.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {r.stderr.strip()}")
    return r.stdout


def scan_text(path: str, lines: list[tuple[int, str]]) -> list[str]:
    out = []
    for no, line in lines:
        for name, rx in RULES:
            if rx.search(line) and not ALLOW.search(line):
                out.append(f"{path}:{no}: {name}")
                break
    return out


def scan_diff(repo: Path, rng: str) -> list[str]:
    """Findings among lines added in ``rng`` (e.g. ``prod..staging``)."""
    diff = _git(repo, "diff", "--unified=0", "--no-color", rng)
    findings: list[str] = []
    path, lineno, buf = "", 0, []

    def flush():
        if path and not SKIP_FILES.search(path):
            findings.extend(scan_text(path, buf))

    for raw in diff.splitlines():
        if raw.startswith("+++ "):
            flush()
            buf = []
            path = raw[6:] if raw.startswith("+++ b/") else ""
        elif raw.startswith("@@"):
            m = re.search(r"\+(\d+)", raw)
            lineno = int(m.group(1)) if m else 0
        elif raw.startswith("+") and not raw.startswith("+++"):
            buf.append((lineno, raw[1:]))
            lineno += 1
    flush()
    return findings


def scan_tree(repo: Path) -> list[str]:
    findings: list[str] = []
    for f in _git(repo, "ls-files").splitlines():
        if SKIP_FILES.search(f):
            continue
        try:
            text = (repo / f).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        findings.extend(scan_text(f, list(enumerate(text.splitlines(), 1))))
    return findings


def forbidden_tracked(repo: Path, rev: str | None = None) -> list[str]:
    files = _git(repo, "ls-tree", "-r", "--name-only", rev).splitlines() if rev else _git(repo, "ls-files").splitlines()
    return [f"{f}: must never be committed" for f in files if any(rx.search(f) for rx in FORBIDDEN_TRACKED)]


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--range", help="git range whose added lines are scanned, e.g. origin/prod..HEAD")
    ap.add_argument("--tree", action="store_true", help="scan every tracked file instead")
    ap.add_argument("--repo", default=str(ROOT))
    a = ap.parse_args(argv)
    repo = Path(a.repo)
    findings = forbidden_tracked(repo)
    if a.tree or not a.range:
        findings += scan_tree(repo)
    else:
        findings += scan_diff(repo, a.range)
    for f in findings:
        print(f)
    print(f"secret scan: {'FAIL' if findings else 'clean'} ({len(findings)} finding(s))")
    return 1 if findings else 0


if __name__ == "__main__":
    sys.exit(main())
