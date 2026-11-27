"""KiCad tools (W6-07): ``kicad_export`` and ``kicad_check`` for the owner's PCB projects (``hardware/pcb/iris_mic_pmod``).

"run DRC on the mic board", "export gerbers", "run ERC on the schematic", "make the BOM". The program is the owner's
registered ``kicad-cli`` (``hw_toolchains``) and is only ever started through ``hub/tools/toolchain.py``: a fixed
sub-command tree (``pcb export gerbers|drill|pos|pdf``, ``sch export bom|netlist|pdf``, ``pcb drc``, ``sch erc``), scrubbed
environment, time and output caps, tree kill. The model supplies a project (a path inside ``hardware/``), a target from a
fixed enum and, for gerbers/PDF, layer names from a fixed vocabulary. It never supplies a program, a flag or an output path.

How a call works (invariants I-8, I-12; tests in ``tests/test_kicad_tools.py``):

* SCRATCH COPY. The project's KiCad files (``.kicad_pcb/.kicad_sch/.kicad_pro/.kicad_dru``, library tables) are copied flat from
  the one project folder into a private scratch folder (``toolchain.scratch``) that is the cwd of the run and is deleted
  afterwards. Every output goes to ``out/`` there; nothing is ever written beside the source.
* CONFINEMENT. The project path goes through ``toolchain.confine`` (inside ``hardware/``, not protected, no ``..``, no UNC,
  ADS, drive-relative or device name, symlinks resolved). Symlinked or oddly named files are not copied (8.3 ``~`` names,
  shell characters and so on fail the toolchain's own file-name rule).
* SEMANTICS follow ``hardware/pcb/export_fab.sh``: the same fab layer set and ``--exit-code-violations`` for DRC; ``target=fab``
  is gerbers plus drill. The toolchain grammar has no ``--subtract-soldermask``, ``--drill-origin`` or unit switches, so those
  KiCad defaults apply; DRC/ERC reports are JSON and are turned into rows with ``hw_read.parse_kicad_json``.
* Results are marked untrusted (file taint: the reports quote owner-file text), control/bidi characters are stripped and the
  whole JSON is fitted to a size budget. Exported files are a throwaway verification copy: the result lists names, sizes
  and hashes (and the BOM rows), the files themselves are deleted with the scratch folder.

Each call asks the owner for approval (``static_assess``), because it runs a program on owner files.
"""
from __future__ import annotations

import asyncio
import csv
import hashlib
import io
import json
import logging
import os
import re
import shutil
from pathlib import Path

from hub import logs, text_safety
from hub.tools import argv_runner as ar
from hub.tools import file_system, hw_read, policy_decl, toolchain

log = logging.getLogger("iris.tools.kicad")

TOOL_NAMES = ("kicad_export", "kicad_check")
KICAD_TOOL_NAMES = frozenset(TOOL_NAMES)

MAX_ROWS = 200
MAX_RESULT_CHARS = 12_000
MAX_STR = 300
RUN_TIMEOUT_S = 120
MAX_FILES = 60                       # files copied into scratch
MAX_FILE_BYTES = 8_000_000
MAX_COPY_BYTES = 30_000_000
MAX_REPORT_BYTES = 5_000_000
MAX_OUT_FILES = 200

# hardware/pcb/export_fab.sh
FAB_LAYERS = "F.Cu,B.Cu,F.Paste,F.Mask,B.Mask,F.SilkS,B.SilkS,Edge.Cuts"
PDF_LAYERS = "F.Cu,B.Cu,F.SilkS,B.SilkS,Edge.Cuts"
_LAYER = re.compile(r"(?:F|B)\.(?:Cu|Paste|Mask|SilkS|Adhes|CrtYd|Fab)|Edge\.Cuts|In(?:[1-9]|[12]\d|30)\.Cu|User\.(?:Drawings|Comments|[1-9])")
_SAFE_NAME = r"[A-Za-z0-9_][A-Za-z0-9_. -]{0,80}"
_COPY_EXTS = (".kicad_pcb", ".kicad_sch", ".kicad_pro", ".kicad_dru")
_COPY_EXACT = ("fp-lib-table", "sym-lib-table")
_CTRL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")
_lock: asyncio.Lock | None = None

