"""Owner-registered external toolchains as hardened ``ArgvSpec`` values (W6-00c, invariants I-8, I-12).

Later tool families (``hdl_sim_run``, ``kicad_export``, ``latex_compile``, ``spice_run`` ...) never name a program: they call

    sp = toolchain.spec("iverilog", root)                 # None when the owner has not registered it
    res = await toolchain.run("iverilog", ["-g2012", "-o", "sim.vvp", "rtl/a.v"], root=root)

What this module guarantees (pinned by ``tests/test_toolchain.py``):

* PROGRAMS come only from the admin-only ``hw_toolchains`` setting (``[{name, exe}]``; name from a fixed set, ``exe`` an
  absolute ``.exe`` the owner registered). Never PATH, never model text. Refused when the exe is not a real ``.exe`` file,
  is inside the hub's data folder, a protected location, an allowed root or a scratch directory (a program the model can
  write must never be a program the hub runs), or changed on disk (``argv_runner`` re-checks).
* FIXED GRAMMARS, no model-written scripts (I-12): per program an exact flag grammar (``ArgvSpec``) plus
  :func:`check_args` for what a generic grammar cannot say. Refused: yosys ``-s``/``-c``/``-C``/``-T`` and any ``-p``
  value that is not in :data:`YOSYS_TEMPLATES` (and yosys script files ``.ys``/``.tcl`` as inputs), iverilog ``-c``/``-y``/
  ``-m``/``-f``, vvp ``-m``/``-M`` (VPI modules) and any .vvp that iverilog did not just compile in the same scratch folder (hash recorded; ``:vpi_module`` only for built-in names; native .vpi/.dll files refused), ngspice interactive mode and ``.control`` blocks, TeX shell escape
  (``-no-shell-escape`` / ``--untrusted`` (tectonic 0.17; older releases spelled it ``-Z untrusted``) are REQUIRED, ``-norc`` is prepended to latexmk and a ``latexmkrc`` in the working folder is refused, the TeX environment forces ``shell_escape=f``), kicad-cli only
  the fixed sub-command tree in :data:`KICAD_TREE`, vivado/code version queries only (no Tcl, no extension install).
  Input files must have the tool's source extension; ``@`` response files and ``--`` are refused by ``argv_runner``.
* CONFINEMENT. Every path argument is confined by ``ArgvSpec.path_root`` (symlink-resolved; no ``..``, UNC, ADS, device
  names, drive-relative). ``root`` must be inside :func:`allowed_roots` (default: the repo ``hardware/`` folder) or be a
  directory made by :func:`scratch`. Programs that read a compiled/working file (vvp) or write output (kicad-cli, tectonic, latexmk, ngspice) require a scratch
  ``root`` (copy the project there first: I-8) and run with it as cwd; the others run in a fresh private cwd. Outputs of
  iverilog/vvp/ngspice are fixed literal names written to that cwd, never to the source tree.
* PRE-SCAN. :func:`run` reads each input file (<= 2 MB) and refuses Verilog that calls ``$system`` / DPI, includes through a macro or opens
  non-literal or escaping paths (every `include is followed and scanned inside the root, :func:`prescan_tree`), TeX that uses ``\\write18`` / pipes / LuaTeX / absolute or ``..`` file names, SPICE with
  ``.control`` / ``shell`` / plugin or OSDI loads or escaping includes.
* LIMITS. Per-program timeout ceiling and output cap (:data:`LIMITS`), tree kill on timeout/overflow, scrubbed
  environment (``safe_env`` plus fixed non-secret extras), stdin closed, output redacted: all in ``argv_runner.run``.
  Every child also runs under ``argv_runner.child_limits`` (SA-W6-B M9): on Windows a Job Object (2 GiB per process, 16
  processes, kill-on-close, UI restrictions) assigned right after start, and a 200 MB cap on the scratch folder polled every
  0.25 s (the child tree is killed on exceed). Residual: no restricted token / AppContainer (a child can still READ files the
  hub user can read, and the quota is polled, so a fast writer can overshoot by a few hundred ms of disk speed).
"""
from __future__ import annotations

import contextlib
import json
import logging
import os
import re
import shutil
import tempfile
from pathlib import Path
from typing import Iterator

from hub.tools import argv_runner as ar

log = logging.getLogger("iris.tools.toolchain")

NAMES = ("iverilog", "vvp", "verilator", "yosys", "kicad-cli", "tectonic", "latexmk", "ngspice", "vivado", "code")
MAX_SCAN_BYTES = 2_000_000

# yosys: the ONLY -p values. Complete literal command strings; input files are positional (.v/.sv), never a script.
YOSYS_TEMPLATES = {
    "check": "hierarchy -auto-top; proc; check -assert",
    "stat": "hierarchy -auto-top; proc; opt; synth; stat",
    "xc7_stat": "hierarchy -auto-top; synth_xilinx -family xc7; stat",
}
# kicad-cli: first token = object, second = verb, third (export only) = format.
KICAD_TREE = {"pcb": {"export": {"gerbers", "drill", "pos", "svg", "pdf"}, "drc": set()},
              "sch": {"export": {"pdf", "svg", "netlist", "bom"}, "erc": set()}}
_KICAD_WORDS = frozenset({"export", "drc", "erc"}.union(*[f for t in KICAD_TREE.values() for f in (t["export"],)]))
# (timeout ceiling s, output cap bytes)
LIMITS = {"iverilog": (60, 64_000), "vvp": (120, 200_000), "verilator": (90, 64_000), "yosys": (120, 3_000_000),
          "kicad-cli": (180, 64_000), "tectonic": (180, 100_000), "latexmk": (180, 100_000), "ngspice": (120, 100_000),
          "vivado": (30, 16_000), "code": (15, 16_000)}
NEEDS_SCRATCH = frozenset({"vvp", "kicad-cli", "tectonic", "latexmk", "ngspice"})
_SRC_EXT = {"iverilog": (".v", ".sv", ".vh"), "verilator": (".v", ".sv", ".vh"), "yosys": (".v", ".sv", ".vh"),
            "tectonic": (".tex",), "latexmk": (".tex",), "ngspice": (".cir", ".sp", ".spice", ".net")}
_IDENT = re.compile(r"[A-Za-z_][A-Za-z0-9_$]{0,63}")
_KICAD_FILE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_. -]{0,80}\.kicad_(?:pcb|sch)")
_VVP_FILE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,60}\.vvp")
_LAYERS = re.compile(r"[A-Za-z0-9_.,]{1,200}")

_roots_override: list[Path] | None = None
_scratch_dirs: set[str] = set()


# ------------------------------------------------------------------------------------------------ roots / scratch
def _repo_hardware() -> Path:
    return Path(__file__).resolve().parents[2] / "hardware"


def allowed_roots() -> list[Path]:
    """Folders a toolchain may read project files from: the repo ``hardware/`` folder by default (UD-W6-3)."""
    if _roots_override is not None:
        return [Path(os.path.realpath(r)) for r in _roots_override]
    hw = _repo_hardware()
    return [Path(os.path.realpath(hw))] if hw.is_dir() else []


def set_allowed_roots(roots: "list[str | Path] | None") -> None:
    """Test / owner-code seam: replace the allowed project roots (None restores the default)."""
    global _roots_override
    _roots_override = None if roots is None else [Path(r) for r in roots]


