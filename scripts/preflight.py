#!/usr/bin/env python
"""Release-readiness preflight. Read-only: it never changes the repo.

    python scripts/preflight.py [--repo PATH] [--no-audit] [--json]

Checks: no secrets or private files tracked, .gitignore covers config.json / .env, tests exist,
release docs exist (LICENSE, PRIVACY, CHANGELOG), and an npm audit / pip-audit summary.
Exit 0 when nothing FAILs (WARN and SKIP do not fail), 1 otherwise. Standard library only.
A missing LICENSE is a WARN: choosing one is an owner decision (docs/plans/USER-DECISIONS.md).
"""
from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))
import secret_scan  # noqa: E402

PASS, WARN, FAIL, SKIP = "PASS", "WARN", "FAIL", "SKIP"
# Paths that must be git-ignored (checked with git check-ignore).
IGNORE_PATHS = ["hub/.env", "clients/laptop/config.json", "voice/config.json"]


def _run(cmd: list[str], cwd: Path, timeout: int = 180) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, encoding="utf-8",
                          errors="replace", timeout=timeout)


def check_secrets(repo: Path) -> tuple[str, str]:
    try:
        findings = secret_scan.forbidden_tracked(repo) + secret_scan.scan_tree(repo)
    except RuntimeError as e:
        return FAIL, f"could not list tracked files: {e}"
    if findings:
        return FAIL, f"{len(findings)} finding(s), first: {findings[0]}"
    return PASS, "no secrets or private files tracked"


def check_gitignore(repo: Path) -> tuple[str, str]:
    missing = [p for p in IGNORE_PATHS if _run(["git", "check-ignore", "-q", p], repo).returncode != 0]
    if missing:
        return FAIL, "not git-ignored: " + ", ".join(missing)
    return PASS, "config.json / .env paths are git-ignored"


def check_tests(repo: Path) -> tuple[str, str]:
    py = list((repo / "tests").glob("test_*.py")) if (repo / "tests").is_dir() else []
    js = list((repo / "clients/laptop/test").glob("*.test.mjs"))
    if not py:
        return FAIL, "no tests/test_*.py found"
    if not js:
        return WARN, f"{len(py)} python test files, no client tests"
    return PASS, f"{len(py)} python test files, {len(js)} client test files"


def check_docs(repo: Path) -> list[tuple[str, str, str]]:
    out = []
    for name, paths, sev in [
        ("license", ["LICENSE", "LICENSE.md", "LICENSE.txt"], WARN),
        ("privacy", ["PRIVACY.md", "docs/PRIVACY.md"], FAIL),
        ("changelog", ["CHANGELOG.md"], FAIL),
    ]:
        found = [p for p in paths if (repo / p).is_file()]
        if found:
            out.append((name, PASS, found[0]))
        else:
            note = " (owner decision pending: docs/plans/USER-DECISIONS.md)" if name == "license" else ""
            out.append((name, sev, f"missing{note}"))
    return out


def summarize_npm(report: dict) -> tuple[str, str]:
    v = (report.get("metadata") or {}).get("vulnerabilities") or {}
    detail = ", ".join(f"{k}={v.get(k, 0)}" for k in ("critical", "high", "moderate", "low"))
    return (FAIL if v.get("critical", 0) or v.get("high", 0) else PASS), f"npm audit: {detail}"


def summarize_pip(report: dict | list) -> tuple[str, str]:
    deps = report.get("dependencies", []) if isinstance(report, dict) else report
    vulnerable = [d for d in deps if d.get("vulns")]
    n = sum(len(d["vulns"]) for d in vulnerable)
    return (FAIL if vulnerable else PASS), f"pip-audit: {n} known vulnerabilit{'y' if n == 1 else 'ies'} in {len(vulnerable)} package(s)"


def check_npm_audit(repo: Path) -> tuple[str, str]:
    pkg = repo / "clients/laptop"
    if not (pkg / "package-lock.json").is_file():
        return SKIP, "npm audit: no package-lock.json"
    npm = shutil.which("npm")
    if not npm:
        return SKIP, "npm audit: npm not installed"
    try:
        r = _run([npm, "audit", "--json", "--package-lock-only"], pkg)
        return summarize_npm(json.loads(r.stdout))
    except (OSError, subprocess.TimeoutExpired, json.JSONDecodeError) as e:
        return WARN, f"npm audit could not run (offline?): {type(e).__name__}"


def check_pip_audit(repo: Path) -> tuple[str, str]:
    lock = repo / "hub/requirements.lock.txt"
    if not lock.is_file():
        return SKIP, "pip-audit: no hub/requirements.lock.txt"
    try:
        r = _run([sys.executable, "-m", "pip_audit", "-r", str(lock), "--no-deps", "--disable-pip",
                  "-f", "json"], repo, timeout=300)
        if "No module named pip_audit" in r.stderr:
            return SKIP, "pip-audit: not installed (pip install pip-audit)"
        return summarize_pip(json.loads(r.stdout))
    except (OSError, subprocess.TimeoutExpired, json.JSONDecodeError) as e:
        return WARN, f"pip-audit could not run (offline?): {type(e).__name__}"


def run_checks(repo: Path, audit: bool = True) -> list[tuple[str, str, str]]:
    rows = [("secrets", *check_secrets(repo)), ("gitignore", *check_gitignore(repo)),
            ("tests", *check_tests(repo)), *check_docs(repo)]
    if audit:
        rows += [("npm-audit", *check_npm_audit(repo)), ("pip-audit", *check_pip_audit(repo))]
    return rows


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--repo", default=str(ROOT))
    ap.add_argument("--no-audit", action="store_true", help="skip the network audits")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)
    rows = run_checks(Path(a.repo), audit=not a.no_audit)
    if a.json:
        print(json.dumps([{"check": n, "status": s, "detail": d} for n, s, d in rows], indent=2))
    else:
        for n, s, d in rows:
            print(f"[{s:<4}] {n:<10} {d}")
    failed = [n for n, s, _ in rows if s == FAIL]
    print(f"preflight: {'NOT READY' if failed else 'ready'}" + (f" ({', '.join(failed)})" if failed else ""))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
