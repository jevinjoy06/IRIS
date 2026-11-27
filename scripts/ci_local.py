"""Run the CI gates locally, no GitHub needed.

    python scripts/ci_local.py              # lint + tools doc check + pytest
    python scripts/ci_local.py --fast       # lint + tools doc check only
    python scripts/ci_local.py --pytest-args "-x -q tests/test_trace.py"

Each step runs as a child with an explicit, minimal environment (no hub secrets) and prints PASS/FAIL;
the exit code is non-zero if any step failed. A missing optional tool (ruff) is reported as SKIP.
"""
from __future__ import annotations

import argparse
import importlib.util
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from hub.tools.safe_env import build_minimal_env  # noqa: E402


def steps(fast: bool, pytest_args: str) -> list[tuple[str, list[str] | None, str]]:
    py = sys.executable
    out: list[tuple[str, list[str] | None, str]] = []
    if importlib.util.find_spec("ruff") is not None:
        out.append(("lint (ruff.toml)", [py, "-m", "ruff", "check", "hub", "scripts", "tests"], ""))
    else:
        out.append(("lint (ruff.toml)", None, "ruff not installed: python -m pip install -r requirements-dev.txt"))
    out.append(("docs/TOOLS.md is current", [py, "scripts/tools_doc.py", "--check"], ""))
    out.append(("every tool is classified (risk, egress, domain)", [py, "scripts/tools_inventory.py", "--summary"], ""))
    if shutil.which("node"):
        out.append(("owner-language lint (jargon)", ["node", "scripts/jargon_lint.mjs"], ""))
    else:
        out.append(("owner-language lint (jargon)", None, "node not installed"))
    if not fast:
        args = shlex.split(pytest_args) if pytest_args else ["-q", "-p", "no:cacheprovider"]
        if importlib.util.find_spec("xdist") is not None and not pytest_args:
            args += ["-n", "auto"]
        out.append(("pytest", [py, "-m", "pytest", *args], ""))
    return out


ROUTE_WATCHED = ("hub/agent/triage.py", "hub/agent/webneed.py", "hub/agent/repair.py",
                 "hub/agent/prompts.py", "models.json")


def changed_files(base: str) -> list[str]:
    """Paths changed vs ``base`` (empty when git is unavailable)."""
    try:
        r = subprocess.run(["git", "diff", "--name-only", f"{base}...HEAD"], cwd=str(ROOT),
                           capture_output=True, text=True, check=False, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return []
    return [ln.strip().replace("\\", "/") for ln in r.stdout.splitlines() if ln.strip()]


def route_gate(changed: list[str], check=None) -> int | None:
    """R3-08b: None when no routing file changed (gate not needed); else route_check's exit
    code (0 clean, 1 flips). ``check`` is injectable so tests need no model."""
    if not any(c == w or c.endswith("/" + w) for c in changed for w in ROUTE_WATCHED):
        return None
    if check is None:
        def check() -> int:
            import route_check
            return route_check.main([])
    return check()


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--fast", action="store_true")
    p.add_argument("--pytest-args", default="")
    p.add_argument("--base", default=None, help="base ref (e.g. master): enables the route regression gate")
    a = p.parse_args(argv)
    failed = 0
    gate = route_gate(changed_files(a.base)) if a.base else None
    if gate is not None:
        print(f"{'PASS' if gate == 0 else 'FAIL'}  route regression gate")
        failed += gate != 0
    for name, cmd, why in steps(a.fast, a.pytest_args):
        if cmd is None:
            print(f"SKIP  {name}: {why}")
            continue
        r = subprocess.run(cmd, cwd=str(ROOT), env=build_minimal_env({"IRIS_TRACE": "0"}), check=False)
        print(f"{'PASS' if r.returncode == 0 else 'FAIL'}  {name}")
        failed += r.returncode != 0
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