def _inside(child: "str | Path", parent: "str | Path") -> bool:
    c, p = os.path.normcase(os.path.realpath(str(child))), os.path.normcase(os.path.realpath(str(parent)))
    try:
        return os.path.commonpath([c, p]) == p
    except ValueError:
        return False


def is_scratch(path: "str | Path") -> bool:
    return any(_inside(path, s) for s in _scratch_dirs)


@contextlib.contextmanager
def scratch() -> Iterator[Path]:
    """A fresh private directory (removed on exit) usable as ``root`` for programs that write output (I-8)."""
    d = Path(os.path.realpath(tempfile.mkdtemp(prefix="iris-toolchain-")))
    _scratch_dirs.add(str(d))
    try:
        yield d
    finally:
        _scratch_dirs.discard(str(d))
        shutil.rmtree(d, ignore_errors=True)


def confine(path: "str | Path") -> Path:
    """The real path of an existing project file/folder that lies inside an allowed root and is not protected.
    Raises ``argv_runner.ArgvRejected``. Use it to pick files to copy into a scratch root."""
    from hub.tools import file_system
    for root in allowed_roots():
        real = ar.validate_path_arg(os.fspath(path), root=root, must_exist=True, allow_absolute=True)
        if file_system.is_protected(Path(real)):
            raise ar.ArgvRejected("that file is a protected location")
        return Path(real)
    raise ar.ArgvRejected("no project folder is available for toolchains")


# ------------------------------------------------------------------------------------------------ registration
def registered(name: str) -> Path | None:
    """The owner-registered absolute exe for ``name`` (re-validated on every call), or None."""
    if name not in NAMES:
        return None
    try:
        from hub import settings
        entries = json.loads(settings.get("hw_toolchains") or "[]")
    except Exception as e:  # noqa: BLE001 - unreadable setting: nothing is registered
        log.warning("hw_toolchains unreadable: %s", type(e).__name__)
        return None
    for ent in entries if isinstance(entries, list) else []:
        if isinstance(ent, dict) and ent.get("name") == name and isinstance(ent.get("exe"), str):
            exe = Path(ent["exe"])
            if _exe_ok(exe):
                return exe
            log.warning("toolchain %s is registered but its exe was refused", name)
    return None


def _exe_ok(exe: Path) -> bool:
    from hub import settings
    from hub.tools import file_system
    try:
        if not exe.is_absolute() or exe.suffix.lower() != ".exe" or not exe.is_file():
            return False
        real = os.path.realpath(exe)
        if file_system.is_protected(Path(real)) or _inside(real, settings._hub_data_dir()):
            return False
        # a program inside a folder the model's tools can write is a program the model could replace
        return not any(_inside(real, r) for r in (*allowed_roots(), *_scratch_dirs))
    except (OSError, ValueError):
        return False


# ------------------------------------------------------------------------------------------------ grammars
def _grammar(name: str, root: Path, cwd_root: Path | None, pre: bool = False) -> dict:
    src = {"path_root": root, "allow_absolute_paths": True, "cwd_root": cwd_root}
    if name == "iverilog":
        return dict(flag_patterns=(r"-g(?:2001|2005|2009|2012)", r"-W(?:all|none|implicit|timescale|portbind|selfassign)",
                                   r"-D[A-Za-z_]\w{0,63}(?:=[A-Za-z0-9_.]{0,64})?"),
                    flags=frozenset({"-E"}) if pre else frozenset(),
                    fixed_values={"-t": frozenset({"null", "vvp"}), "-o": frozenset({"pre.v" if pre else "sim.vvp"})},
                    value_flags={"-I": "path", "-s": "text"}, positionals="path", max_positionals=40, **src)
    if name == "vvp":
        return dict(flags=frozenset({"-n"}), fixed_values={"-l": frozenset({"vvp.log"})}, positionals="text",
                    max_positionals=1, cwd_root=cwd_root)
    if name == "verilator":
        return dict(flags=frozenset({"--lint-only", "-Wall", "-Wno-fatal", "-sv"}), value_flags={"--top-module": "text"},
                    positionals="path", max_positionals=40, **src)
    if name == "yosys":
        return dict(flags=frozenset({"-q"}), fixed_values={"-p": frozenset(YOSYS_TEMPLATES.values())},
                    positionals="path", max_positionals=40, **src)
    if name == "kicad-cli":
        return dict(subcommands=frozenset(KICAD_TREE), lead_words=_KICAD_WORDS, flags=frozenset({"--black-and-white", "--exit-code-violations",
                    "--severity-error", "--use-drill-file-origin"}), value_flags={"--output": "path", "-o": "path",
                    "--layers": "text"}, fixed_values={"--format": frozenset({"json", "report"})},
                    positionals="text", max_positionals=3, path_root=root, cwd_root=cwd_root)
    if name == "tectonic":
        return dict(flags=frozenset({"--keep-logs", "--only-cached", "--untrusted"}), value_flags={"--outdir": "path"},
                    positionals="path", max_positionals=1,
                    env_extra={"shell_escape": "f", "openout_any": "p", "openin_any": "p"}, **src)
    if name == "latexmk":
        return dict(flags=frozenset({"-norc", "-pdf", "-no-shell-escape", "-halt-on-error", "-interaction=nonstopmode"}),
                    value_flags={"-outdir": "path"}, positionals="path", max_positionals=1,
                    env_extra={"shell_escape": "f", "openout_any": "p", "openin_any": "p"}, **src)
    if name == "ngspice":
        return dict(flags=frozenset({"-b", "-n"}), fixed_values={"-o": frozenset({"ngspice.log"})},
                    positionals="path", max_positionals=1, **src)
    if name == "vivado":
        return dict(flags=frozenset({"-version"}))
    return dict(flags=frozenset({"--version"}))           # code


_SUITE_PROGRAMS = frozenset({"iverilog", "vvp", "verilator", "yosys"})


def suite_env(name: str, exe: Path) -> dict:
    """PATH for OSS CAD Suite programs (iverilog/vvp/verilator/yosys). The suite ships its DLLs in ``<suite>/lib`` (yosys
    fails with 'libreadline8.dll not found' otherwise; the suite's own environment.bat prepends ``bin`` and ``lib``).
    The child gets exactly: the exe folder, the sibling ``lib`` folder and System32. Nothing else from the user's PATH.
    Only for a suite layout (``<suite>/bin/<exe>`` with ``<suite>/lib`` next to it)."""
    if name not in _SUITE_PROGRAMS or exe.parent.name.lower() != "bin" or not (exe.parent.parent / "lib").is_dir():
        return {}
    root = os.environ.get("SystemRoot") or r"C:\Windows"
    parts = [str(exe.parent), str(exe.parent.parent / "lib"), os.path.join(root, "System32")]
    return {"PATH": os.pathsep.join(parts)}


