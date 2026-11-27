#!/usr/bin/env python3
"""Classify a change so docs-only PRs skip the heavy CI jobs (the `changes` job in _gates.yml).

    python scripts/ci_changes.py <base-sha> <head-sha>        # writes code/client/hub/docs_only to $GITHUB_OUTPUT (or stdout)

Fail-safe: if the diff cannot be computed (new branch, force push, shallow clone) everything runs. Never skips for
anything under .github/, scripts/, hub/, tests/, packaging/, clients/, voice/, requirements files or lock files.
"""
from __future__ import annotations

import os
import re
import subprocess
import sys

DOC_ONLY = re.compile(r"^(docs/.*|.*\.md|LICENSE.*|\.gitignore)$")
CLIENT = re.compile(r"^(clients/laptop/|package(-lock)?\.json$|packaging/)")
HUB = re.compile(r"^(hub/|voice/|scripts/|tests/|requirements.*\.txt$|pytest\.ini$|ruff\.toml$)")


def classify(files: list[str] | None) -> dict[str, str]:
    """None = unknown diff = run everything."""
    if not files:
        return {"code": "true", "client": "true", "hub": "true", "docs_only": "false"}
    docs_only = all(DOC_ONLY.match(f) for f in files)
    return {"code": str(not docs_only).lower(), "client": str(any(CLIENT.match(f) for f in files) or not docs_only).lower(),
            "hub": str(any(HUB.match(f) for f in files) or not docs_only).lower(), "docs_only": str(docs_only).lower()}


def changed_files(base: str, head: str) -> list[str] | None:
    if not base or set(base) == {"0"}:
        return None
    r = subprocess.run(["git", "diff", "--name-only", f"{base}...{head}"], capture_output=True, text=True)
    return r.stdout.split() if r.returncode == 0 else None


def main(argv: list[str]) -> int:
    base, head = (argv + ["", "HEAD"])[:2]
    out = classify(changed_files(base, head))
    text = "".join(f"{k}={v}\n" for k, v in out.items())
    target = os.environ.get("GITHUB_OUTPUT")
    if target:
        with open(target, "a", encoding="utf-8") as f:
            f.write(text)
    print(text, end="")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