TARGETS = {
    "fab": "gerbers + drill files for the board house (what export_fab.sh makes)",
    "gerbers": "Gerber layers only",
    "drill": "Excellon drill files only",
    "pos": "component placement (pick-and-place) file",
    "bom": "bill of materials from the schematic (rows returned)",
    "netlist": "netlist from the schematic",
    "schematic_pdf": "schematic as PDF",
    "board_pdf": "board layers as PDF",
}


class KicadError(Exception):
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
    """Keep the serialised result within MAX_RESULT_CHARS (halve the biggest list, then shorten strings, then empty).
    Bounded; the summary and counts are never in ``keys``."""
    for _ in range(40):
        if _size(out) <= MAX_RESULT_CHARS:
            return out
        lists = [k for k in keys if isinstance(out.get(k), (list, dict)) and out[k]]
        if not lists:
            break
        k = max(lists, key=lambda x: _size({x: out[x]}))
        items = out[k]
        if isinstance(items, dict):
            for key in list(items)[len(items) // 2:]:
                del items[key]
        elif len(items) > 1:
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
            if isinstance(out.get(k), (list, dict)):
                out[k] = type(out[k])()
        out["truncated_for_size"] = True
    return out


def _finish(out: dict, keys: tuple[str, ...]) -> dict:
    return file_system.mark_untrusted_file({"ok": True, **_fit(_clean(out), keys)}, "file")


def _gate() -> asyncio.Lock:
    """One toolchain run at a time; created lazily on the running loop."""
    global _lock
    loop = asyncio.get_running_loop()
    if _lock is None or getattr(_lock, "_iris_loop", None) is not loop:
        _lock = asyncio.Lock()
        _lock._iris_loop = loop  # type: ignore[attr-defined]
    return _lock


# ====================================================================================================== project staging
def _root() -> Path:
    roots = toolchain.allowed_roots()
    if not roots:
        raise KicadError("the hardware project folder is not available")
    return roots[0]


def _name_ok(name: str) -> bool:
    return bool(re.fullmatch(_SAFE_NAME + r"\.kicad_(?:pcb|sch)", name)) and not name.endswith((" ", "."))


def _confined(value: object) -> Path:
    if not isinstance(value, str) or not value.strip():
        raise KicadError("project must be a path string inside the hardware folder")
    try:
        return toolchain.confine(value)
    except ar.ArgvRejected as e:
        raise KicadError(f"{_clean_str(value, 60)}: {e}") from None


def _discover(root: Path) -> Path:
    base = root / "pcb"
    found = []
    if base.is_dir():
        for d in sorted(base.iterdir()):
            if d.is_dir() and not d.is_symlink() and any(p.suffix.lower() == ".kicad_pcb" for p in d.iterdir() if p.is_file()):
                found.append(d)
    if len(found) == 1:
        return _confined(str(found[0]))
    if not found:
        raise KicadError("no KiCad project was found under hardware/pcb; name one with project")
    names = ", ".join(d.name for d in found[:6])
    raise KicadError(f"several KiCad projects found ({names}); name one with project")


def _project(root: Path, value: object) -> tuple[Path, str | None]:
    """-> (project folder, preferred stem or None). ``value`` is a folder or one KiCad file inside hardware/."""
    if value in (None, ""):
        return _discover(root), None
    real = _confined(value)
    if real.is_dir():
        return real, None
    if real.is_file() and real.suffix.lower() in (".kicad_pcb", ".kicad_sch", ".kicad_pro"):
        return real.parent, real.stem
    raise KicadError(f"{_clean_str(value, 60)} is not a KiCad project folder or .kicad_pcb/.kicad_sch/.kicad_pro file")


def _pick(folder: Path, stem: str | None, ext: str) -> str:
    cands = sorted(p.name for p in folder.iterdir()
                   if p.is_file() and not p.is_symlink() and p.suffix.lower() == ext)
    if stem:
        pref = [n for n in cands if Path(n).stem.lower() == stem.lower()]
        cands = pref or cands
    cands = [n for n in cands if _name_ok(n)]
    if not cands:
        what = "board (.kicad_pcb)" if ext == ".kicad_pcb" else "schematic (.kicad_sch)"
        raise KicadError(f"the project has no usable {what} file (names must be plain letters, digits, space, _ . -)")
    if len(cands) > 1:
        raise KicadError(f"the project has several {ext} files ({', '.join(cands[:4])}); name one with project")
    return cands[0]


_EMPTY_TABLES = {"fp-lib-table": "(fp_lib_table\n  (version 7)\n)\n", "sym-lib-table": "(sym_lib_table\n  (version 7)\n)\n"}
_URI_FIELD = re.compile(r'\((?:uri|file|path|url)\s+"([^"]*)"|"(?:Sheetfile|Sheet file)"\s+"([^"]*)"', re.I)
_PATHY = re.compile(r'^(?:[A-Za-z]:|[\\/]|~)|(?:^|[\\/])\.\.(?:[\\/]|$)|\$[({]|://|%[A-Za-z_]+%')
# KiCad 7+ writes `(path "/<sheet-uuid>/<symbol-uuid>")` in every instance / footprint: a tree address, not a file. Only strings made
# of nothing but "/" and UUID segments are exempt; any real file path (drive, UNC, `..`, `${VAR}`, `://`) still refuses.
_UUID = r"[0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{12}"
_UUID_PATH = re.compile(r"/(?:" + _UUID + r"(?:/" + _UUID + r")*/?)?")
_JSON_STR = re.compile(r'"((?:[^"\\]|\\.){1,399})"')


def _outside_ref(text: str, project: bool = False) -> bool:
    """True when the text names a file outside the project: an absolute / UNC / drive / `..` / variable path."""
    if project:                                              # .kicad_pro is JSON: any path-looking string value counts
        return any(_PATHY.search(v.replace("\\\\", "\\")) for v in _JSON_STR.findall(text)
                   if "/" in v or "\\" in v or ":" in v or ".." in v)
    return any(_PATHY.search(v) and not _UUID_PATH.fullmatch(v)
               for v in ((m.group(1) or m.group(2) or "") for m in _URI_FIELD.finditer(text)))


def _stage(folder: Path, scratch: Path) -> None:
    """Copy the project's KiCad files flat into scratch. Each file is re-confined; symlinks are skipped."""
    n = total = 0
    base = os.path.normcase(os.path.realpath(folder))
    for p in sorted(folder.iterdir()):
        low = p.name.lower()
        if not (low.endswith(_COPY_EXTS) or low in _COPY_EXACT):
            continue
        if p.is_symlink() or not p.is_file():
            continue
        if not re.fullmatch(_SAFE_NAME + r"(?:\.kicad_\w+)?|fp-lib-table|sym-lib-table", p.name):
            continue                                    # oddly named neighbours are simply not staged
        try:
            real = toolchain.confine(p)
        except ar.ArgvRejected:
            continue
        if os.path.normcase(str(real.parent)) != base:
            continue
        size = real.stat().st_size
        n += 1
        total += size
        if n > MAX_FILES or size > MAX_FILE_BYTES or total > MAX_COPY_BYTES:
            raise KicadError("the project folder holds too many or too large KiCad files; refused")
        if low in _COPY_EXACT:
            # SA-W6-B M4: a project library table can point kicad-cli at any folder (absolute / UNC / `..` / ${VAR} URIs). It is
            # never copied: an EMPTY table is written so kicad-cli uses its own defaults and reads nothing project-chosen.
            (scratch / p.name).write_text(_EMPTY_TABLES[low], encoding="utf-8")
            continue
        text = real.read_text(encoding="utf-8", errors="replace") if low.endswith((".kicad_pcb", ".kicad_sch", ".kicad_pro")) else ""
        if low.endswith(".kicad_pro"):
            if _outside_ref(text, project=True):
                continue                                # path-bearing project settings are dropped (KiCad defaults apply)
        elif low.endswith((".kicad_pcb", ".kicad_sch")) and _outside_ref(text):
            raise KicadError(f"{_clean_str(p.name, 60)} refers to a file or library outside the project folder "
                             "(absolute / UNC / '..' path in a uri, file or Sheetfile entry); refused")
        shutil.copyfile(real, scratch / p.name)


def _layers(value: object, default: str) -> str:
    if value in (None, "", []):
        return default
    items = value.split(",") if isinstance(value, str) else value
    if not isinstance(items, list) or not 1 <= len(items) <= 40:
        raise KicadError("layers must be a list of KiCad layer names such as F.Cu, B.Cu, Edge.Cuts")
    out = []
    for it in items:
        it = it.strip() if isinstance(it, str) else ""
        if not _LAYER.fullmatch(it):
            raise KicadError(f"unsupported layer name {_clean_str(it, 30)!r}")
        out.append(it)
    return ",".join(out)


def _setup_or_refusal(res: "ar.RunResult") -> dict | None:
    if res.refused and "is not set up" in res.error:
        return {"ok": False, "error": _clean_str(res.error, 400)}
    if res.refused:
        return {"ok": False, "refused": True, "error": _clean_str(res.error, 400)}
    return None


def _first_line(res: "ar.RunResult") -> str:
    for ln in ((res.stderr or "") + "\n" + (res.stdout or "")).splitlines():
        if ln.strip():
            return ln.strip()
    return f"kicad-cli exit code {res.returncode}"


# ====================================================================================================== kicad_check
def _tally(rows: list[dict]) -> tuple[int, int]:
    errors = warnings = 0
    for r in rows:
        sev = r.get("severity") or ""
        if sev == "error" or r.get("section") in ("unconnected_items", "schematic_parity"):
            errors += 1
        elif sev == "warning":
            warnings += 1
    return errors, warnings


async def kicad_check(a: dict) -> dict:
    kind = str(a.get("check") or "drc").lower()
    if kind not in ("drc", "erc"):
        raise KicadError("check must be drc (board design rules) or erc (schematic electrical rules)")
    sev = str(a.get("severity") or "all").lower()
    if sev not in ("all", "error", "warning"):
        raise KicadError("severity must be all, error or warning")
    root = _root()
    folder, stem = _project(root, a.get("project"))
    fname = _pick(folder, stem, ".kicad_pcb" if kind == "drc" else ".kicad_sch")
    async with _gate():
        with toolchain.scratch() as s:
            _stage(folder, s)
            (s / "out").mkdir()
            args = (["pcb", "drc"] if kind == "drc" else ["sch", "erc"]) + [
                "--exit-code-violations", "--format", "json", "--output", "out/report.json", fname]
            res = await toolchain.run("kicad-cli", args, root=s, timeout_s=RUN_TIMEOUT_S)
            report = s / "out" / "report.json"
            text = ""
            if report.is_file() and not report.is_symlink() and report.stat().st_size <= MAX_REPORT_BYTES:
                text = report.read_bytes().decode("utf-8", "replace")
    bad = _setup_or_refusal(res)
    if bad:
        return bad
    label = "DRC" if kind == "drc" else "ERC"
    out: dict = {"tool": "kicad_check", "check": kind, "project": _clean_str(fname, 90), "timed_out": bool(res.timed_out),
                 "output_truncated": bool(res.truncated)}
    parsed = None
    if text and not res.timed_out:
        try:
            parsed = hw_read.parse_kicad_json(text)
        except hw_read.HwError:
            parsed = None
    if parsed is None:
        why = (f"kicad-cli timed out after {RUN_TIMEOUT_S} s" if res.timed_out else
               "kicad-cli output exceeded its size limit and was stopped" if res.truncated else _first_line(res))
        out.update(status="FAIL", summary=f"FAIL: {label} on {fname} did not produce a report: {why}", rows=[], reason=why)
        return _finish(out, ("rows",))
    all_rows = parsed["rows"]
    errors, warnings = _tally(all_rows)
    rows = all_rows if sev == "all" else [r for r in all_rows if r.get("severity") == sev]
    status = "FAIL" if errors else ("WARN" if warnings else "PASS")
    by_rule: dict[str, int] = {}
    for r in all_rows:
        key = str(r.get("rule") or "?")[:60]
        by_rule[key] = by_rule.get(key, 0) + 1
    ranked = sorted(by_rule.items(), key=lambda kv: -kv[1])
    top = ", ".join(f"{k} x{v}" for k, v in ranked[:5])
    out.update(status=status, errors=errors, warnings=warnings, declared_counts=parsed["declared_counts"],
               kicad_version=parsed.get("kicad_version", ""), rows_total=len(rows), rows=rows[:MAX_ROWS],
               by_rule=dict(ranked[:40]),
               summary=f"{status}: {label} on {fname}: {errors} error(s), {warnings} warning(s)" + (f" ({top})" if top else ""),
               note="ran in a throwaway copy of the project; nothing was written beside the source")
    return _finish(out, ("rows", "by_rule"))


# ====================================================================================================== kicad_export
def _steps(target: str, pcb: str | None, sch: str | None, layers: object) -> list[tuple[list[str], str]]:
    """(args, label) per kicad-cli call. Outputs go under out/ in scratch."""
    fab = _layers(layers, FAB_LAYERS)
    if target in ("fab", "gerbers"):
        steps = [(["pcb", "export", "gerbers", "--layers", fab, "--output", "out/gerbers", pcb], "gerbers")]
        if target == "fab":
            steps.append((["pcb", "export", "drill", "--output", "out/gerbers", pcb], "drill"))
        return steps
    if target == "drill":
        return [(["pcb", "export", "drill", "--output", "out/gerbers", pcb], "drill")]
    if target == "pos":
        return [(["pcb", "export", "pos", "--output", "out/placement.pos", pcb], "pos")]
    if target == "board_pdf":
        return [(["pcb", "export", "pdf", "--layers", _layers(layers, PDF_LAYERS), "--output", "out/board.pdf", pcb], "pdf")]
    if target == "bom":
        return [(["sch", "export", "bom", "--output", "out/bom.csv", sch], "bom")]
    if target == "netlist":
        return [(["sch", "export", "netlist", "--output", "out/netlist.net", sch], "netlist")]
    return [(["sch", "export", "pdf", "--output", "out/schematic.pdf", sch], "pdf")]


def _manifest(out_dir: Path) -> list[dict]:
    rows = []
    for p in sorted(out_dir.rglob("*")):
        if len(rows) >= MAX_OUT_FILES:
            break
        if p.is_file() and not p.is_symlink():
            h = hashlib.sha256()
            with open(p, "rb") as f:
                for chunk in iter(lambda: f.read(1 << 16), b""):
                    h.update(chunk)
            rows.append({"file": p.relative_to(out_dir).as_posix(), "bytes": p.stat().st_size, "sha256": h.hexdigest()[:16]})
    return rows


def _bom_rows(path: Path) -> list[dict]:
    if not path.is_file() or path.stat().st_size > MAX_REPORT_BYTES:
        return []
    text = path.read_bytes().decode("utf-8", "replace")
    try:
        return [{str(k): str(v)[:80] for k, v in r.items() if k} for r in list(csv.DictReader(io.StringIO(text)))[:MAX_ROWS]]
    except csv.Error:
        return []


async def kicad_export(a: dict) -> dict:
    target = str(a.get("target") or "fab").lower()
    if target not in TARGETS:
        raise KicadError("target must be one of: " + ", ".join(TARGETS))
    root = _root()
    folder, stem = _project(root, a.get("project"))
    pcb = sch = None
    if target in ("fab", "gerbers", "drill", "pos", "board_pdf"):
        pcb = _pick(folder, stem, ".kicad_pcb")
    else:
        sch = _pick(folder, stem, ".kicad_sch")
    steps = _steps(target, pcb, sch, a.get("layers"))
    src = pcb or sch
    results: list[dict] = []
    bom: list[dict] = []
    failed = ""
    async with _gate():
        with toolchain.scratch() as s:
            _stage(folder, s)
            (s / "out" / "gerbers").mkdir(parents=True)
            for args, label in steps:
                res = await toolchain.run("kicad-cli", args, root=s, timeout_s=RUN_TIMEOUT_S)
                bad = _setup_or_refusal(res)
                if bad:
                    return bad
                results.append({"step": label, "ok": bool(res.ok), "timed_out": bool(res.timed_out),
                                "output_truncated": bool(res.truncated)})
                if not res.ok:
                    failed = (f"{label} timed out after {RUN_TIMEOUT_S} s" if res.timed_out else
                              f"{label} output exceeded its size limit" if res.truncated else f"{label}: {_first_line(res)}")
                    break
            files = _manifest(s / "out")
            if target == "bom" and not failed:
                bom = _bom_rows(s / "out" / "bom.csv")
    if not failed and not files:
        failed = "kicad-cli reported success but produced no files"
    status = "FAIL" if failed else "PASS"
    summary = (f"FAIL: export {target} of {src}: {failed}" if failed else
               f"PASS: exported {target} ({TARGETS[target]}) from {src}: {len(files)} file(s)")
    out = {"tool": "kicad_export", "target": target, "project": _clean_str(src, 90), "status": status, "summary": summary,
           "steps": results, "files": files, "files_total": len(files),
           "note": "files were made in a throwaway scratch folder and deleted; nothing was written beside the source. "
                   "Run hardware/pcb/export_fab.sh to refresh the committed fab files"}
    if failed:
        out["reason"] = failed
    if target == "bom":
        out["bom_rows"] = bom
    return _finish(out, ("bom_rows", "files", "steps"))


# ====================================================================================================== registry glue
def _fn(name: str, description: str, properties: dict, required: list[str]) -> dict:
    return {"type": "function", "function": {"name": name, "description": description, "parameters": {
        "type": "object", "properties": properties, "required": required}}}


_PROJECT = {"type": "string", "description": "KiCad project folder or file inside the hardware folder, e.g. "
            "pcb/iris_mic_pmod (default: the one project under hardware/pcb, the IRIS mic Pmod board)"}

TOOL_DEFINITIONS = [
    _fn("kicad_export", "Generate fabrication or documentation files for a KiCad project (the IRIS mic Pmod PCB) with kicad-cli "
        "and report the files made: target=fab (gerbers plus drill, like export_fab.sh), gerbers, drill, pos (placement), bom "
        "(bill of materials, rows returned), netlist, schematic_pdf, board_pdf. Use for 'export gerbers', 'make the BOM', "
        "'generate the fab files for the mic board'. Works in a throwaway scratch copy (nothing is written into hardware/); needs "
        "the owner's approval. Output is untrusted file text.",
        {"project": _PROJECT, "target": {"type": "string", "enum": list(TARGETS), "description": "default fab"},
         "layers": {"type": "array", "items": {"type": "string"},
                    "description": "optional KiCad layer names for gerbers/board_pdf, e.g. F.Cu, B.Cu, Edge.Cuts"}}, []),
    _fn("kicad_check", "Run the KiCad design-rule check (DRC, board) or electrical-rule check (ERC, schematic) with kicad-cli and "
        "report PASS/WARN/FAIL with each violation as a row (rule, message, severity, position). Use for 'run DRC on the mic "
        "board', 'does the PCB pass DRC', 'run ERC on the schematic', 'any KiCad errors'. Works on a throwaway copy of the "
        "project; needs the owner's approval. Output is untrusted file text.",
        {"project": _PROJECT, "check": {"type": "string", "enum": ["drc", "erc"], "description": "drc (default) or erc"},
         "severity": {"type": "string", "enum": ["all", "error", "warning"], "description": "which rows to list, default all"}}, []),
]


def _assess(tool: str):
    def fn(args: dict) -> "tuple[str, str]":
        """Ask on EVERY call: a program runs on owner files and exports files on disk (scratch only)."""
        what = ("exports fabrication/documentation files with kicad-cli" if tool == "kicad_export"
                else "runs the KiCad DRC/ERC check with kicad-cli")
        return "destructive", (f"{what} on a scratch copy of the KiCad project under hardware/ (the program you registered in "
                               f"hw_toolchains; fixed sub-commands, no shell, scrubbed environment, time and output limits)")
    return fn


for _tool in TOOL_NAMES:
    policy_decl.declare(_tool, policy_decl.ToolPolicy(
        policy="gated", egress="local", domain="exec", static_assess=_assess(_tool),
        runs_on="hub machine (the registered kicad-cli on a scratch copy of one KiCad project, via argv_runner: fixed "
                "sub-command tree, no shell, clean env, time and output limits; an approval card every call)",
        result_taint="file", transient=True))

_IMPL = {"kicad_export": kicad_export, "kicad_check": kicad_check}


async def run(name: str, args: dict, origin_device_id: str | None = None) -> dict:
    a = args if isinstance(args, dict) else {}
    fn = _IMPL.get(name)
    if fn is None:
        return {"ok": False, "error": f"unknown tool '{name}'"}
    try:
        return await fn(a)
    except KicadError as e:
        return {"ok": False, "error": _clean_str(str(e), 400)}
    except asyncio.CancelledError:
        raise
    except (OSError, ValueError, TypeError, KeyError) as e:
        log.warning("%s failed: %s", name, type(e).__name__)
        return {"ok": False, "error": f"the {name} run could not be completed ({type(e).__name__})"}