def spec(name: str, root: "str | Path | None" = None, *, pre: bool = False) -> "ar.ArgvSpec | None":
    """The hardened ``ArgvSpec`` for ``name`` or None (not registered / exe refused / ``root`` not allowed / the program
    needs a scratch root and ``root`` is not one). ``root`` defaults to the first allowed root."""
    exe = registered(name)
    if exe is None:
        return None
    needs_root = name not in ("vivado", "code")
    if needs_root:
        rt = Path(os.path.realpath(root if root is not None else (allowed_roots() or [Path(".")])[0]))
        if not rt.is_dir() or not (is_scratch(rt) or any(_inside(rt, a) for a in allowed_roots())):
            log.warning("toolchain %s: root refused", name)
            return None
        if name in NEEDS_SCRATCH and not is_scratch(rt):
            log.warning("toolchain %s needs a scratch root", name)
            return None
        cwd_root = rt if is_scratch(rt) else None
    else:
        rt, cwd_root = None, None
    kw = _grammar(name, rt, cwd_root, pre) if needs_root else _grammar(name, Path("."), None)
    if not needs_root:
        kw.pop("path_root", None)
        kw.pop("allow_absolute_paths", None)
        kw.pop("cwd_root", None)
    extra = suite_env(name, exe)
    if extra:
        kw["env_extra"] = {**dict(kw.get("env_extra") or {}), **extra}
    try:
        return ar.ArgvSpec(name=name, exe=exe, **kw)
    except ValueError as e:
        log.warning("toolchain %s spec refused: %s", name, e)
        return None


# ------------------------------------------------------------------------------------------------ extra argument rules
def _split(args: list, sp: "ar.ArgvSpec") -> tuple[list[tuple[str, str]], list[str]]:
    """(flag, value) pairs (value '' for plain flags) and positionals, using the spec's grammar. Raises ArgvRejected."""
    opts: list[tuple[str, str]] = []
    pos: list[str] = []
    valued = {*sp.value_flags, *sp.fixed_values}
    i = 0
    items = list(args)
    if sp.subcommands:
        pos.append(items[0] if items else "")
        i = 1
    while i < len(items):
        tok = items[i]
        i += 1
        if not isinstance(tok, str):
            raise ar.ArgvRejected("arguments must be strings")
        if tok in valued:
            if i >= len(items):
                raise ar.ArgvRejected(f"{tok} needs a value")
            opts.append((tok, items[i]))
            i += 1
        elif tok.startswith("-"):
            opts.append((tok, ""))
        else:
            pos.append(tok)
    return opts, pos


def check_args(name: str, args: list, sp: "ar.ArgvSpec | None" = None) -> list[str]:
    """Rules a generic ``ArgvSpec`` cannot express. Returns the input-file positionals; raises ``ArgvRejected``."""
    if name not in NAMES:
        raise ar.ArgvRejected("unknown toolchain")
    if isinstance(args, (str, bytes)) or not isinstance(args, (list, tuple)):
        raise ar.ArgvRejected("args must be a list")
    sp = sp or _stub_spec(name)
    opts, pos = _split(list(args), sp)
    flags = {f for f, _v in opts}
    vals = dict(opts)
    files = pos
    if name in ("iverilog", "verilator", "yosys", "tectonic", "latexmk", "ngspice"):
        if not files:
            raise ar.ArgvRejected("an input file is required")
        for f in files:
            if not f.lower().endswith(_SRC_EXT[name]):
                raise ar.ArgvRejected(f"input files must end in {', '.join(_SRC_EXT[name])} (never a script)")
    if name == "iverilog" and "-s" in vals and not _IDENT.fullmatch(vals["-s"]):
        raise ar.ArgvRejected("-s needs a plain module name")
    if name == "verilator" and "--top-module" in vals and not _IDENT.fullmatch(vals["--top-module"]):
        raise ar.ArgvRejected("--top-module needs a plain module name")
    if name == "vvp":
        if len(files) != 1 or not _VVP_FILE.fullmatch(files[0]):
            raise ar.ArgvRejected("vvp runs one compiled .vvp file from the working folder")
        files = []
    if name == "yosys" and "-p" not in vals:
        raise ar.ArgvRejected("yosys needs -p with one of the built-in templates: " + ", ".join(YOSYS_TEMPLATES))
    if name == "tectonic" and "--untrusted" not in flags:
        raise ar.ArgvRejected("tectonic must run with --untrusted")
    if name == "tectonic" and "--only-cached" not in flags:
        raise ar.ArgvRejected("tectonic must run with --only-cached (it never downloads its bundle during a run; "
                              "the owner pre-populates the cache)")
    if name == "latexmk" and "-no-shell-escape" not in flags:
        raise ar.ArgvRejected("latexmk must run with -no-shell-escape")
    if name == "ngspice" and not {"-b", "-n"} <= flags:
        raise ar.ArgvRejected("ngspice runs in batch mode only (-b -n)")
    if name == "kicad-cli":
        obj, rest = (pos[0] if pos else ""), pos[1:]
        tree = KICAD_TREE.get(obj)
        if tree is None or not rest or rest[0] not in tree:
            raise ar.ArgvRejected("kicad-cli: that sub-command is not allowed")
        verb, rest = rest[0], rest[1:]
        if verb == "export":
            if not rest or rest[0] not in tree["export"]:
                raise ar.ArgvRejected("kicad-cli: that export format is not allowed")
            rest = rest[1:]
        if len(rest) != 1 or not _KICAD_FILE.fullmatch(rest[0]) or "/" in rest[0] or "\\" in rest[0]:
            raise ar.ArgvRejected("kicad-cli takes one .kicad_pcb/.kicad_sch file name from the working folder")
        if "--layers" in vals and not _LAYERS.fullmatch(vals["--layers"]):
            raise ar.ArgvRejected("--layers has an unsupported value")
        files = []
    if name in ("vivado", "code") and (not flags or len(opts) != 1):      # bare `code` would open the editor
        raise ar.ArgvRejected(f"{name} only answers its version query")
    if name in ("vivado", "code") and pos:
        raise ar.ArgvRejected(f"{name} only answers its version query")
    return files


def _stub_spec(name: str) -> "ar.ArgvSpec":
    """A grammar-only view (no exe needed) so check_args works before a program is registered."""
    class _S:                      # noqa: D401 - minimal duck type for _split
        pass
    s = _S()
    kw = _grammar(name, Path("."), None)
    s.value_flags, s.fixed_values, s.subcommands = kw.get("value_flags", {}), kw.get("fixed_values", {}), kw.get("subcommands", frozenset())
    return s  # type: ignore[return-value]


# ------------------------------------------------------------------------------------------------ pre-scan
# SA-W6-B: the Verilog scan never matches raw source. Comments are removed (string and escaped-identifier aware), line
# continuations are joined, whitespace is collapsed, string literal bodies are masked for structural matching, and the SAME scan
# also runs over the output of `iverilog -E` (macros expanded, includes inlined) when iverilog is the program. Unknown
# directives are refused, a `$task` path operand must be a plain relative literal, and a bare identifier is accepted for
# $readmemh/$readmemb only when every parameter/localparam/defparam/override that can reach it resolves to such a literal.
_V_SAFE = re.compile(r"(?!/)(?!\\)[A-Za-z0-9_./ -]{1,120}")
_V_FILE_TASKS = ("fopen", "readmemh", "readmemb", "dumpfile", "writememh", "writememb")
_V_NEVER_TASKS = ("dumpports", "sdf_annotate", "freopen", "fdump")      # file-taking tasks that are not supported at all
_V_TASK = re.compile(r"\$(" + "|".join(_V_FILE_TASKS + _V_NEVER_TASKS) + r")(?![A-Za-z0-9_$])")
_V_STR = re.compile(r'"(?:[^"\\\n]|\\.)*"')
_V_BAD = re.compile(r'\$system\b|\bimport\s+"DPI(?:-C)?"|\$(?:load|vpi_|dlopen)', re.I)
_V_DIRECTIVES_OK = frozenset({"define", "undef", "ifdef", "ifndef", "else", "elsif", "endif", "timescale", "default_nettype",
                              "resetall", "celldefine", "endcelldefine", "include"})
