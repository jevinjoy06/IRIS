#!/usr/bin/env python3
"""Syntactic sanity check for Tcl scripts when Vivado/tclsh is not available.

    python scripts/hw_tcl_lint.py hardware/vivado/build.tcl

Checks: balanced braces/brackets/quotes (comments and backslash escapes handled), the RTL files listed in
`set rtl_files {...}` exist, and the required Vivado steps are present. It cannot prove the script runs;
real validation is `vivado -mode batch -source ...` on the owner's machine.
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

REQUIRED = ["synth_design", "opt_design", "place_design", "route_design", "write_bitstream",
            "report_timing_summary", "read_xdc"]


def strip_comments(text: str) -> str:
    return "\n".join("" if ln.lstrip().startswith("#") else ln for ln in text.splitlines())


def balance(text: str) -> list[str]:
    errs: list[str] = []
    stack: list[tuple[str, int]] = []
    in_q = False
    line = 1
    i = 0
    pairs = {"}": "{", "]": "["}
    while i < len(text):
        c = text[i]
        if c == "\\":
            if i + 1 < len(text) and text[i + 1] == "\n":
                line += 1
            i += 2
            continue
        if c == "\n":
            line += 1
        if in_q:
            if c == '"':
                in_q = False
            i += 1
            continue
        if c == '"':
            in_q = True
        elif c in "{[":
            stack.append((c, line))
        elif c in "}]":
            if not stack or pairs[c] != stack[-1][0]:
                errs.append(f"line {line}: unmatched {c!r}")
            else:
                stack.pop()
        i += 1
    if in_q:
        errs.append("unterminated double quote")
    errs += [f"line {ln}: unclosed {c!r}" for c, ln in stack]
    return errs


def lint(path: Path) -> list[str]:
    text = strip_comments(path.read_text(encoding="utf-8"))
    errs = balance(text)
    for step in REQUIRED:
        if not re.search(rf"^\s*{step}\b", text, re.M):
            errs.append(f"missing step: {step}")
    hw = path.resolve().parent.parent
    block = re.search(r"set rtl_files \{([^}]*)\}", text)
    if block:
        for f in block.group(1).split():
            if not (hw / "rtl" / f).exists():
                errs.append(f"rtl file not found: {f}")
    else:
        errs.append("no `set rtl_files {...}` list found")
    return errs


def main(argv: list[str]) -> int:
    if not argv:
        print(__doc__)
        return 2
    rc = 0
    for a in argv:
        errs = lint(Path(a))
        for e in errs:
            print(f"{a}: {e}")
        print(f"{a}: {'OK' if not errs else 'FAIL'}")
        rc |= bool(errs)
    return rc


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
