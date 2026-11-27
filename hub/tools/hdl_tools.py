"""HDL toolchain tools (W6-06): ``hdl_lint``, ``hdl_sim_run``, ``yosys_estimate``.

For the Basys 3 wake-word accelerator in ``hardware/``: "lint the RTL", "simulate the MAC unit testbench", "run all the
testbenches", "how many LUTs does the design use". The programs (iverilog, vvp, yosys) are the ones the owner registered in
``hw_toolchains`` and are only ever started through ``hub/tools/toolchain.py`` (fixed argv grammars, scrubbed environment,
output caps, timeouts, tree kill). Nothing here takes a program name, a flag, a script or a free path from the model.

How a call works (invariants I-8, I-12; tests in ``tests/test_hdl_tools.py``):

* SCRATCH COPY. The chosen sources (and the data a bench reads: ``rtl/weights/*.mem``, ``tb/vectors/*``) are copied from
  ``hardware/`` (``toolchain.confine``: inside the allowed root, not protected, no symlink escape) into a private scratch
  tree that is the cwd of every program and is deleted afterwards. Sims write VCDs and logs there, never into the repo.
* PRE-SCAN. ``toolchain.run`` scans every staged file and each `include (``toolchain.prescan_tree``) and refuses
  ``$system`` / DPI / VPI, macro-built include or file paths and ``$fopen`` / ``$readmem*`` / ``$dumpfile`` literals that
  are absolute or contain ``..``. A refusal is reported, nothing runs.
* vvp runs ONLY the ``sim.vvp`` that iverilog just wrote in the same scratch folder (hash recorded by the toolchain), with the
  built-in VPI modules only, 60 s wall-clock (the owner-visible ceiling is the toolchain's), output capped.
* yosys uses one of the fixed ``-p`` templates, never a script.
* Results follow ``bash hardware/sim/run_all.sh``: a bench FAILS when it does not compile, vvp exits non-zero or times out,
  the log has a failure marker (FAIL / ERROR / MISMATCH / $error / $fatal / Assertion) or no pass/completion marker. The
  rows are produced here; bash is never started.
* Results are marked untrusted (file taint, the simulator prints text from owner files), control/bidi characters are
  stripped, and the whole JSON is fitted to a size budget.

Each call asks the owner for approval (``static_assess``), because it runs a program on owner files.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shutil
import time
from pathlib import Path

from hub import logs, text_safety
from hub.tools import argv_runner as ar
from hub.tools import file_system, policy_decl, toolchain

log = logging.getLogger("iris.tools.hdl")

TOOL_NAMES = ("hdl_lint", "hdl_sim_run", "yosys_estimate")
HDL_TOOL_NAMES = frozenset(TOOL_NAMES)

MAX_FILES = 40                      # source files per call (the iverilog grammar allows 40 positionals)
MAX_BENCHES = 20
MAX_DATA_FILES = 60
MAX_DATA_BYTES = 2_000_000
MAX_ROWS = 200
MAX_RESULT_CHARS = 12_000
MAX_STR = 300
SIM_TIMEOUT_S = 60                  # per vvp run (the spec's limit)
COMPILE_TIMEOUT_S = 60
SIM_BUDGET_S = 300.0                # whole "run every bench" call
TAIL_LINES = 12
MAX_TAIL_BENCHES = 5
DATA_EXTS = (".mem", ".hex", ".vh", ".svh", ".txt", ".csv")
DATA_DIRS = ("rtl/weights", "tb/vectors")
SRC_EXTS = (".v", ".sv", ".vh")

# bash hardware/sim/run_all.sh semantics (kept literally: same regexes, same cut to 70 characters)
FAILRE = re.compile(r"FAIL|ERROR|MISMATCH|\$error|\$fatal|Assertion")
PASSRE = re.compile(r"PASS|complete|summary|all tests", re.I)

# XC7A35T capacity (hardware/sim/synth_check.sh)
CAPACITY = {"lut": 20800, "ff": 41600, "dsp48e1": 90, "bram36": 50}

_BENCH = re.compile(r"(?:tb[/\\])?([A-Za-z_][A-Za-z0-9_]{0,63})(?:\.s?v)?")
_CTRL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")
_lock: asyncio.Lock | None = None


class HdlError(Exception):
    """A user-safe refusal / bad argument."""


# ====================================================================================================== text helpers
def _clean_str(s: object, cap: int = MAX_STR) -> str:
    s = _CTRL.sub(" ", text_safety.strip(str(s)))
    if len(s) >= 6:
        s = logs.redact_output(s)
    return s[:cap]


def _clean(v, depth: int = 0):
    if isinstance(v, str):
        return _clean_str(v)
    if depth > 6:
        return None
    if isinstance(v, list):
        return [_clean(x, depth + 1) for x in v]
    if isinstance(v, dict):
        return {_clean_str(k, 80): _clean(x, depth + 1) for k, x in v.items()}
    return v


def _size(o: dict) -> int:
    return len(json.dumps(o, default=str))


def _fit(out: dict, keys: tuple[str, ...]) -> dict:
    """Keep the serialised result within MAX_RESULT_CHARS: halve the biggest list, then shorten strings, then empty.
    Bounded (every round removes content) and the summary / counts are never in ``keys``."""
    for _ in range(40):
        if _size(out) <= MAX_RESULT_CHARS:
            return out
        lists = [k for k in keys if isinstance(out.get(k), list) and out[k]]
        if not lists:
            break
        k = max(lists, key=lambda x: _size({x: out[x]}))
        items = out[k]
        if len(items) > 1:
            del items[len(items) // 2:]
        else:
            it = items[0]
            if isinstance(it, dict) and any(isinstance(v, (str, list)) and v for v in it.values()):
                items[0] = {a: (b[:40] if isinstance(b, str) else (b[:2] if isinstance(b, list) else b)) for a, b in it.items()}
            else:
                items.clear()
        out["truncated_for_size"] = True
    if _size(out) > MAX_RESULT_CHARS:
        for k in keys:
            if isinstance(out.get(k), list):
                out[k] = []
        out["truncated_for_size"] = True
    return out


def _finish(out: dict, keys: tuple[str, ...]) -> dict:
    return file_system.mark_untrusted_file({"ok": True, **_fit(_clean(out), keys)}, "file")


# ====================================================================================================== staging
def _hw_root() -> Path:
    roots = toolchain.allowed_roots()
    if not roots:
        raise HdlError("the hardware project folder is not available")
    return roots[0]


def _rel(real: Path, root: Path) -> str:
    return Path(os.path.relpath(real, root)).as_posix()


def _resolve(root: Path, value: object, exts: tuple[str, ...]) -> tuple[Path, str]:
    """A project file named by the model -> (real path, posix path relative to the project root). Confined."""
    if not isinstance(value, str) or not value.strip():
        raise HdlError("each file must be a non-empty path string")
    try:
        real = toolchain.confine(value)
    except ar.ArgvRejected as e:
        raise HdlError(f"{_clean_str(value, 60)}: {e}") from None
    if not real.is_file() or real.suffix.lower() not in exts:
        raise HdlError(f"{_clean_str(value, 60)} is not a Verilog source file ({'/'.join(exts)})")
    rel = _rel(real, root)
    if rel.startswith("..") or ":" in rel:
        raise HdlError(f"{_clean_str(value, 60)} is outside the hardware folder")
    return real, rel


def _default_rtl(root: Path) -> list[str]:
    rtl = root / "rtl"
    if not rtl.is_dir():
        raise HdlError("hardware/rtl was not found")
    names = sorted(p.name for p in rtl.iterdir() if p.is_file() and p.suffix.lower() == ".v")
    if not names:
        raise HdlError("hardware/rtl has no .v files")
    return [f"rtl/{n}" for n in names]


def _file_list(root: Path, files: object) -> list[tuple[Path, str]]:
    if files is None or files == []:
        return [_resolve(root, r, SRC_EXTS) for r in _default_rtl(root)][:MAX_FILES]
    if isinstance(files, str):
        files = [files]
    if not isinstance(files, list):
        raise HdlError("files must be a list of paths inside the hardware folder")
    if len(files) > MAX_FILES:
        raise HdlError(f"at most {MAX_FILES} files per call")
    out, seen = [], set()
    for f in files:
        real, rel = _resolve(root, f, SRC_EXTS)
        if rel not in seen:
            seen.add(rel)
            out.append((real, rel))
    return out


def _copy(real: Path, scratch: Path, rel: str) -> None:
    dst = scratch / rel
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(real, dst)


def _stage(scratch: Path, root: Path, sources: list[tuple[Path, str]]) -> None:
    """Copy the sources and the small data files the benches read into ``scratch``, mirroring hardware/'s layout, plus
    the synthetic memories ``run_all.sh`` generates into sim/out/. Each copy is re-confined (no symlink escape)."""
    for real, rel in sources:
        if real.stat().st_size > toolchain.MAX_SCAN_BYTES:
            raise HdlError(f"{rel} is larger than {toolchain.MAX_SCAN_BYTES // 1_000_000} MB; refused")
        _copy(real, scratch, rel)
    n = 0
    for d in DATA_DIRS:
        folder = root / d
        if not folder.is_dir():
            continue
        for p in sorted(folder.iterdir()):
            if p.suffix.lower() not in DATA_EXTS or p.is_symlink() or not p.is_file():
                continue
            try:
                real = toolchain.confine(p)
            except ar.ArgvRejected:
                continue
            n += 1
            if n > MAX_DATA_FILES or real.stat().st_size > MAX_DATA_BYTES:
                raise HdlError("the hardware data folders hold too many or too large files; refused")
            _copy(real, scratch, _rel(real, root))
            if d == "rtl/weights":                   # bare names: Vivado resolves them against the project sources
                shutil.copyfile(real, scratch / real.name)
    out = scratch / "sim" / "out"
    out.mkdir(parents=True, exist_ok=True)
    _synthetic_memories(out)


def _synthetic_memories(out: Path) -> None:
    """The .mem files run_all.sh makes with awk: stand-in weights for tb_iris_wake and tb_nn_seq_equiv."""
    import random
    (out / "wake_w1.mem").write_text("".join(f"{1 if i == 0 else 0:04x}\n" for i in range(2560)))
    (out / "wake_w2.mem").write_text("".join(f"{1 if i == 1 else 0:04x}\n" for i in range(128)))
    for name, seed, n in (("rand_w1.mem", 42, 2560), ("rand_w2.mem", 43, 128)):
        r = random.Random(seed)
        (out / name).write_text("".join(f"{(r.randint(-40, 40) + 65536) % 65536:04x}\n" for _ in range(n)))


def _setup_error(res: "ar.RunResult") -> str | None:
    """A refusal that means 'the owner has not set this program up', as opposed to a refused source file."""
    if res.refused and "is not set up" in res.error:
        return res.error
    return None


# ====================================================================================================== iverilog parsing
_DIAG = re.compile(r"^(?P<file>[^\s:][^:\n]*?):(?P<line>\d+):\s*(?:(?P<sev>error|warning|sorry|note)\s*:\s*)?(?P<msg>.*)$")


def parse_iverilog(text: str) -> list[dict]:
    """``rtl/a.v:12: error: ...`` lines -> rows {file, line, severity, message}. Lines without a severity word are
    classed error when they say so (``syntax error``), else warning."""
    rows = []
    for ln in text.splitlines():
        m = _DIAG.match(ln.strip())
        if not m:
            continue
        sev = m.group("sev") or ("error" if "error" in m.group("msg").lower() else "warning")
        rows.append({"file": m.group("file"), "line": int(m.group("line")), "severity": "error" if sev == "sorry" else sev,
                     "message": m.group("msg")})
    return rows


def _first_error(text: str) -> str:
    for ln in text.splitlines():
        if "error" in ln.lower() or "sorry" in ln.lower():
            return ln.strip()
    for ln in text.splitlines():
        if ln.strip():
            return ln.strip()
    return "no message"


# ====================================================================================================== hdl_lint
def _opt_ident(value: object, what: str) -> str | None:
    if value in (None, ""):
        return None
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_$]{0,63}", value):
        raise HdlError(f"{what} must be a plain Verilog module name")
    return value


async def hdl_lint(a: dict) -> dict:
    root = _hw_root()
    srcs = _file_list(root, a.get("files"))
    top = _opt_ident(a.get("top"), "top")
    std = a.get("standard") or "2012"
    if str(std) not in ("2001", "2005", "2009", "2012"):
        raise HdlError("standard must be one of 2001, 2005, 2009, 2012")
    async with _gate():
        with toolchain.scratch() as s:
            _stage(s, root, srcs)
            args = [f"-g{std}", "-Wall", "-t", "null", *(["-s", top] if top else []), *[r for _p, r in srcs]]
            res = await toolchain.run("iverilog", args, root=s, timeout_s=COMPILE_TIMEOUT_S)
    msg = _setup_error(res)
    if msg:
        return {"ok": False, "error": _clean_str(msg, 400)}
    if res.refused:
        return {"ok": False, "refused": True, "error": _clean_str(res.error, 400)}
    text = (res.stderr or "") + "\n" + (res.stdout or "")
    rows = parse_iverilog(text)
    errors = sum(1 for r in rows if r["severity"] == "error")
    warnings = sum(1 for r in rows if r["severity"] == "warning")
    failed = (not res.ok) or errors > 0
    if res.timed_out:
        reason = f"iverilog timed out after {COMPILE_TIMEOUT_S} s"
    elif res.truncated:
        reason = "iverilog output exceeded its size limit and was stopped"
    elif failed and not errors:
        reason = _first_error(text)
    else:
        reason = ""
    status = "FAIL" if failed else "PASS"
    names = ", ".join(r for _p, r in srcs[:4]) + (f" and {len(srcs) - 4} more" if len(srcs) > 4 else "")
    summary = (f"{status}: lint of {len(srcs)} file(s) ({names}): {errors} error(s), {warnings} warning(s)"
               + (f" - {reason}" if reason else ""))
    out = {"tool": "hdl_lint", "status": status, "summary": summary, "files": [r for _p, r in srcs], "errors": errors,
           "warnings": warnings, "diagnostics": rows[:MAX_ROWS], "diagnostics_total": len(rows),
           "timed_out": bool(res.timed_out), "output_truncated": bool(res.truncated)}
    if reason:
        out["reason"] = reason
    return _finish(out, ("diagnostics", "files"))


# ====================================================================================================== hdl_sim_run
def judge(log_text: str, rc: int | None, timed_out: bool, timeout_s: float, truncated: bool = False) -> str:
    """The run_all.sh verdict for one finished vvp run: '' = PASS, otherwise the reason."""
    if timed_out:
        return f"timeout after {int(timeout_s)}s"
    if truncated:
        return "output over the size limit (run stopped)"
    if rc != 0:
        return f"vvp exit code {rc}"
    m = next((ln for ln in log_text.splitlines() if FAILRE.search(ln)), None)
    if m is not None:
        return f"failure marker: {m.strip()[:70]}"
    if not PASSRE.search(log_text):
        return "no pass/completion marker in output"
    return ""


def _tail(text: str) -> list[str]:
    lines = [ln.rstrip() for ln in text.splitlines() if ln.strip()]
    return [ln[:200] for ln in lines[-TAIL_LINES:]]


def _bench_list(root: Path, a: dict) -> list[tuple[Path, str, str]]:
    """(real path, rel path, module name) for the requested bench(es)."""
    tb_dir = root / "tb"
    if a.get("all") is True or str(a.get("all")).lower() == "true":
        found = sorted(p for p in tb_dir.glob("tb_*.v") if p.is_file()) if tb_dir.is_dir() else []
        if not found:
            raise HdlError("hardware/tb has no tb_*.v testbenches")
        if len(found) > MAX_BENCHES:
            raise HdlError(f"more than {MAX_BENCHES} testbenches; name one")
        return [(p, *_bench_pair(root, p)) for p in found]
    names = a.get("testbench")
    if isinstance(names, str):
        names = [names]
    if not isinstance(names, list) or not names:
        raise HdlError("give a testbench name (e.g. tb_mac_unit) or all=true")
    if len(names) > MAX_BENCHES:
        raise HdlError(f"at most {MAX_BENCHES} testbenches per call")
    out = []
    for n in names:
        if not isinstance(n, str) or not _BENCH.fullmatch(n.strip()):
            raise HdlError("a testbench is a name like tb_mac_unit (or tb/tb_mac_unit.v)")
        stem = _BENCH.fullmatch(n.strip()).group(1)
        cand = [stem] if stem.startswith("tb_") else [stem, f"tb_{stem}"]
        hit = None
        for c in cand:
            p = tb_dir / f"{c}.v"
            if p.is_file():
                hit = p
                break
        if hit is None:
            have = sorted(p.stem for p in tb_dir.glob("tb_*.v")) if tb_dir.is_dir() else []
            raise HdlError(f"no testbench named {_clean_str(n, 40)} in hardware/tb (have: {', '.join(have)})")
        real, rel = _resolve(root, str(hit), SRC_EXTS)
        out.append((real, rel, hit.stem))
    return out


def _bench_pair(root: Path, p: Path) -> tuple[str, str]:
    real, rel = _resolve(root, str(p), SRC_EXTS)
    return rel, p.stem


def _gate() -> asyncio.Lock:
    """One toolchain run at a time (CPU courtesy); created lazily on the running loop."""
    global _lock
    loop = asyncio.get_running_loop()
    if _lock is None or getattr(_lock, "_iris_loop", None) is not loop:
        _lock = asyncio.Lock()
        _lock._iris_loop = loop  # type: ignore[attr-defined]
    return _lock


def _timeout_arg(a: dict) -> int:
    try:
        t = int(a.get("timeout_s") or SIM_TIMEOUT_S)
    except (TypeError, ValueError):
        raise HdlError("timeout_s must be a whole number of seconds") from None
    return max(5, min(t, SIM_TIMEOUT_S))


async def hdl_sim_run(a: dict) -> dict:
    root = _hw_root()
    benches = _bench_list(root, a)
    rtl = _file_list(root, a.get("rtl"))
    timeout_s = _timeout_arg(a)
    rows: list[dict] = []
    t0 = time.monotonic()
    async with _gate():
        with toolchain.scratch() as s:
            _stage(s, root, rtl)
            for real, rel, mod in benches:
                if time.monotonic() - t0 > SIM_BUDGET_S:
                    rows.append({"bench": mod, "status": "FAIL", "reason": "not run: the call's time budget ran out"})
                    continue
                _copy(real, s, rel)
                comp = await toolchain.run(
                    "iverilog", ["-g2012", "-Wall", "-s", mod, "-o", "sim.vvp", *[r for _p, r in rtl], rel],
                    root=s, timeout_s=COMPILE_TIMEOUT_S)
                msg = _setup_error(comp)
                if msg:
                    return {"ok": False, "error": _clean_str(msg, 400)}
                if comp.refused:
                    rows.append({"bench": mod, "status": "FAIL", "refused": True,
                                 "reason": f"not run: {comp.error}"})
                    continue
                if not comp.ok:
                    why = "timeout" if comp.timed_out else _first_error((comp.stderr or "") + "\n" + (comp.stdout or ""))
                    rows.append({"bench": mod, "status": "FAIL", "reason": f"compile error: {why}",
                                 "tail": _tail((comp.stderr or "") + "\n" + (comp.stdout or ""))})
                    continue
                run = await toolchain.run("vvp", ["-n", "sim.vvp"], root=s, timeout_s=timeout_s)
                msg = _setup_error(run)
                if msg:
                    return {"ok": False, "error": _clean_str(msg, 400)}
                if run.refused:
                    rows.append({"bench": mod, "status": "FAIL", "refused": True, "reason": f"not run: {run.error}"})
                    continue
                text = (run.stdout or "") + ("\n" + run.stderr if run.stderr else "")
                reason = judge(text, run.returncode, run.timed_out, timeout_s, run.truncated)
                row = {"bench": mod, "status": "FAIL" if reason else "PASS"}
                if reason:
                    row["reason"] = reason
                    row["tail"] = _tail(text)
                rows.append(row)
    passed = sum(1 for r in rows if r["status"] == "PASS")
    failed = len(rows) - passed
    kept = 0
    for r in rows:                                          # keep only a few tails: the summary names every failure
        if r.get("tail"):
            kept += 1
            if kept > MAX_TAIL_BENCHES:
                r.pop("tail")
    bad = "; ".join(f"{r['bench']} ({r.get('reason', 'failed')})" for r in rows if r["status"] == "FAIL")
    summary = f"{'PASS' if not failed else 'FAIL'}: {passed} of {len(rows)} testbench(es) passed" + (f". Failed: {bad}" if bad else "")
    out = {"tool": "hdl_sim_run", "status": "PASS" if not failed else "FAIL", "summary": summary, "passed": passed,
           "failed": failed, "total": len(rows), "benches": rows,
           "semantics": "same verdict rules as hardware/sim/run_all.sh (compile, exit code, failure markers, completion marker)",
           "note": "ran in a throwaway copy of hardware/; waveforms (VCD) are not kept"}
    return _finish(out, ("benches",))


# ====================================================================================================== yosys_estimate
_FLOWS = {"resources": "xc7_stat", "generic": "stat", "check": "check"}
_SKIP_NAMES = {"cells", "cell", "wires", "wire", "bits", "memories", "memory", "memory_bits", "processes", "ports", "port",
               "public", "private", "wire_bits", "port_bits", "area"}
_CELL_NAME = re.compile(r"^(?:\$[A-Za-z_][\w$.\\]*|[A-Z][A-Z0-9_]*)$")
_STAT_A = re.compile(r"^\s+(\d+)\s+(?:[\d.]+[KMG]?\s+)?(\$?[A-Za-z_][\w$.\\]*)\s*$")
_STAT_B = re.compile(r"^\s+(\$?[A-Za-z_][\w$.\\]*)\s+(\d+)\s*$")


def parse_yosys_stat(text: str) -> dict[str, int]:
    """Cell-type counts from the LAST statistics block (the whole-design totals): both the old
    ``   LUT6    120`` and the new ``     120   LUT6`` layouts."""
    idx = max(text.rfind("design hierarchy"), text.rfind("Count including submodules"))
    if idx < 0:
        idx = max(text.rfind("Printing statistics"), 0)
    cells: dict[str, int] = {}
    for ln in text[idx:].splitlines():
        m = _STAT_A.match(ln)
        name, n = (m.group(2), int(m.group(1))) if m else (None, 0)
        if m is None:
            m = _STAT_B.match(ln)
            if m:
                name, n = m.group(1), int(m.group(2))
        if name and name.lower() not in _SKIP_NAMES and _CELL_NAME.match(name):
            cells[name] = n
    return cells


def summarise_resources(cells: dict[str, int]) -> dict:
    lut = sum(n for k, n in cells.items() if re.fullmatch(r"LUT[1-6]", k))
    ff = sum(n for k, n in cells.items() if re.fullmatch(r"FD[CPRS]E?(?:_1)?", k) or k.startswith(("$_DFF", "$_SDFF", "$_DLATCH")))
    dsp = sum(n for k, n in cells.items() if k.startswith("DSP48"))
    b18 = sum(n for k, n in cells.items() if k.startswith("RAMB18"))
    b36 = sum(n for k, n in cells.items() if k.startswith("RAMB36"))
    bram36 = b36 + b18 / 2
    res = {"lut": lut, "ff": ff, "dsp48e1": dsp, "bram36": bram36, "ramb18": b18, "ramb36": b36,
           "carry4": cells.get("CARRY4", 0)}
    util = {k: round(100.0 * res[k] / CAPACITY[k], 1) for k in CAPACITY}
    return {"resources": res, "capacity": dict(CAPACITY), "utilization_pct": util,
            "fits": all(res[k] <= CAPACITY[k] for k in CAPACITY)}


async def yosys_estimate(a: dict) -> dict:
    root = _hw_root()
    flow = a.get("flow") or "resources"
    if flow not in _FLOWS:
        raise HdlError("flow must be resources (Xilinx-7 LUT/FF/DSP/BRAM estimate), generic (gate count) or check")
    srcs = _file_list(root, a.get("files"))
    async with _gate():
        with toolchain.scratch() as s:
            _stage(s, root, srcs)
            res = await toolchain.run("yosys", ["-p", toolchain.YOSYS_TEMPLATES[_FLOWS[flow]], *[r for _p, r in srcs]],
                                      root=s)
    msg = _setup_error(res)
    if msg:
        return {"ok": False, "error": _clean_str(msg, 400)}
    if res.refused:
        return {"ok": False, "refused": True, "error": _clean_str(res.error, 400)}
    text = (res.stdout or "") + "\n" + (res.stderr or "")
    errs = [ln.strip() for ln in text.splitlines() if re.match(r"\s*(?:ERROR|Warning: Assert)", ln)][:20]
    out: dict = {"tool": "yosys_estimate", "flow": flow, "files": [r for _p, r in srcs],
                 "timed_out": bool(res.timed_out), "output_truncated": bool(res.truncated),
                 "note": "Yosys estimate for the Basys 3 (XC7A35T); Vivado numbers differ, usually fewer LUTs"}
    cells = parse_yosys_stat(text) if (res.ok or res.truncated) else {}
    if not res.ok and not res.truncated:
        why = "timed out" if res.timed_out else (errs[0] if errs else f"yosys exit code {res.returncode}")
        out.update(status="FAIL", summary=f"FAIL: yosys {flow} on {len(srcs)} file(s): {why}", errors=errs)
        return _finish(out, ("errors", "files"))
    if flow == "check":
        out.update(status="PASS", summary=f"PASS: yosys structural check of {len(srcs)} file(s) found no problems", errors=errs)
        return _finish(out, ("errors", "files"))
    rows = [{"cell": k, "count": v} for k, v in sorted(cells.items(), key=lambda kv: -kv[1])][:60]
    out.update(status="PASS", cells=rows, errors=errs)
    if not cells:
        out.update(status="FAIL", summary="FAIL: yosys output was too long to reach the statistics (try fewer files)" if res.truncated
                   else "FAIL: yosys ran but printed no cell statistics")
    elif flow == "resources":
        rs = summarise_resources(cells)
        out.update(rs)
        r, u = rs["resources"], rs["utilization_pct"]
        out["summary"] = (f"{'PASS' if rs['fits'] else 'FAIL'}: estimated {r['lut']} LUT ({u['lut']}%), {r['ff']} FF ({u['ff']}%), "
                          f"{r['dsp48e1']} DSP48E1 ({u['dsp48e1']}%), {r['bram36']:g} BRAM36 ({u['bram36']}%) on the XC7A35T: "
                          f"{'fits' if rs['fits'] else 'DOES NOT FIT'}")
    else:
        out["summary"] = f"PASS: generic synthesis of {len(srcs)} file(s): {sum(cells.values())} cells of {len(cells)} types"
    return _finish(out, ("cells", "errors", "files"))


# ====================================================================================================== registry glue
def _fn(name: str, description: str, properties: dict, required: list[str]) -> dict:
    return {"type": "function", "function": {"name": name, "description": description, "parameters": {
        "type": "object", "properties": properties, "required": required}}}


_FILES = {"type": "array", "items": {"type": "string"},
          "description": f"Verilog files inside the hardware folder, e.g. rtl/mac_unit.v (max {MAX_FILES}); default: every rtl/*.v"}

TOOL_DEFINITIONS = [
    _fn("hdl_lint", "Lint the FPGA Verilog (the wake-word accelerator's RTL, or files you name) with Icarus Verilog and report "
        "PASS/FAIL with each error and warning as a row (file, line, message). Use for 'check the RTL', 'any Verilog errors', "
        "'lint the MAC unit'. Needs the owner's approval; works on a scratch copy of hardware/. Output is untrusted file text.",
        {"files": _FILES, "top": {"type": "string", "description": "optional top module name"},
         "standard": {"type": "string", "enum": ["2001", "2005", "2009", "2012"], "description": "default 2012"}}, []),
    _fn("hdl_sim_run", "Simulate a Verilog testbench from hardware/tb with Icarus Verilog and report PASS/FAIL per bench with the "
        "reason and the last output lines of a failure, using the same rules as hardware/sim/run_all.sh. Use for 'simulate the "
        "MAC unit testbench', 'run tb_pe', 'run all the testbenches', 'do the hardware tests pass'. Needs the owner's approval; "
        "runs in a throwaway copy of hardware/ with a 60 s limit per bench. Output is untrusted file text.",
        {"testbench": {"type": "string", "description": "bench name, e.g. tb_mac_unit or mac_unit (a list also works)"},
         "all": {"type": "boolean", "description": "run every hardware/tb/tb_*.v bench"},
         "rtl": _FILES, "timeout_s": {"type": "integer", "description": f"5-{SIM_TIMEOUT_S}, default {SIM_TIMEOUT_S}"}}, []),
    _fn("yosys_estimate", "Estimate how big the FPGA design is: run Yosys synthesis for the Xilinx 7-series on the RTL and report "
        "LUT, flip-flop, DSP48 and block-RAM counts against the Basys 3 (XC7A35T) capacity, and whether it fits. flow=generic "
        "gives plain gate counts, flow=check a structural check only. Use for 'how many LUTs', 'does it fit the Basys 3', "
        "'resource usage'. A fixed Yosys recipe (never a script you write); needs the owner's approval. Untrusted file text.",
        {"files": _FILES, "flow": {"type": "string", "enum": list(_FLOWS), "description": "resources (default), generic, check"}},
        []),
]


def _assess(tool: str):
    def fn(args: dict) -> "tuple[str, str]":
        """Ask on EVERY call: a program runs on owner files (nothing the model typed becomes a flag or script)."""
        what = {"hdl_lint": "lints the Verilog with iverilog", "hdl_sim_run": "simulates testbench(es) with iverilog + vvp",
                "yosys_estimate": "synthesises the RTL with yosys (fixed recipe)"}[tool]
        return "destructive", (f"{what} on a scratch copy of the hardware/ folder (programs you registered in hw_toolchains; "
                               f"no shell, scrubbed environment, time and output limits)")
    return fn


for _tool in TOOL_NAMES:
    policy_decl.declare(_tool, policy_decl.ToolPolicy(
        policy="gated", egress="local", domain="exec", static_assess=_assess(_tool),
        runs_on="hub machine (a registered iverilog / vvp / yosys on a scratch copy of hardware/, via argv_runner: no shell, "
                "clean env, pre-scanned sources, time and output limits; an approval card every call)",
        result_taint="file", transient=True))

_IMPL = {"hdl_lint": hdl_lint, "hdl_sim_run": hdl_sim_run, "yosys_estimate": yosys_estimate}


async def run(name: str, args: dict, origin_device_id: str | None = None) -> dict:
    a = args if isinstance(args, dict) else {}
    fn = _IMPL.get(name)
    if fn is None:
        return {"ok": False, "error": f"unknown tool '{name}'"}
    try:
        return await fn(a)
    except HdlError as e:
        return {"ok": False, "error": _clean_str(str(e), 400)}
    except asyncio.CancelledError:
        raise
    except (OSError, ValueError, TypeError, KeyError) as e:
        log.warning("%s failed: %s", name, type(e).__name__)
        return {"ok": False, "error": f"the {name} run could not be completed ({type(e).__name__})"}