_V_BENIGN_TASKS = frozenset({"display", "write", "monitor", "strobe", "finish", "stop", "time", "stime", "realtime", "random",
                             "urandom", "signed", "unsigned", "clog2", "bits", "fatal", "error", "warning", "info", "displayh",
                             "displayb", "writeh", "writeb", "fdisplay", "fwrite", "fclose", "fflush", "feof", "fgets",
                             "fscanf", "sformat", "swrite", "dumpvars", "dumpoff", "dumpon", "dumpall", "dumpflush"})
_V_DEFINE = re.compile(r"(?m)^[ \t]*`define[ \t]+([A-Za-z_]\w*)(\()?([^\n]*)")
_V_DIRECTIVE = re.compile(r"`([A-Za-z_]\w*)")
_V_PARAM_KW = re.compile(r"(?<![\w$])(?:parameter|localparam)(?![\w$])")
_V_NONPARAM_DECL = (r"(?<!`default_nettype )(?<![\w$])(?:reg|wire|integer|logic|string|bit|byte|input|output|inout|var|real|time|genvar|tri|wand|wor)"
                    r"(?![\w$])[^;]*?(?<![\w$.])%s(?![\w$])")
MAX_PRE_BYTES = 8_000_000
_V_FIX = (" Use a literal file name (a plain relative \"name.mem\" string) in $readmemh/$readmemb, or a parameter whose "
          "default (and every override) is one.")


def _v_strip(text: str) -> str:
    """Remove // and /* */ comments (string and escaped-identifier aware) and join backslash-newline continuations."""
    out: list[str] = []
    i, n = 0, len(text)
    while i < n:
        c = text[i]
        if c == '"':
            j = i + 1
            while j < n and text[j] != '"' and text[j] != "\n":
                j += 2 if text[j] == "\\" else 1
            out.append(text[i:j + 1])
            i = j + 1
        elif c == "/" and text.startswith("//", i):
            j = text.find("\n", i)
            out.append(" ")
            i = n if j < 0 else j
        elif c == "/" and text.startswith("/*", i):
            j = text.find("*/", i + 2)
            out.append(" ")
            i = n if j < 0 else j + 2
        elif c == "\\":
            if text[i + 1:i + 2] in ("\n", "\r"):                    # line continuation: joined (conservative)
                i += 3 if text[i + 1:i + 3] == "\r\n" else 2
                out.append(" ")
            else:                                                    # escaped identifier: runs to whitespace, may contain // or "
                j = i + 1
                while j < n and not text[j].isspace():
                    j += 1
                out.append(text[i:j])
                i = j
        else:
            out.append(c)
            i += 1
    return "".join(out)


def _v_norm(text: str) -> tuple[str, str]:
    """(normalised, masked): comments gone, whitespace collapsed; masked has every string body replaced by '_' (same length)."""
    norm = re.sub(r"[ \t\r\n\f\v]+", " ", _v_strip(text))
    return norm, _V_STR.sub(lambda m: '"' + "_" * (len(m.group(0)) - 2) + '"', norm)


def _v_defined(text: str) -> set[str]:
    return {m.group(1) for m in _V_DEFINE.finditer(_v_strip(text))}


def _v_includes(text: str) -> tuple[list[str], bool]:
    """(literal include paths, True when some `include is not a plain literal)."""
    norm, masked = _v_norm(text)
    lits: list[str] = []
    bad = False
    for m in re.finditer(r"`include(?![\w$])\s*", masked):
        if masked[m.end():m.end() + 1] == '"':
            j = masked.find('"', m.end() + 1)
            lits.append(norm[m.end() + 1:j])
        else:
            bad = True
    return lits, bad


def _safe_lit(lit: str) -> bool:
    return bool(_V_SAFE.fullmatch(lit)) and ".." not in lit and ":" not in lit


def _match_close(s: str, i: int) -> int:
    """Index of the bracket closing the one at ``s[i]`` (masked text), or -1."""
    depth = 0
    for j in range(i, len(s)):
        if s[j] in "([{":
            depth += 1
        elif s[j] in ")]}":
            depth -= 1
            if depth == 0:
                return j
    return -1


def _split_top(s: str, base: int = 0) -> list[tuple[int, int]]:
    out, depth, start = [], 0, 0
    for i, ch in enumerate(s):
        if ch in "([{":
            depth += 1
        elif ch in ")]}":
            depth -= 1
        elif ch == "," and depth == 0:
            out.append((base + start, base + i))
            start = i + 1
    out.append((base + start, base + len(s)))
    return out


def _lit_value(v: str) -> str | None:
    """The plain safe string literal ``v`` is, or None."""
    m = re.fullmatch(r'"([^"\\]*)"', v.strip())
    return m.group(1) if m and _safe_lit(m.group(1)) else None


def _v_param_decls(masked: str, norm: str) -> list[tuple[str, str, int]]:
    """(name, value text, offset) of every parameter / localparam item (header lists and body declarations)."""
    out: list[tuple[str, str, int]] = []
    for km in _V_PARAM_KW.finditer(masked):
        i, depth, n = km.end(), 0, len(masked)
        while i < n:
            ch = masked[i]
            if ch in "([{":
                depth += 1
            elif ch in ")]}":
                if depth == 0:
                    break
                depth -= 1
            elif ch == ";" and depth == 0:
                break
            i += 1
        for s, e in _split_top(masked[km.end():i], km.end()):
            seg = masked[s:e]
            em = re.search(r"(?<![=!<>])=(?!=)", seg)
            if not em:
                continue
            names = re.findall(r"[A-Za-z_][\w$]*", seg[:em.start()])
            if names:
                out.append((names[-1], norm[s + em.end():e], s))
    return out


def _v_check_value(nm: str, value: str, todo: list) -> None:
    v = value.strip()
    if not v or _lit_value(v) is not None:
        return
    if re.fullmatch(r"[A-Za-z_][\w$]*", v):                 # forwarding another parameter: that one is resolved too
        todo.append(v)
        return
    raise ar.ArgvRejected(f"an override of the file name parameter '{nm}' is not a plain relative string literal; refused." + _V_FIX)


def _v_resolve_readmem(parts: list[tuple[str, str]], idents: set[str]) -> None:
    """Statically resolve every identifier used as a $readmem operand over the whole design (``parts`` = (norm, masked) per
    file); raise ArgvRejected unless each resolves to plain safe literal file names everywhere it can be set."""
    if not idents:
        return
    decls = [[(nm, v, off) for nm, v, off in _v_param_decls(mk, nr)] for nr, mk in parts]
    todo, seen = list(idents), set()
    while todo:
        nm = todo.pop()
        if nm in seen:
            continue
        seen.add(nm)
        mine = [d for ds in decls for d in ds if d[0] == nm]
        if not mine:
            raise ar.ArgvRejected(f"the Verilog reads $readmem file name '{nm}' that is not a parameter with a literal default "
                                  "(a runtime reg / expression cannot be checked); refused." + _V_FIX)
        for _n, val, _o in mine:
            if _lit_value(val) is None:
                raise ar.ArgvRejected(f"the parameter '{nm}' used as a $readmem file name is not a plain relative string literal "
                                      "(no concatenation, escapes, '..', absolute paths or numbers); refused." + _V_FIX)
        for (nr, mk), ds in zip(parts, decls):
            if re.search(_V_NONPARAM_DECL % re.escape(nm), mk):
                raise ar.ArgvRejected(f"'{nm}' is also declared as a reg/wire/port; its value cannot be checked; refused." + _V_FIX)
            for dm in re.finditer(r"(?<![\w$])defparam(?![\w$])([^;]*);", mk):
                for s, e in _split_top(dm.group(1), dm.start(1)):
                    seg = mk[s:e]
                    em = re.search(r"(?<![=!<>])=(?!=)", seg)
                    if em and re.search(r"(?<![\w$])" + re.escape(nm) + r"\s*$", seg[:em.start()]):
                        _v_check_value(nm, nr[s + em.end():e], todo)
            for om in re.finditer(r"\.\s*" + re.escape(nm) + r"\s*\(", mk):
                close = _match_close(mk, om.end() - 1)
                if close < 0:
                    raise ar.ArgvRejected("unbalanced parameter override; refused")
                _v_check_value(nm, nr[om.end():close], todo)
            # a module that declares the parameter must be instantiated with NAMED overrides only (a positional
            # override cannot be matched to the parameter here)
            for mm in re.finditer(r"(?<![\w$])module(?![\w$])\s+([A-Za-z_][\w$]*)", mk):
                end = mk.find("endmodule", mm.end())
                end = len(mk) if end < 0 else end
                if not any(d[0] == nm and mm.start() <= d[2] <= end for d in ds):
                    continue
                for _nr2, mk2 in parts:
                    for im in re.finditer(r"(?<![\w$.`])" + re.escape(mm.group(1)) + r"\s*#\s*\(", mk2):
                        if re.search(r"(?<![\w$])module\s+$", mk2[:im.start()]):          # the declaration header itself
                            continue
                        if mk2[im.end():].lstrip()[:1] != ".":
                            raise ar.ArgvRejected(f"module '{mm.group(1)}' (file name parameter '{nm}') is instantiated with "
                                                  "positional parameter overrides; use named ones (.NAME(\"x.mem\")); refused.")


def _v_scan(text: str, macros: "set[str] | None", allow_line: bool = False) -> tuple[tuple[str, str], set[str]]:
    """Scan one Verilog text. Returns ((norm, masked), $readmem identifiers) for the design-level resolution."""
    stripped = _v_strip(text)
    norm = re.sub(r"[ \t\r\n\f\v]+", " ", stripped)
    masked = _V_STR.sub(lambda m: '"' + "_" * (len(m.group(0)) - 2) + '"', norm)
    if _V_BAD.search(norm):
        raise ar.ArgvRejected("the Verilog calls $system, DPI or loads a program; refused")
    if re.search(r"\$[A-Za-z0-9_$]*`|``", masked):
        raise ar.ArgvRejected("the Verilog builds a system task name or token with a macro; refused")
    for m in _V_DEFINE.finditer(stripped):
        body = m.group(3)
        if m.group(2) and "$" in body:
            raise ar.ArgvRejected("a function-like `define body contains $ (could build a system task); refused")
        for tm in re.finditer(r"\$([A-Za-z0-9_$]*)", body):
            if tm.group(1) not in _V_BENIGN_TASKS:
                raise ar.ArgvRejected("a `define body contains a $ that is not a plain benign system task; refused")
    idents: set[str] = set()
    for m in _V_TASK.finditer(masked):
        task = m.group(1)
        if task in _V_NEVER_TASKS:
            raise ar.ArgvRejected(f"the Verilog uses ${task}, which is not supported by the toolchain; refused")
        pm = re.match(r"\s*\(\s*", masked[m.end():])
        if not pm:
            raise ar.ArgvRejected("the Verilog opens a file path in an unrecognised form; refused")
        k = m.end() + pm.end()
        if masked[k:k + 1] == '"':
            j = masked.find('"', k + 1)
            lit = norm[k + 1:j]
            if masked[j + 1:].lstrip()[:1] not in (",", ")") or not _safe_lit(lit):
                raise ar.ArgvRejected("the Verilog opens a non-literal or escaping file path; refused")
            continue
        im = re.match(r"([A-Za-z_][\w$]*)\s*,", masked[k:])
        if im and task in ("readmemh", "readmemb"):
            idents.add(im.group(1))
            continue
        raise ar.ArgvRejected("the Verilog opens a non-literal or escaping file path; refused."
                              + (_V_FIX if task.startswith("readmem") else ""))
    lits, bad = _v_includes(text)
    if bad:
        raise ar.ArgvRejected("the Verilog includes a file through a macro or non-literal path; refused")
    for lit in lits:
        if not _safe_lit(lit):
            raise ar.ArgvRejected("the Verilog includes an escaping path; refused")
    known = set(macros or ()) | _v_defined(text)
    for m in _V_DIRECTIVE.finditer(masked):
        d = m.group(1)
        if d in _V_DIRECTIVES_OK or d in known or (allow_line and d == "line"):
            continue
        raise ar.ArgvRejected(f"the Verilog uses a compiler directive or macro `{d} that is not allowed or not defined; refused")
    if re.search(r"`(?![A-Za-z_])", masked):
        raise ar.ArgvRejected("the Verilog uses a stray backtick; refused")
    return (norm, masked), idents


# TeX: patterns run on comment-stripped, whitespace-collapsed text (so a split-line \let or a comment between tokens cannot hide)
_TEX_BAD = re.compile(r"\\(?:immediate\s*)?write\s*18|\\input\s*\{?\s*\||\\ShellEscape|\\pdfshellescape|\\directlua|\\luaexec"
                      r"|\\usepackage(?:\[[^\]]*\])?\{(?:shellesc|catchfile)\}|\\openin\s*\d*\s*=?\s*\|", re.I)
# control sequences / notation that build other control sequences or change how characters are read
_TEX_FORBID = re.compile(r"\\(?:catcode|csname|scantokens|detokenize|endlinechar|everyeof|readline|read|newlinechar|lowercase|"
                         r"uppercase|special|unexpanded|futurelet|expandafter)(?![A-Za-z])|\^\^")
# \@-internals (\@nameuse, \@input, \@firstofone ...) and \makeatletter reach the same primitives under other names: refused in every
# scanned file (main file AND local .sty/.cls)
_TEX_AT = re.compile(r"\\makeatletter|\\@")
_TEX_FILE_ALT = ("input|include|subfile|openin|openout|read|write|includegraphics|InputIfFileExists|lstinputlisting|verbatiminput|"
                 "includepdf|import|subimport|usepackage|RequirePackage|documentclass|LoadClass")
_TEX_ALIAS = re.compile(r"\\(?:let|futurelet)\b.{0,100}?\\(?:" + _TEX_FILE_ALT + r")(?![A-Za-z])")
_TEX_DEF_ALIAS = re.compile(r"\\[gex]?def\b[^{]{0,60}\{[^}]{0,200}\\(?:" + _TEX_FILE_ALT + r")(?![A-Za-z])")
_TEX_FILE_MACROS = ("input", "include", "subfile", "openin", "openout", "includegraphics", "InputIfFileExists", "lstinputlisting",
                    "verbatiminput", "includepdf", "bibliography", "addbibresource", "usepackage", "RequirePackage",
                    "documentclass", "LoadClass", "import", "subimport", "loadglsentries", "bibliographystyle")
# `@` is NOT a letter in the main file: \input@x is \input followed by the file name "@x" (refused as not plain)
_TEX_MACRO = re.compile(r"\\(" + "|".join(_TEX_FILE_MACROS) + r")(?![A-Za-z])")
_TEX_PLAIN = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,63}(?:/[A-Za-z0-9_][A-Za-z0-9_.-]{0,63}){0,4}")
_TEX_RECURSE = {"input": ("", ".tex"), "include": (".tex",), "subfile": (".tex",), "InputIfFileExists": ("", ".tex"),
                "usepackage": (".sty",), "RequirePackage": (".sty",), "documentclass": (".cls",), "LoadClass": (".cls",)}
# ngspice: after joining `+` continuation lines every dot-card must be on this allowlist (anything else, incl. .control, .osdi,
# .pre_osdi, .csparam, .load, .write, .hardcopy, .exec, is refused); .include/.inc/.lib targets are followed (prescan_design)
_SP_CARDS = frozenset({"title", "param", "model", "subckt", "ends", "tran", "ac", "dc", "op", "noise", "tf", "meas", "measure",
                       "print", "plot", "save", "options", "option", "end", "global", "ic", "nodeset", "temp", "func", "include",
                       "inc", "lib", "endl", "probe", "sens", "pz", "disto", "four", "step", "if", "else", "elseif", "endif"})
_SP_BAD = re.compile(r"\b(?:shell|system|filesource|input_file|exec|osdi|pre_osdi|codemodel|csparam)\b|\bfile\s*=", re.I)
MAX_SCAN_FILES = 100
MAX_SCAN_DEPTH = 8


def _path_unsafe(p: str) -> bool:
    return (not p) or p.startswith(("/", "\\")) or ".." in re.split(r"[\\/]", p) or ":" in p or "|" in p or p.startswith("~")


def _tex_norm(text: str) -> str:
    """Comments removed (``\\%`` is not a comment), whitespace collapsed."""
    out: list[str] = []
    i, n = 0, len(text)
    while i < n:
        c = text[i]
        if c == "\\":
            out.append(text[i:i + 2])
            i += 2
        elif c == "%":
            j = text.find("\n", i)
            i = n if j < 0 else j
        else:
            out.append(c)
            i += 1
    return re.sub(r"\s+", " ", "".join(out))


def _sp_lines(text: str) -> list[str]:
    """Logical netlist lines: ``+`` continuation lines are joined onto the previous line."""
    out: list[str] = []
    for raw in text.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        s = raw.strip()
        if s.startswith("+") and out:
            out[-1] += " " + s[1:]
        else:
            out.append(s)
    return out


def _sp_includes(text: str) -> list[str]:
    """File operands of .include/.inc/.lib cards (quoted paths with spaces handled). Raises ArgvRejected on an unsafe one."""
    out: list[str] = []
    for line in _sp_lines(text):
        m = re.match(r"(?i)\.(include|inc|lib)\s+(.*)$", line)
        if not m:
            continue
        rest = m.group(2).strip()
        if rest[:1] in ("'", '"'):
            j = rest.find(rest[0], 1)
            if j < 0:
                raise ar.ArgvRejected("the netlist has an unterminated quoted include path; refused")
            path, tail = rest[1:j], rest[j + 1:].split()
        else:
            parts = rest.split()
            path, tail = (parts[0] if parts else ""), parts[1:]
        if m.group(1).lower() == "lib" and not tail and rest[:1] not in ("'", '"'):
            continue                                      # `.lib NAME` opens a library section, it names no file
        if _path_unsafe(path) or not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_./ -]*", path):
            raise ar.ArgvRejected("the netlist includes an escaping or non-plain path; refused")
        out.append(path)
    return out


def _tex_operands(text: str) -> list[tuple[str, str]]:
    """(macro, operand) for every file-taking macro. Raises ArgvRejected unless each operand is a plain literal file name."""
    text = _tex_norm(text)
    out: list[tuple[str, str]] = []
    for m in _TEX_MACRO.finditer(text):
        macro, i = m.group(1), m.end()
        n = len(text)
        while i < n and text[i] in " \t\r\n":
            i += 1
        if macro in ("openin", "openout"):
            sm = re.match(r"(?:\d+|\\[A-Za-z@]+)\s*=?\s*", text[i:])
            if sm:
                i += sm.end()
        for _ in range(2):                                         # optional [..] arguments
            if i < n and text[i] == "[":
                j = text.find("]", i)
                if j < 0:
                    raise ar.ArgvRejected("the document has an unterminated option list; refused")
                i = j + 1
                while i < n and text[i] in " \t\r\n":
                    i += 1
        count = 2 if macro in ("import", "subimport") else 1
        for _ in range(count):
            if i < n and text[i] == "{":
                j = text.find("}", i)
                if j < 0:
                    raise ar.ArgvRejected("the document has an unterminated file argument; refused")
                operand, i = text[i + 1:j], j + 1
                while i < n and text[i] in " \t\r\n":
                    i += 1
            else:
                rm = re.match(r"[^\s{}\\%]*", text[i:])
                operand, i = (rm.group(0) if rm else ""), i + (rm.end() if rm else 0)
            parts = operand.split(",") if macro in ("usepackage", "RequirePackage", "bibliography", "addbibresource") else [operand]
            for part in parts:
                part = part.strip()
                if not _TEX_PLAIN.fullmatch(part):
                    raise ar.ArgvRejected("the document names a file that is not a plain literal name; refused")
                out.append((macro, part))
    return out


def prescan(name: str, text: str, macros: "set[str] | None" = None) -> None:
    """Refuse source text that escapes the sandbox (one file; :func:`prescan_design` follows includes). Raises ArgvRejected."""
    if name in ("iverilog", "verilator", "yosys"):
        parts, idents = _v_scan(text, macros)
        _v_resolve_readmem([parts], idents)
    elif name in ("tectonic", "latexmk"):
        norm = _tex_norm(text)
        if _TEX_BAD.search(norm):
            raise ar.ArgvRejected("the document uses shell escape, pipes or Lua; refused")
        if _TEX_AT.search(norm):
            raise ar.ArgvRejected("the document uses internal @-macros or \\makeatletter; refused")
        if _TEX_ALIAS.search(norm) or _TEX_DEF_ALIAS.search(norm):
            raise ar.ArgvRejected("the document aliases a file macro with \\let/\\def; refused")
        if _TEX_FORBID.search(norm):
            raise ar.ArgvRejected("the document changes how TeX reads characters or builds control sequences; refused")
        _tex_operands(text)
    elif name == "ngspice":
        for line in _sp_lines(text):
            if line.startswith("."):
                card = re.match(r"\.([A-Za-z_]\w*)", line)
                if not card or card.group(1).lower() not in _SP_CARDS:
                    raise ar.ArgvRejected(f"the netlist uses a dot-card that is not allowed ({line.split()[0][:20]}); refused")
            if _SP_BAD.search(line):
                raise ar.ArgvRejected("the netlist has .control/shell/system/plugin/file content; refused")
        _sp_includes(text)


def _read_scannable(real: str) -> str:
    p = Path(real)
    if not p.is_file():
        raise ar.ArgvRejected("input is not a file")
    if p.stat().st_size > MAX_SCAN_BYTES:
        raise ar.ArgvRejected("input file is too large to scan (max 2 MB)")
    return p.read_text(encoding="utf-8", errors="replace")


def _find_in(root: Path, bases: list[Path], rel: str, exts: tuple[str, ...]) -> str | None:
    found = _find_all(root, bases, rel, exts)
    return found[0] if found else None


def _find_all(root: Path, bases: list[Path], rel: str, exts: tuple[str, ...]) -> list[str]:
    """EVERY existing file ``rel`` could resolve to across all search locations and extension orders (a compiler picks one of
    them; we cannot know which, so all are scanned). Only paths inside ``root`` count."""
    out: list[str] = []
    for base in bases:
        for ext in exts:
            cand = rel if (ext == "" or rel.lower().endswith(ext)) else rel + ext
            try:
                real = ar.validate_path_arg(str(base / cand), root=root, must_exist=True, allow_absolute=True)
            except ar.ArgvRejected:
                continue
            if Path(real).is_file() and real not in out:
                out.append(real)
    return out


def prescan_design(name: str, paths: "list[str]", root: Path, incdirs: "list[str] | None" = None,
                   macros: "set[str] | None" = None) -> int:
    """Scan every input in ``paths`` and every file they pull in (Verilog `include, TeX \\input/\\include/\\subfile/local
    packages, ngspice .include/.lib), all resolved inside ``root`` (and the vetted ``incdirs``). Verilog is also resolved as ONE
    design (parameter overrides across files). Returns the number of files scanned. Raises ArgvRejected."""
    seen: dict[str, str] = {}
    dirs = [Path(d) for d in (incdirs or [])]
    verilog = name in ("iverilog", "verilator", "yosys")

    def walk(real: str, depth: int) -> None:
        key = os.path.normcase(real)
        if key in seen:
            return
        if depth > MAX_SCAN_DEPTH or len(seen) >= MAX_SCAN_FILES:
            raise ar.ArgvRejected("the project includes too many or too deeply nested files to scan; refused")
        text = _read_scannable(real)
        seen[key] = text
        here = Path(real).parent
        if verilog:
            lits, bad = _v_includes(text)
            if bad:
                raise ar.ArgvRejected("the Verilog includes a file through a macro or non-literal path; refused")
            for lit in lits:
                if not _safe_lit(lit):
                    raise ar.ArgvRejected("the Verilog includes an escaping path; refused")
                found = _find_all(root, [here, root, *dirs], lit, ("",))
                if not found:
                    raise ar.ArgvRejected("an `include file cannot be found inside the project; refused")
                for f in found:
                    walk(f, depth + 1)
        elif name in ("tectonic", "latexmk"):
            prescan(name, text)
            for macro, operand in _tex_operands(text):
                exts = _TEX_RECURSE.get(macro)
                if exts:
                    # TeX order: name.tex before name, the working folder (root) before the including file's folder
                    found = _find_all(root, [root, here], operand,
                                      exts if macro in ("usepackage", "RequirePackage", "documentclass", "LoadClass") else (".tex", *exts))
                    if not found and macro in ("input", "include", "subfile"):
                        raise ar.ArgvRejected("an \\input/\\include file cannot be found inside the project; refused")
                    for f in found:
                        walk(f, depth + 1)
        elif name == "ngspice":
            prescan(name, text)                        # dot-cards / includes of THIS file before following any of them
            for inc in _sp_includes(text):
                found = _find_all(root, [here, root], inc, ("",))
                if not found:
                    raise ar.ArgvRejected("an included netlist/library cannot be found inside the project; refused")
                for f in found:
                    walk(f, depth + 1)

    for p in paths:
        walk(ar.validate_path_arg(p, root=root, must_exist=True, allow_absolute=True), 0)
    if verilog:
        defined = set(macros or ()).union(*[_v_defined(t) for t in seen.values()])
        parts, idents = [], set()
        for t in seen.values():
            pr, ids = _v_scan(t, defined)
            parts.append(pr)
            idents |= ids
        _v_resolve_readmem(parts, idents)
    return len(seen)


def prescan_tree(name: str, path: str, root: Path, incdirs: "list[str] | None" = None) -> int:
    """Single-input form of :func:`prescan_design`."""
    return prescan_design(name, [path], root, incdirs)


def prescan_preprocessed(text: str) -> None:
    """Scan the output of ``iverilog -E`` (macros expanded, includes inlined, ``line`` directives allowed) as one design."""
    parts, idents = _v_scan(text, set(), allow_line=True)
    _v_resolve_readmem([parts], idents)


def _incdirs(args: list, sp: "ar.ArgvSpec", root: Path) -> list[str]:
    out = []
    for flag, val in _split(list(args), sp)[0]:
        if flag == "-I":
            out.append(ar.validate_path_arg(val, root=root, must_exist=True, allow_absolute=True))
    return out


SCRATCH_QUOTA_BYTES = 200 * 1024 * 1024


def _limits(rt: "Path | None") -> "ar.ChildLimits":
    """SA-W6-B M9: Job Object (memory / process caps, kill-on-close; Windows) + scratch disk quota for every toolchain child."""
    return ar.ChildLimits(quota_dir=str(rt) if rt is not None and is_scratch(rt) else "", quota_bytes=SCRATCH_QUOTA_BYTES)


def _cmd_macros(args: list) -> set[str]:
    return {m.group(1) for a in args if isinstance(a, str) and (m := re.match(r"-D([A-Za-z_]\w*)", a))}


# ------------------------------------------------------------------------------------------------ vvp / latexmk guards
BUILTIN_VPI = frozenset({"system", "vhdl_sys", "v2005_math", "v2009", "va_math", "vhdl_textio"})
_VPI_LINE = re.compile(r'(?m)^[ \t]*:vpi_module\b[^\n]*')
_VPI_OK = re.compile(r'[ \t]*:vpi_module[ \t]+"([^"\r\n]{1,300})"[ \t]*;?[ \t]*\r?')
NATIVE_EXT = (".vpi", ".vpl", ".dll", ".so", ".dylib", ".cm", ".osdi")
_produced: dict[str, str] = {}                  # normcased path of a scratch .vvp -> sha256 of what iverilog wrote


def _sha(p: Path) -> str:
    import hashlib
    return hashlib.sha256(p.read_bytes()).hexdigest()


def _walk_files(root: Path, limit: int = 3000) -> Iterator[Path]:
    n = 0
    for dp, _dn, fns in os.walk(root):
        for fn in fns:
            n += 1
            if n > limit:
                raise ar.ArgvRejected("the working folder has too many files; refused")
            yield Path(dp) / fn


def _vpi_builtin(ref: str) -> bool:
    """A ``:vpi_module`` operand is acceptable only when it names one of the BUILTIN_VPI modules. Older iverilog writes the
    bare name ("system"); the Windows builds (OSS CAD Suite, iverilog 12+) write the full path of the module shipped next to
    the registered iverilog ("C:\\...\\lib\\ivl\\system.vpi", often as an 8.3 short path): that is accepted ONLY when its
    folder is the ``lib/ivl`` folder of the registered iverilog and the file stem is a built-in name. Anything else
    (another folder, another name, a path into scratch) is refused."""
    if re.fullmatch(r"[A-Za-z0-9_]+", ref):
        return ref in BUILTIN_VPI
    ivl = registered("iverilog")
    if ivl is None:
        return False
    try:
        mod = Path(ref)
        if mod.suffix.lower() != ".vpi" or mod.stem not in BUILTIN_VPI or not mod.is_absolute():
            return False
        want = os.path.normcase(os.path.realpath(ivl.parent.parent / "lib" / "ivl"))
        return os.path.normcase(os.path.realpath(mod.parent)) == want and mod.is_file()
    except (OSError, ValueError):
        return False


def _guard_vvp(root: Path, vvp_file: str) -> None:
    for f in _walk_files(root):
        if f.suffix.lower() in NATIVE_EXT:
            raise ar.ArgvRejected("the working folder contains a native plug-in (.vpi/.dll/...); refused")
    real = ar.validate_path_arg(vvp_file, root=root, must_exist=True)
    want = _produced.get(os.path.normcase(real))
    if want is None or want != _sha(Path(real)):
        raise ar.ArgvRejected("vvp only runs a .vvp that iverilog just compiled in this folder; compile it first")
    text = _read_scannable(real)
    for line in _VPI_LINE.findall(text):
        m = _VPI_OK.fullmatch(line)
        if not m or not _vpi_builtin(m.group(1)):
            raise ar.ArgvRejected("the .vvp loads a VPI module that is not built in; refused")


def _guard_latexmk(root: Path) -> None:
    for f in _walk_files(root):
        if f.name.lower() in ("latexmkrc", ".latexmkrc"):
            raise ar.ArgvRejected("the working folder has a latexmkrc (it can run programs); refused")


async def _preprocess_scan(args: list, files: list, sp: "ar.ArgvSpec", rt: Path) -> "ar.RunResult | None":
    """Run ``iverilog -E -o pre.v`` (preprocess only: no elaboration, no simulation) in the scratch folder and scan its OUTPUT
    (macros expanded, includes inlined, comments gone) with the same Verilog rules. Returns a RunResult to hand back when the
    preprocessor failed or the output was refused, else None. When no pre.v appears (a fake runner) the source scan stands alone."""
    pre_sp = spec("iverilog", rt, pre=True)
    if pre_sp is None:
        return ar.RunResult(ok=False, returncode=-1, refused=True, error="refused: could not set up the preprocessing pass")
    pre_args: list = ["-E", "-o", "pre.v"]
    it = iter(args)
    for tok in it:
        if tok in ("-o", "-t", "-s"):
            next(it, None)
        else:
            pre_args.append(tok)
    out = Path(rt) / "pre.v"
    if out.exists():
        out.unlink()
    with ar.child_limits(_limits(rt)):
        res = await ar.run(["iverilog", *pre_args], allow=pre_sp, timeout_s=LIMITS["iverilog"][0], cwd=pre_sp.cwd_root,
                           max_output=LIMITS["iverilog"][1])
    if not res.ok:
        return res
    if not out.is_file():
        return None
    try:
        if out.stat().st_size > MAX_PRE_BYTES:
            raise ar.ArgvRejected("the preprocessed Verilog is too large to scan (macro expansion bomb); refused")
        prescan_preprocessed(out.read_text(encoding="utf-8", errors="replace"))
    except ar.ArgvRejected as e:
        return ar.RunResult(ok=False, returncode=-1, refused=True, error=f"refused: {e}")
    finally:
        with contextlib.suppress(OSError):
            out.unlink()
    return None


# ------------------------------------------------------------------------------------------------ run
async def run(name: str, args: list, *, root: "str | Path | None" = None, timeout_s: float | None = None,
              max_output: int | None = None) -> "ar.RunResult":
    """Validate, pre-scan and run ``name`` through ``argv_runner.run``. Never raises for a refusal: returns
    ``RunResult(ok=False, refused=True, error=...)``. ``root``: see :func:`spec` (scratch roots also become the cwd)."""
    def refuse(msg: str) -> "ar.RunResult":
        return ar.RunResult(ok=False, returncode=-1, refused=True, error=f"refused: {msg}")

    sp = spec(name, root)
    if sp is None:
        return refuse(f"{name} is not set up (register it in hw_toolchains, and use an allowed or scratch folder)")
    try:
        if isinstance(args, (str, bytes)) or not isinstance(args, (list, tuple)):
            raise ar.ArgvRejected("args must be a list")
        args = list(args)
        if name == "latexmk":                    # never read ~/.latexmkrc or ./latexmkrc (they can run programs)
            args = ["-norc", *[a for a in args if a != "-norc"]]
        files = check_args(name, args, sp)
        rt = sp.path_root
        scratch_root = rt is not None and is_scratch(rt)
        if files and rt is not None:
            incs = _incdirs(args, sp, rt) if name == "iverilog" else []
            prescan_design(name, files, rt, incs, _cmd_macros(args))
            if name == "iverilog" and scratch_root and "-E" not in args:
                refused = await _preprocess_scan(args, files, sp, rt)
                if refused is not None:
                    return refused
        if name == "latexmk" and rt is not None:
            _guard_latexmk(rt)
        if name == "vvp" and sp.cwd_root is not None:
            _guard_vvp(Path(sp.cwd_root), [a for a in args if isinstance(a, str) and a.lower().endswith(".vvp")][-1])
        out_vvp = None
        if name == "iverilog" and scratch_root and "-o" in args:
            out_vvp = Path(rt) / "sim.vvp"
            _produced.pop(os.path.normcase(str(out_vvp)), None)
            if out_vvp.exists():
                out_vvp.unlink()                 # whatever is there afterwards was written by iverilog, not planted
        limit_t, limit_o = LIMITS[name]
        cwd = sp.cwd_root                       # set only for a scratch root (else argv_runner makes a private cwd)
        with ar.child_limits(_limits(rt)):
            res = await ar.run([name, *args], allow=sp, timeout_s=min(float(timeout_s or limit_t), limit_t), cwd=cwd,
                               max_output=min(int(max_output or limit_o), limit_o))
        if out_vvp is not None and out_vvp.is_file() and res.ok and dict(_split(args, sp)[0]).get("-t", "vvp") == "vvp":
            _produced[os.path.normcase(os.path.realpath(out_vvp))] = _sha(out_vvp)
        return res
    except ar.ArgvRejected as e:
        return refuse(str(e))
    except (OSError, ValueError, TypeError) as e:
        return refuse(f"bad request ({type(e).__name__})")
