"""Developer reads (W6-10): code_outline, traceback_to_source, yaml_check, toml_check, sqlite_query, docker_status,
wsl_status, dev_env_info, shell_explain, ci_status, pydoc_lookup, license_scan.

"What is in this file", "where did that error come from", "is this config valid", "what's in my notes database",
"what containers are running", "is Docker/WSL up", "what do I have installed", "what does this command do", "did CI pass",
"how do I use json.loads", "what licences do my packages have". Every tool is READ-ONLY: nothing is written, executed
(other than a fixed read-only program argv), imported or fetched with model-chosen text.

How each one stays inside its lane (invariants I-2, I-4, I-8; tests in ``tests/test_dev_read2.py``):

* FILES (code_outline, yaml_check, toml_check, license_scan node mode): the file sandbox root + ``is_protected``, no UNC /
  device (``\\\\?\\``) path, no alternate data stream, no drive-relative ``C:x``, no symlink or junction escape (the path is
  resolved before the check), byte caps before parsing. traceback_to_source reads ONLY files inside a registered
  ``dev_projects`` root.
* sqlite_query: the database must be listed in the owner's ``sqlite_allowed`` setting. It is opened with the ``mode=ro`` URI,
  ``query_only``, a SQLite AUTHORIZER that allows only SELECT / READ / FUNCTION / RECURSIVE (so no ATTACH, PRAGMA, DML, DDL,
  transaction control or load_extension), single statement, 5 s progress-handler deadline, 500-row cap, per-cell caps.
  ``hub/iris.db``, anything in the hub data folder, forge stores and every protected path are refused even if listed.
  Cell content is arbitrary, so the result is marked untrusted with source ``private``.
* yaml_check parses with PyYAML ``SafeLoader`` only (no Python object construction); the node graph is composed first and its
  EXPANDED size is bounded (alias/anchor bombs and recursive anchors are refused) before anything is constructed. Values are
  never echoed, only key names and value types. toml_check uses the stdlib ``tomllib``.
* pydoc_lookup NEVER imports: modules are located with ``PathFinder`` (no import of parent packages) in the stdlib and
  site-packages folders only, and documented from the parsed AST.
* docker_status / wsl_status / dev_env_info / ci_status start a program only through ``argv_runner`` with a fixed grammar
  (``docker ps|images``, ``wsl -l -v|--status``, ``<tool> --version``, ``gh api <fixed GET endpoint>`` with no flags at all,
  so no method override or body is expressible).
* shell_explain is a static explainer: it never starts anything.
"""
from __future__ import annotations

import ast
import asyncio
import importlib.machinery
import json
import logging
import os
import re
import sqlite3
import sys
import sysconfig
import time
import tomllib
from pathlib import Path

from hub import logs, text_safety
from hub.tools import argv_runner as ar
from hub.tools import file_system, policy_decl
from hub.tools.system_read import ToolError, _fn

log = logging.getLogger("iris.tools.dev_read2")

TOOL_NAMES = ("code_outline", "traceback_to_source", "yaml_check", "toml_check", "sqlite_query", "docker_status",
              "wsl_status", "dev_env_info", "shell_explain", "ci_status", "pydoc_lookup", "license_scan")
DEV_READ2_TOOL_NAMES = frozenset(TOOL_NAMES)

MAX_ROWS = 500
MAX_LIST = 200
MAX_RESULT_CHARS = 14_000
MAX_STR = 300
CODE_MAX_BYTES = 1_000_000
CONFIG_MAX_BYTES = 1_000_000
INLINE_MAX_CHARS = 200_000
SOURCE_MAX_BYTES = 2_000_000
SQL_MAX_CHARS = 4000
SQL_TIMEOUT_S = 5.0
SQLITE_CELL = 300
SQLITE_COLS = 50
YAML_MAX_NODES = 100_000
YAML_MAX_DEPTH = 64
YAML_MAX_DOCS = 50
TB_MAX_CHARS = 20_000
TB_MAX_FRAMES = 30
CMD_MAX_CHARS = 2000
PROC_TIMEOUT_S = 15.0
LOG_TAIL_LINES = 60
LOG_MAX_BYTES = 5_000_000

_CTRL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")
_ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")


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
    """Keep the serialised result within MAX_RESULT_CHARS: halve the biggest list, then shorten, then empty. Bounded."""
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


def _finish(out: dict, keys: tuple[str, ...] = (), source: str | None = "file") -> dict:
    res = {"ok": True, **_fit(_clean(out), keys)}
    return file_system.mark_untrusted_file(res, source) if source else res


def _fail(msg: str) -> dict:
    return {"ok": False, "error": _clean_str(msg, 400)}


# ====================================================================================================== path helpers
def _plain_path(raw: object, what: str = "path") -> str:
    """Refuse every path FORM that can escape or alias: control chars, UNC / device, ADS, drive-relative."""
    if not isinstance(raw, str) or not raw.strip():
        raise ToolError(f"give a {what}")
    s = raw.strip()
    if len(s) > 400 or _CTRL.search(s) or '"' in s or "\n" in s or text_safety.has_invisible(s):
        raise ToolError(f"{what} must be a plain path")
    if s.startswith(("\\\\", "//")):
        raise ToolError(f"{what}: UNC and device paths are not allowed")
    if re.match(r"^[A-Za-z]:(?![\\/])", s):
        raise ToolError(f"{what}: drive-relative paths (C:name) are not allowed")
    rest = s[2:] if re.match(r"^[A-Za-z]:", s) else s
    if ":" in rest or "*" in s or "?" in s or "<" in s or ">" in s or "|" in s:
        raise ToolError(f"{what}: alternate data streams and wildcards are not allowed")
    return s


def _sandbox(raw: object, *, want: str = "file") -> Path:
    s = _plain_path(raw)
    try:
        p = file_system._safe_path(s)
    except PermissionError as e:
        raise ToolError(str(e)) from e
    except (OSError, ValueError, RuntimeError) as e:
        raise ToolError(f"cannot use that path ({type(e).__name__})") from e
    if file_system.is_protected(p):
        raise ToolError("that is a protected location; IRIS's file tools do not touch it")
    if want == "file":
        if not p.is_file():
            raise ToolError("that file was not found")
    elif not p.is_dir():
        raise ToolError("that folder was not found")
    return p


def _read_capped(p: Path, max_bytes: int) -> str:
    try:
        n = p.stat().st_size
    except OSError as e:
        raise ToolError(f"cannot read that file ({type(e).__name__})") from e
    if n > max_bytes:
        raise ToolError(f"{p.name} is too large ({n // 1024} KB; the limit is {max_bytes // 1024} KB)")
    try:
        with open(p, "rb") as fh:
            data = fh.read(max_bytes + 1)
    except OSError as e:
        raise ToolError(f"cannot read that file ({type(e).__name__})") from e
    if len(data) > max_bytes:
        raise ToolError(f"{p.name} is too large")
    if b"\x00" in data[:4096]:
        raise ToolError(f"{p.name} looks like a binary file")
    return data.decode("utf-8-sig", errors="replace")


def _src_of(p: Path) -> str:
    return file_system.untrusted_source(p) or "file"


# ====================================================================================================== code_outline
_JS_PATTERNS = (
    (re.compile(r"^\s*(?:export\s+)?(?:default\s+)?(?:declare\s+)?(?:abstract\s+)?class\s+([A-Za-z_$][\w$]*)"), "class"),
    (re.compile(r"^\s*(?:export\s+)?(?:default\s+)?(?:async\s+)?function\s*\*?\s*([A-Za-z_$][\w$]*)"), "function"),
    (re.compile(r"^\s*(?:export\s+)?(?:declare\s+)?(?:const\s+)?enum\s+([A-Za-z_$][\w$]*)"), "enum"),
    (re.compile(r"^\s*(?:export\s+)?(?:declare\s+)?interface\s+([A-Za-z_$][\w$]*)"), "interface"),
    (re.compile(r"^\s*(?:export\s+)?(?:declare\s+)?type\s+([A-Za-z_$][\w$]*)\s*(?:<[^=]{0,80}>)?\s*="), "type"),
    (re.compile(r"^\s*(?:export\s+)?(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*(?::[^=]{0,80})?=\s*(?:async\s*)?"
                r"(?:function\b|\([^)]{0,200}\)\s*(?::[^=]{0,60})?=>|[A-Za-z_$][\w$]*\s*=>)"), "function"),
    (re.compile(r"^\s{2,8}(?:public\s+|private\s+|protected\s+|static\s+|async\s+|get\s+|set\s+)*"
                r"(?!if\b|for\b|while\b|switch\b|catch\b|return\b|function\b|else\b|with\b)([A-Za-z_$][\w$]*)\s*\([^)]{0,200}\)"
                r"\s*(?::[^{;]{0,60})?\{\s*$"), "method"),
)
_V_PATTERNS = (
    (re.compile(r"^\s*(?:macro)?module\s+(?:automatic\s+)?([A-Za-z_]\w*)"), "module"),
    (re.compile(r"^\s*(?:virtual\s+)?interface\s+(?:automatic\s+)?([A-Za-z_]\w*)"), "interface"),
    (re.compile(r"^\s*package\s+([A-Za-z_]\w*)"), "package"),
    (re.compile(r"^\s*(?:virtual\s+)?class\s+([A-Za-z_]\w*)"), "class"),
    (re.compile(r"^\s*function\s+(?:automatic\s+)?(?:\[[^\]]{1,40}\]\s*|signed\s+|void\s+|\w+\s+)?([A-Za-z_]\w*)\s*[;(]"), "function"),
    (re.compile(r"^\s*task\s+(?:automatic\s+)?([A-Za-z_]\w*)"), "task"),
    (re.compile(r"^\s*`define\s+([A-Za-z_]\w*)"), "define"),
    (re.compile(r"^\s*(?:localparam|parameter)\s+(?:signed\s+|integer\s+|\[[^\]]{1,40}\]\s*)*([A-Za-z_]\w*)\s*="), "parameter"),
)
_OUTLINE_EXTS = {".py": "python", ".pyi": "python", ".js": "js", ".mjs": "js", ".cjs": "js", ".jsx": "js",
                 ".ts": "js", ".tsx": "js", ".v": "verilog", ".sv": "verilog", ".vh": "verilog", ".svh": "verilog"}


def _sig(node: ast.AST) -> str:
    try:
        a = ast.unparse(node.args)          # type: ignore[attr-defined]
        r = getattr(node, "returns", None)
        return f"({a})" + (f" -> {ast.unparse(r)}" if r is not None else "")
    except Exception:  # noqa: BLE001 - odd AST (RecursionError/ValueError): show no signature
        return "(...)"


def _first_doc_line(node: ast.AST) -> str:
    try:
        d = ast.get_docstring(node)  # type: ignore[arg-type]
    except Exception:  # noqa: BLE001
        return ""
    return (d or "").strip().splitlines()[0][:120] if d and d.strip() else ""


def _py_outline(src: str) -> tuple[list[dict], dict]:
    try:
        tree = ast.parse(src)
    except SyntaxError as e:
        raise ToolError(f"not valid Python: {_clean_str(e.msg or 'syntax error', 120)} (line {e.lineno})") from e
    except (ValueError, RecursionError, MemoryError) as e:
        raise ToolError(f"could not parse that Python file ({type(e).__name__})") from e
    rows: list[dict] = []
    counts = {"imports": 0}

    def visit(body: list, depth: int, owner: str) -> None:
        for n in body:
            if len(rows) >= 5000:
                return
            if isinstance(n, (ast.Import, ast.ImportFrom)):
                counts["imports"] += 1
            elif isinstance(n, ast.ClassDef):
                bases = []
                for b in n.bases[:4]:
                    try:
                        bases.append(ast.unparse(b)[:40])
                    except Exception:  # noqa: BLE001
                        bases.append("?")
                rows.append({"kind": "class", "name": (owner + n.name), "line": n.lineno, "end": getattr(n, "end_lineno", None),
                             "bases": bases, "doc": _first_doc_line(n)})
                if depth < 3:
                    visit(n.body, depth + 1, owner + n.name + ".")
            elif isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)):
                rows.append({"kind": ("async " if isinstance(n, ast.AsyncFunctionDef) else "") + ("method" if owner else "function"),
                             "name": owner + n.name, "line": n.lineno, "end": getattr(n, "end_lineno", None),
                             "signature": _sig(n)[:160], "doc": _first_doc_line(n)})
                if depth < 2:
                    visit(n.body, depth + 1, owner + n.name + ".")
            elif depth == 0 and isinstance(n, ast.Assign):
                for t in n.targets:
                    if isinstance(t, ast.Name) and t.id.isupper() and len(t.id) > 1:
                        rows.append({"kind": "constant", "name": t.id, "line": n.lineno})
            elif isinstance(n, (ast.If, ast.Try, ast.With)) and depth == 0:
                for sub in (getattr(n, "body", []), getattr(n, "orelse", []), getattr(n, "finalbody", [])):
                    visit(sub, depth, owner)

    visit(tree.body, 0, "")
    return rows, {"module_doc": _first_doc_line(tree), **counts}


def _regex_outline(src: str, patterns) -> list[dict]:
    rows: list[dict] = []
    for i, line in enumerate(src.splitlines()[:30000], 1):
        line = line[:400]
        if "//" in line.lstrip()[:2] or line.lstrip().startswith(("*", "/*")):
            continue
        for rx, kind in patterns:
            m = rx.match(line)
            if m:
                rows.append({"kind": kind, "name": m.group(1), "line": i})
                break
        if len(rows) >= 5000:
            break
    return rows


def code_outline(args: dict) -> dict:
    p = _sandbox(args.get("path"))
    lang = _OUTLINE_EXTS.get(p.suffix.lower())
    if lang is None:
        raise ToolError("code_outline supports .py, .js/.ts (and jsx/tsx/mjs), and Verilog .v/.sv files")
    src = _read_capped(p, CODE_MAX_BYTES)
    meta: dict = {}
    if lang == "python":
        rows, meta = _py_outline(src)
    elif lang == "js":
        rows = _regex_outline(src, _JS_PATTERNS)
    else:
        rows = _regex_outline(src, _V_PATTERNS)
    total = len(rows)
    out = {"file": p.name, "language": lang, "lines": src.count("\n") + 1, "symbol_count": total,
           "symbols": rows[:MAX_LIST], "truncated": total > MAX_LIST, **meta}
    return _finish(out, ("symbols",), _src_of(p))


# ====================================================================================================== traceback_to_source
_TB_PY = re.compile(r'^\s*File "([^"\n]{1,400})", line (\d{1,7})(?:, in ([^\n]{1,100}))?', re.M)
_TB_NODE = re.compile(r"^\s*at (?:([^\s(]{1,100}) )?\(?((?:[A-Za-z]:[\\/]|/)[^():\n]{1,300}):(\d{1,7}):\d{1,6}\)?\s*$", re.M)
_TB_PYTEST = re.compile(r"^([\w./\\:-]{1,300}\.py):(\d{1,7}): ", re.M)
_TB_ERR = re.compile(r"^([A-Za-z_][\w.]{0,80}(?:Error|Exception|Exit|Interrupt|Warning)(?::[^\n]{0,300})?)\s*$", re.M)


def _projects() -> dict[str, dict]:
    from hub.tools import dev_run
    try:
        return dev_run.load_projects()
    except Exception as e:  # noqa: BLE001
        log.warning("dev_projects unreadable: %s", type(e).__name__)
        return {}


def _inside(child: str, parent: str) -> bool:
    c, p = os.path.normcase(child), os.path.normcase(parent)
    try:
        return os.path.commonpath([c, p]) == p
    except ValueError:
        return False


def _locate_in_projects(raw: str, projects: dict[str, dict]) -> "tuple[str, Path, str] | None":
    """(project name, real file, path relative to the project) for a traceback path inside a registered project."""
    try:
        s = _plain_path(raw)
    except ToolError:
        return None
    cands: list[Path] = []
    if os.path.isabs(s) or re.match(r"^[A-Za-z]:[\\/]", s):
        cands.append(Path(s))
    else:
        cands += [Path(pr["root"]) / s for pr in projects.values()]
    for c in cands:
        try:
            real = os.path.realpath(c)
        except (OSError, ValueError):
            continue
        for name, pr in projects.items():
            root = os.path.realpath(pr["root"])
            if _inside(real, root):
                rp = Path(real)
                try:
                    if rp.is_file() and not file_system.is_protected(rp):
                        return name, rp, os.path.relpath(real, root).replace("\\", "/")
                except OSError:
                    continue
    return None


def traceback_to_source(args: dict) -> dict:
    tb = args.get("traceback")
    if not isinstance(tb, str) or not tb.strip():
        raise ToolError("paste the traceback text")
    if len(tb) > TB_MAX_CHARS:
        tb = tb[-TB_MAX_CHARS:]                      # the end of a traceback is the interesting part
    tb = text_safety.strip(tb)
    ctx = args.get("context", 3)
    try:
        ctx = int(ctx)
    except (TypeError, ValueError):
        ctx = 3
    ctx = max(0, min(ctx, 10))
    projects = _projects()
    if not projects:
        raise ToolError("no developer projects are registered, so there is nothing to look inside. The owner registers "
                        "them in Settings (dev_projects)")
    found: list[tuple[int, str, int, str]] = []
    for m in _TB_PY.finditer(tb):
        found.append((m.start(), m.group(1), int(m.group(2)), (m.group(3) or "").strip()))
    for m in _TB_NODE.finditer(tb):
        found.append((m.start(), m.group(2), int(m.group(3)), (m.group(1) or "").strip()))
    for m in _TB_PYTEST.finditer(tb):
        found.append((m.start(), m.group(1), int(m.group(2)), ""))
    found.sort(key=lambda f: f[0])
    seen: set = set()
    frames: list[dict] = []
    worst = "file"
    for _, raw, line, func in found:
        if (raw, line) in seen:
            continue
        seen.add((raw, line))
        if len(frames) >= TB_MAX_FRAMES:
            break
        loc = _locate_in_projects(raw, projects)
        fr: dict = {"line": line, "function": func[:100]}
        if loc is None:
            fr.update({"file": Path(raw.replace("\\", "/")).name[:100], "status": "not inside a registered project"})
            frames.append(fr)
            continue
        name, real, rel = loc
        try:
            text = _read_capped(real, SOURCE_MAX_BYTES)
        except ToolError as e:
            fr.update({"project": name, "file": rel, "status": str(e)})
            frames.append(fr)
            continue
        lines = text.splitlines()
        if not 1 <= line <= len(lines):
            fr.update({"project": name, "file": rel, "status": f"the file has only {len(lines)} lines"})
            frames.append(fr)
            continue
        lo, hi = max(1, line - ctx), min(len(lines), line + ctx)
        fr.update({"project": name, "file": rel, "status": "ok",
                   "snippet": [{"n": n, "here": n == line, "text": lines[n - 1][:240]} for n in range(lo, hi + 1)]})
        if _src_of(real) == "private":
            worst = "private"
        frames.append(fr)
    errs = _TB_ERR.findall(tb)
    out = {"error_line": errs[-1] if errs else "", "frames": frames, "frame_count": len(frames),
           "inside_projects": sum(1 for f in frames if f.get("status") == "ok")}
    return _finish(out, ("frames",), worst)


# ====================================================================================================== yaml_check / toml_check
def _config_text(args: dict) -> tuple[str, str, str]:
    path, text = args.get("path"), args.get("text")
    if bool(path) == bool(text):
        raise ToolError("give either 'path' (a file) or 'text' (pasted content), not both")
    if path:
        p = _sandbox(path)
        return _read_capped(p, CONFIG_MAX_BYTES), p.name, _src_of(p)
    if not isinstance(text, str) or len(text) > INLINE_MAX_CHARS:
        raise ToolError(f"pasted text must be a string under {INLINE_MAX_CHARS // 1000} KB")
    return text, "(pasted text)", "file"


def _shape(v) -> dict:
    """Structure only (key names and value types), never values: config files carry secrets."""
    def tname(x) -> str:
        return type(x).__name__ if not isinstance(x, (list, dict)) else (f"list[{len(x)}]" if isinstance(x, list) else f"table[{len(x)}]")
    if isinstance(v, dict):
        return {"type": "table", "key_count": len(v),
                "keys": [{"key": _clean_str(k, 60), "type": tname(x)} for k, x in list(v.items())[:50]]}
    if isinstance(v, list):
        return {"type": "list", "length": len(v), "item_types": sorted({type(x).__name__ for x in v[:200]})[:6]}
    return {"type": type(v).__name__}


def _yaml_graph_check(docs: list) -> list[str]:
    """Bound the EXPANDED size of a composed node graph (aliases share nodes, so a billion-laughs file is tiny here but
    huge once constructed). Raises ToolError; returns duplicate-key warnings."""
    import yaml
    sizes: dict[int, int] = {}
    onstack: set[int] = set()
    warnings: list[str] = []

    def size(node, depth: int) -> int:
        if depth > YAML_MAX_DEPTH:
            raise ToolError(f"nesting deeper than {YAML_MAX_DEPTH} levels")
        nid = id(node)
        if nid in sizes:
            return sizes[nid]
        if nid in onstack:
            raise ToolError("recursive anchors/aliases are not allowed")
        onstack.add(nid)
        total = 1
        if isinstance(node, yaml.SequenceNode):
            for c in node.value:
                total += size(c, depth + 1)
                if total > YAML_MAX_NODES:
                    break
        elif isinstance(node, yaml.MappingNode):
            keys = set()
            for k, v in node.value:
                if isinstance(k, yaml.ScalarNode):
                    if k.value in keys and len(warnings) < 5:
                        warnings.append(f"duplicate key '{_clean_str(k.value, 40)}' (line {k.start_mark.line + 1})")
                    keys.add(k.value)
                total += size(k, depth + 1) + size(v, depth + 1)
                if total > YAML_MAX_NODES:
                    break
        onstack.discard(nid)
        sizes[nid] = total
        if total > YAML_MAX_NODES:
            raise ToolError(f"the document expands to more than {YAML_MAX_NODES} values (alias bomb or huge file)")
        return total

    grand = 0
    for d in docs:
        if d is not None:
            grand += size(d, 0)
            if grand > YAML_MAX_NODES:
                raise ToolError(f"the document expands to more than {YAML_MAX_NODES} values (alias bomb or huge file)")
    return warnings


def yaml_check(args: dict) -> dict:
    try:
        import yaml
    except ImportError as e:
        raise ToolError("PyYAML is not installed on the hub machine") from e
    text, label, src = _config_text(args)
    try:
        docs: list = []
        for d in yaml.compose_all(text, Loader=yaml.SafeLoader):
            docs.append(d)
            if len(docs) > YAML_MAX_DOCS:
                raise ToolError(f"more than {YAML_MAX_DOCS} documents in one stream")
        warnings = _yaml_graph_check(docs)
        loaded = list(yaml.safe_load_all(text))          # SafeLoader: no python objects; size already bounded
    except yaml.YAMLError as e:
        mark = getattr(e, "problem_mark", None)
        msg = getattr(e, "problem", None) or "invalid YAML"
        if "could not determine a constructor for the tag" in str(getattr(e, "problem", "")) or "constructor" in str(msg):
            msg = "unsafe or unknown tag (only plain YAML data is accepted)"
        err = {"message": _clean_str(msg, 200)}
        if mark is not None:
            err.update({"line": mark.line + 1, "column": mark.column + 1})
        return _finish({"file": label, "valid": False, "error": err}, (), src)
    except RecursionError:
        return _finish({"file": label, "valid": False, "error": {"message": "nesting is too deep to parse safely"}}, (), src)
    except ToolError as e:
        return _finish({"file": label, "valid": False, "error": {"message": str(e)}}, (), src)
    out = {"file": label, "valid": True, "documents": len(loaded), "structure": [_shape(d) for d in loaded[:10]],
           "warnings": warnings}
    return _finish(out, ("structure",), src)


def toml_check(args: dict) -> dict:
    text, label, src = _config_text(args)
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError as e:
        return _finish({"file": label, "valid": False, "error": {"message": _clean_str(str(e), 200)}}, (), src)
    except (RecursionError, ValueError, OverflowError):
        return _finish({"file": label, "valid": False, "error": {"message": "nesting is too deep or a value is out of range"}}, (), src)
    return _finish({"file": label, "valid": True, "structure": _shape(data)}, (), src)


# ====================================================================================================== sqlite_query
_SQL_START = re.compile(r"^\s*(?:--[^\n]*\n\s*|/\*.*?\*/\s*)*(select|with|values)\b", re.I | re.S)
_AUTH_OK = {getattr(sqlite3, "SQLITE_SELECT", 21), getattr(sqlite3, "SQLITE_READ", 20),
            getattr(sqlite3, "SQLITE_FUNCTION", 31), getattr(sqlite3, "SQLITE_RECURSIVE", 33)}
_FUNC = getattr(sqlite3, "SQLITE_FUNCTION", 31)
_FUNC_DENY = frozenset({"load_extension", "readfile", "writefile", "edit", "fts3_tokenizer", "zipfile", "sqlar_compress",
                        "sqlar_uncompress", "shell_exec"})
_DB_EXTS = (".db", ".sqlite", ".sqlite3", ".db3")


def _hub_data_dir() -> Path:
    from hub import settings
    return Path(os.path.realpath(str(settings._hub_data_dir())))


def _db_refusal(real: str) -> str | None:
    """Why a database may never be opened even though the owner listed it, else None."""
    p = Path(real)
    name = p.name.lower()
    if not real.lower().endswith(_DB_EXTS):
        return "not a database file name"
    if file_system.is_protected(p):
        return "that is a protected location"
    if name.startswith(("iris.db", "forge")) or "forge" in {x.lower().split(".")[0] for x in p.parts[-3:]} or \
            any(x.lower().startswith(("iris_forge_", "forge_scratch")) for x in p.parts):
        return "the hub's own databases and forge stores are never opened"
    try:
        if _inside(real, str(_hub_data_dir())):
            return "that is inside the hub's own data folder"
        from hub import memory
        if os.path.normcase(real) == os.path.normcase(os.path.realpath(str(memory._db_path()))):
            return "that is the hub's own database"
    except Exception as e:  # noqa: BLE001 - cannot prove it is not the hub's: refuse
        log.warning("sqlite_query: hub path check failed: %s", type(e).__name__)
        return "could not verify that this is not a hub database"
    return None


def _allowed_dbs() -> list[str]:
    from hub import settings
    try:
        raw = json.loads(settings.get("sqlite_allowed") or "[]")
    except (ValueError, TypeError):
        return []
    out = []
    for e in raw if isinstance(raw, list) else []:
        if isinstance(e, str) and e:
            try:
                out.append(os.path.realpath(e))
            except (OSError, ValueError):
                continue
    return out


def _pick_db(db: object) -> str:
    allowed = _allowed_dbs()
    if not allowed:
        raise ToolError("no databases are registered for reading. The owner adds them in Settings (sqlite_allowed)")
    names = ", ".join(Path(a).name for a in allowed[:12])
    if db in (None, ""):
        if len(allowed) == 1:
            pick = allowed[0]
        else:
            raise ToolError("which database? registered: " + names)
    else:
        s = _plain_path(db, "database")
        if os.path.isabs(s):
            real = os.path.normcase(os.path.realpath(s))
            hits = [a for a in allowed if os.path.normcase(a) == real]
        else:
            hits = [a for a in allowed if Path(a).name.lower() == s.lower() or Path(a).stem.lower() == s.lower()]
        if len(hits) != 1:
            raise ToolError("that database is not registered (or is ambiguous). registered: " + names)
        pick = hits[0]
    why = _db_refusal(pick)
    if why:
        raise ToolError(f"refused: {why}")
    if not Path(pick).is_file():
        raise ToolError("that database file does not exist")
    return pick


def _authorizer(action, a1, a2, dbname, source):
    if action not in _AUTH_OK:
        return sqlite3.SQLITE_DENY
    if action == _FUNC and isinstance(a2, str) and a2.lower() in _FUNC_DENY:
        return sqlite3.SQLITE_DENY
    return sqlite3.SQLITE_OK


def _cell(v):
    if v is None or isinstance(v, (bool, int)):
        return v
    if isinstance(v, float):
        return v if v == v and v not in (float("inf"), float("-inf")) else str(v)
    if isinstance(v, (bytes, bytearray, memoryview)):
        return f"<blob {len(bytes(v))} bytes>"
    return _clean_str(v, SQLITE_CELL)


def _sqlite_run(real: str, sql: str) -> dict:
    uri = Path(real).as_uri() + "?mode=ro"
    deadline = time.monotonic() + SQL_TIMEOUT_S
    conn = sqlite3.connect(uri, uri=True, timeout=1.0, isolation_level=None)
    try:
        try:
            conn.enable_load_extension(False)
        except (AttributeError, sqlite3.Error):
            pass
        for lim, val in (("SQLITE_LIMIT_LENGTH", 1_000_000), ("SQLITE_LIMIT_SQL_LENGTH", SQL_MAX_CHARS + 100),
                         ("SQLITE_LIMIT_ATTACHED", 0), ("SQLITE_LIMIT_COMPOUND_SELECT", 20),
                         ("SQLITE_LIMIT_EXPR_DEPTH", 100)):
            if hasattr(sqlite3, lim):
                try:
                    conn.setlimit(getattr(sqlite3, lim), val)
                except (sqlite3.Error, ValueError, OverflowError):
                    pass
        conn.execute("PRAGMA query_only=ON")
        conn.set_authorizer(_authorizer)
        conn.set_progress_handler(lambda: 1 if time.monotonic() > deadline else 0, 1000)
        cur = conn.execute(sql)
        desc = cur.description or []
        cols = [_clean_str(d[0], 80) for d in desc[:SQLITE_COLS]]
        raw = cur.fetchmany(MAX_ROWS + 1)
        truncated = len(raw) > MAX_ROWS
        rows = [[_cell(c) for c in r[:SQLITE_COLS]] for r in raw[:MAX_ROWS]]
        return {"columns": cols, "rows": rows, "row_count": len(rows), "truncated": truncated,
                "columns_truncated": len(desc) > SQLITE_COLS}
    finally:
        conn.close()


_SCHEMA_SQL = "SELECT type, name, sql FROM sqlite_master WHERE type IN ('table','view') ORDER BY name"


async def sqlite_query(args: dict) -> dict:
    real = _pick_db(args.get("db"))
    sql = args.get("sql")
    if sql in (None, ""):
        sql, mode = _SCHEMA_SQL, "schema"
    else:
        mode = "query"
        if not isinstance(sql, str) or len(sql) > SQL_MAX_CHARS or "\x00" in sql:
            raise ToolError(f"sql must be one SELECT statement under {SQL_MAX_CHARS} characters")
        if not _SQL_START.match(sql):
            raise ToolError("only SELECT (or WITH ... SELECT) statements can run; this database is read-only")
    try:
        res = await asyncio.wait_for(asyncio.to_thread(_sqlite_run, real, sql), SQL_TIMEOUT_S + 5)
    except asyncio.TimeoutError:
        return _fail("the query took too long and was stopped")
    except sqlite3.OperationalError as e:
        msg = str(e)
        if "interrupt" in msg.lower():
            return _fail(f"the query ran longer than {SQL_TIMEOUT_S:g} s and was stopped")
        if "not authorized" in msg.lower() or "authoriz" in msg.lower():
            return _fail("refused: that statement is not a plain read-only SELECT")
        return _fail("the database could not run that: " + _clean_str(msg, 160))
    except (sqlite3.DatabaseError, sqlite3.Warning, sqlite3.ProgrammingError) as e:
        return _fail("the database could not run that: " + _clean_str(e, 160))
    except OSError as e:
        return _fail(f"could not open the database ({type(e).__name__})")
    out = {"database": Path(real).name, "mode": mode, **res}
    return _finish(out, ("rows",), "private")


# ====================================================================================================== programs (docker, wsl, versions, gh)
def _spec(name: str, *, system: bool = False, **kw):
    """The ArgvSpec for ``name`` (None when not installed). Tests replace this function."""
    return (ar.ArgvSpec.resolve_system if system else ar.ArgvSpec.resolve)(name, **kw)


_DOCKER_FMT = "{{json .}}"
_DOCKER_ARGV = {"containers": ("ps", "-a", "--format", _DOCKER_FMT), "images": ("images", "--format", _DOCKER_FMT)}
_DOCKER_KW = dict(subcommands=frozenset({"ps", "images"}), flags=frozenset({"-a"}),
                  fixed_values={"--format": frozenset({_DOCKER_FMT})})
_WSL_ARGV = {"list": ("-l", "-v"), "status": ("--status",)}
_WSL_KW = dict(flags=frozenset({"-l", "-v", "--status"}), env_extra={"WSL_UTF8": "1"})


async def _run_prog(name: str, spec, argv: tuple, *, timeout_s: float = PROC_TIMEOUT_S, max_output: int = 400_000):
    res = await ar.run([name, *argv], allow=spec, timeout_s=timeout_s, max_output=max_output)
    return res


def _fix_wsl(text: str) -> str:
    return text.replace("\x00", "").replace("﻿", "").replace("��", "")


async def docker_status(args: dict) -> dict:
    what = str(args.get("what") or "containers").strip().lower()
    if what not in _DOCKER_ARGV:
        raise ToolError("what must be 'containers' or 'images'")
    spec = _spec("docker", **_DOCKER_KW)
    if spec is None:
        return _fail("Docker is not installed on the hub machine (docker.exe was not found)")
    res = await _run_prog("docker", spec, _DOCKER_ARGV[what])
    if res.refused or res.timed_out or res.truncated:
        return _fail("could not ask Docker: " + _clean_str(res.error or "no answer", 160))
    if not res.ok:
        low = (res.stderr or "").lower()
        if "daemon" in low or "pipe" in low or "cannot connect" in low or "is the docker" in low:
            return _fail("Docker is installed but not running (start Docker Desktop)")
        return _fail("docker reported a problem: " + _clean_str(res.stderr or f"exit code {res.returncode}", 200))
    rows = []
    for line in res.stdout.splitlines()[:400]:
        try:
            d = json.loads(line)
        except ValueError:
            continue
        if not isinstance(d, dict):
            continue
        keys = (("ID", "Names", "Image", "State", "Status", "Ports") if what == "containers"
                else ("ID", "Repository", "Tag", "Size", "CreatedSince"))
        rows.append({k.lower(): _clean_str(d.get(k, ""), 120) for k in keys})
    out = {"what": what, "count": len(rows), "items": rows[:MAX_LIST], "truncated": len(rows) > MAX_LIST}
    if what == "containers":
        out["running"] = sum(1 for r in rows if r.get("state", "").lower() == "running")
    return _finish(out, ("items",), "private")


async def wsl_status(args: dict) -> dict:
    what = str(args.get("what") or "list").strip().lower()
    if what not in _WSL_ARGV:
        raise ToolError("what must be 'list' (distributions) or 'status'")
    spec = _spec("wsl", system=True, **_WSL_KW)
    if spec is None:
        return _fail("WSL is not available on this machine")
    res = await _run_prog("wsl", spec, _WSL_ARGV[what])
    out_text = _fix_wsl(res.stdout)
    if res.refused or res.timed_out or res.truncated:
        return _fail("could not ask WSL: " + _clean_str(res.error or "no answer", 160))
    if not res.ok and not out_text.strip():
        return _fail("WSL reported a problem: " + _clean_str(_fix_wsl(res.stderr) or f"exit code {res.returncode}", 200))
    if what == "status":
        return _finish({"what": what, "text": "\n".join(out_text.splitlines()[:30])}, (), None)
    rows = []
    for line in out_text.splitlines()[1:60]:
        m = re.match(r"^\s*(\*)?\s*(\S.*?)\s{2,}(\w+)\s+(\d)\s*$", line)
        if m:
            rows.append({"name": _clean_str(m.group(2), 60), "state": m.group(3), "version": int(m.group(4)),
                         "default": bool(m.group(1))})
    return _finish({"what": what, "count": len(rows), "distributions": rows,
                    "running": sum(1 for r in rows if r["state"].lower() == "running"),
                    "raw": out_text[:600] if not rows else ""}, ("distributions",), None)


_VERSION_TOOLS = (("git", "--version"), ("node", "--version"), ("gh", "--version"), ("docker", "--version"),
                  ("rustc", "--version"), ("cargo", "--version"), ("go", "version"))


async def _tool_version(name: str, arg: str) -> dict:
    kw = dict(subcommands=frozenset({arg})) if not arg.startswith("-") else dict(flags=frozenset({arg}))
    spec = _spec(name, **kw)
    if spec is None:
        return {"tool": name, "found": False}
    res = await _run_prog(name, spec, (arg,), timeout_s=8.0, max_output=20_000)
    line = (res.stdout or res.stderr or "").strip().splitlines()[:1]
    if not res.ok or not line:
        return {"tool": name, "found": True, "version": "", "note": "did not report a version"}
    return {"tool": name, "found": True, "version": _clean_str(line[0], 100)}


def _path_report() -> dict:
    raw = os.environ.get("PATH", "")
    parts = [p.strip().strip('"') for p in raw.split(os.pathsep) if p.strip()]
    seen: dict[str, int] = {}
    dups, missing = [], []
    for p in parts[:300]:
        k = os.path.normcase(os.path.normpath(p))
        seen[k] = seen.get(k, 0) + 1
        if seen[k] == 2:
            dups.append(_clean_str(p, 120))
        try:
            if not os.path.isdir(p) and len(missing) < 30:
                missing.append(_clean_str(p, 120))
        except (OSError, ValueError):
            pass
    return {"entries": len(parts), "duplicates": dups[:30], "missing_folders": missing}


async def dev_env_info(args: dict) -> dict:
    versions = await asyncio.gather(*(_tool_version(n, a) for n, a in _VERSION_TOOLS))
    out = {"python": {"version": sys.version.split()[0], "executable": _clean_str(sys.executable, 160),
                      "implementation": sys.implementation.name},
           "platform": sys.platform, "tools": list(versions), "path": _path_report()}
    return _finish(out, ("tools",), None)


# ====================================================================================================== ci_status
_REPO = re.compile(r"[\w.-]{1,100}/[\w.-]{1,100}", re.ASCII)
_BRANCH = re.compile(r"[A-Za-z0-9_][A-Za-z0-9._/-]{0,99}")
_GH_ENDPOINTS = (
    re.compile(r"^repos/{R}/actions/runs\?(?:per_page=\d{{1,2}}|branch=[A-Za-z0-9._/-]{{1,100}})$".format(R=_REPO.pattern)),
    re.compile(r"^repos/{R}/actions/runs/\d{{1,15}}/jobs\?per_page=\d{{1,2}}$".format(R=_REPO.pattern)),
    re.compile(r"^repos/{R}/actions/jobs/\d{{1,15}}/logs$".format(R=_REPO.pattern)),
)
_GH_KW = dict(subcommands=frozenset({"api"}), positionals="text", max_positionals=1,
              env_extra={"GH_PROMPT_DISABLED": "1", "NO_COLOR": "1", "GH_NO_UPDATE_NOTIFIER": "1", "GH_PAGER": "cat"})


def validate_repo(repo: object) -> str:
    if not isinstance(repo, str) or not _REPO.fullmatch(repo.strip()):
        raise ToolError("which repository? give it as owner/name (letters, digits, '.', '_' and '-' only)")
    text = repo.strip()
    if any(set(part) <= {"."} or part.startswith("-") for part in text.split("/")):
        raise ToolError("repo must look like 'owner/name'")
    return text


def check_gh_endpoint(endpoint: str) -> str | None:
    """Defence in depth: the ONLY gh calls ever made are GETs of these three Actions endpoints."""
    if not isinstance(endpoint, str) or ".." in endpoint or not any(rx.fullmatch(endpoint) for rx in _GH_ENDPOINTS):
        return "that GitHub endpoint is not allowed"
    return None


async def _gh_get(spec, endpoint: str, max_output: int):
    bad = check_gh_endpoint(endpoint)
    if bad:
        raise ToolError(bad)
    return await _run_prog("gh", spec, ("api", endpoint), timeout_s=25.0, max_output=max_output)


def _gh_error(res) -> str:
    low = ((res.stderr or "") + (res.error or "")).lower()
    if "auth login" in low or "not logged in" in low or "authentication" in low or "gh_token" in low or "401" in low:
        return "GitHub CLI is not signed in; run: gh auth login"
    if "404" in low or "not found" in low:
        return "GitHub could not find that repository or run (or you cannot see it)"
    if "403" in low or "rate limit" in low:
        return "GitHub refused or rate limited the request"
    return "GitHub CLI reported a problem: " + _clean_str(res.stderr or res.error or f"exit code {res.returncode}", 200)


def _log_tail(text: str) -> list[str]:
    lines = []
    for ln in text.splitlines():
        ln = _ANSI.sub("", ln)
        ln = re.sub(r"^\d{4}-\d\d-\d\dT[\d:.]+Z\s?", "", ln)
        lines.append(ln[:300])
    return lines[-LOG_TAIL_LINES:]


async def ci_status(args: dict) -> dict:
    from hub.tools import public_api
    refusal = public_api._refusal_for_switches("ci", None)
    if refusal:
        return _fail(refusal.replace("public lookups", "GitHub lookups"))
    repo = validate_repo(args.get("repo"))
    branch = args.get("branch")
    if branch not in (None, ""):
        if not isinstance(branch, str) or not _BRANCH.fullmatch(branch.strip()) or ".." in branch:
            raise ToolError("branch must be a plain branch name")
        branch = branch.strip()
    else:
        branch = None
    run_id = args.get("run_id")
    if run_id not in (None, ""):
        if isinstance(run_id, bool) or not re.fullmatch(r"\d{1,15}", str(run_id).strip()):
            raise ToolError("run_id must be the numeric id of a workflow run")
        run_id = int(str(run_id).strip())
    else:
        run_id = None
    want_log = args.get("failing_log", True) not in (False, "false", "no", 0)
    spec = _spec("gh", **_GH_KW)
    if spec is None:
        return _fail("GitHub CLI (gh) is not installed; install it from https://cli.github.com then run: gh auth login")

    out: dict = {"repo": repo}
    runs: list[dict] = []
    if run_id is None:
        ep = f"repos/{repo}/actions/runs?branch={branch}" if branch else f"repos/{repo}/actions/runs?per_page=10"
        res = await _gh_get(spec, ep, 1_000_000)
        if not res.ok:
            return _fail(_gh_error(res))
        try:
            data = json.loads(res.stdout)
        except ValueError:
            return _fail("GitHub returned something that is not JSON")
        for r in (data.get("workflow_runs") if isinstance(data, dict) else None) or []:
            if isinstance(r, dict):
                runs.append({"id": r.get("id"), "workflow": r.get("name"), "title": r.get("display_title"),
                             "branch": r.get("head_branch"), "event": r.get("event"), "status": r.get("status"),
                             "conclusion": r.get("conclusion"), "created": r.get("created_at"),
                             "url": r.get("html_url")})
            if len(runs) >= 10:
                break
        out["runs"] = runs
        out["latest_conclusion"] = (runs[0].get("conclusion") or runs[0].get("status")) if runs else "no runs"
        if want_log:
            bad = next((r for r in runs if r.get("conclusion") == "failure" and isinstance(r.get("id"), int)), None)
            run_id = bad["id"] if bad else None
    if run_id is not None and want_log:
        res = await _gh_get(spec, f"repos/{repo}/actions/runs/{run_id}/jobs?per_page=30", 1_000_000)
        if not res.ok:
            out["failure_note"] = _gh_error(res)
        else:
            try:
                jobs = (json.loads(res.stdout) or {}).get("jobs") or []
            except (ValueError, AttributeError):
                jobs = []
            failed = [j for j in jobs if isinstance(j, dict) and j.get("conclusion") == "failure"]
            out["run_id"] = run_id
            out["failed_jobs"] = [{"name": j.get("name"), "failed_steps": [s.get("name") for s in (j.get("steps") or [])
                                                                          if isinstance(s, dict) and s.get("conclusion") == "failure"][:5]}
                                  for j in failed[:5]]
            if failed and isinstance(failed[0].get("id"), int):
                lg = await _gh_get(spec, f"repos/{repo}/actions/jobs/{failed[0]['id']}/logs", LOG_MAX_BYTES)
                if lg.ok:
                    out["log_job"] = failed[0].get("name")
                    out["log_tail"] = _log_tail(lg.stdout)
                elif lg.truncated:
                    out["failure_note"] = "the failing job's log is too large to tail here; open the run URL"
                else:
                    out["failure_note"] = _gh_error(lg)
    return _finish(out, ("runs", "log_tail", "failed_jobs"), "private")


# ====================================================================================================== pydoc_lookup
_MOD_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*){0,7}")


def _py_roots() -> list[str]:
    roots = []
    for key in ("stdlib", "platstdlib", "purelib", "platlib"):
        try:
            p = sysconfig.get_path(key)
        except (KeyError, OSError):
            continue
        if p and os.path.isdir(p):
            r = os.path.realpath(p)
            if r not in roots:
                roots.append(r)
    return roots


def _find(top: str, path: list[str]):
    try:
        return importlib.machinery.PathFinder.find_spec(top, path)
    except (ImportError, ValueError, OSError):
        return None


def _doc(node, cap: int = 3000) -> str:
    try:
        d = ast.get_docstring(node)  # type: ignore[arg-type]
    except Exception:  # noqa: BLE001
        return ""
    return (d or "")[:cap]


def _module_source(origin: str, roots: list[str]) -> tuple[ast.Module, str]:
    real = os.path.realpath(origin)
    p = Path(real)
    if not any(_inside(real, r) for r in roots) or file_system.is_protected(p):
        raise ToolError("that module is not in the standard library or the installed packages")
    return ast.parse(_read_capped(p, SOURCE_MAX_BYTES)), real


def _resolve_module(parts: list[str], roots: list[str]):
    """(module dotted name, spec, remaining attribute parts) without importing anything."""
    spec = _find(parts[0], roots)
    if spec is None:
        return None
    used = 1
    while used < len(parts) and spec.submodule_search_locations:
        nxt = _find(parts[used], list(spec.submodule_search_locations))
        if nxt is None:
            break
        spec, used = nxt, used + 1
    return ".".join(parts[:used]), spec, parts[used:]


def _describe(node, name: str) -> dict:
    if isinstance(node, ast.ClassDef):
        meths = [{"name": n.name, "signature": _sig(n)[:120], "doc": _first_doc_line(n)} for n in node.body
                 if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and not n.name.startswith("_")][:40]
        bases = []
        for b in node.bases[:4]:
            try:
                bases.append(ast.unparse(b)[:40])
            except Exception:  # noqa: BLE001
                bases.append("?")
        return {"kind": "class", "name": name, "bases": bases, "line": node.lineno, "doc": _doc(node), "methods": meths}
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
        return {"kind": "function", "name": name, "signature": name.split(".")[-1] + _sig(node), "line": node.lineno,
                "doc": _doc(node)}
    return {"kind": "value", "name": name, "line": getattr(node, "lineno", None)}


def _find_attr(tree: ast.Module, attrs: list[str]):
    body = tree.body
    node = None
    for i, a in enumerate(attrs):
        node = None
        for n in body:
            nm = getattr(n, "name", None)
            if nm == a and isinstance(n, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                node = n
            elif isinstance(n, ast.Assign) and any(isinstance(t, ast.Name) and t.id == a for t in n.targets):
                node = n
            elif isinstance(n, (ast.Import, ast.ImportFrom)):
                for al in n.names:
                    if (al.asname or al.name.split(".")[0]) == a:
                        node = n
            if node is not None:
                break
        if node is None:
            return None
        if i < len(attrs) - 1:
            if not isinstance(node, ast.ClassDef):
                return None
            body = node.body
    return node


def _abs_base(node: ast.ImportFrom, modname: str, is_pkg: bool) -> str:
    base = node.module or ""
    if node.level:
        pkg = modname.split(".") if is_pkg else modname.split(".")[:-1]
        pkg = pkg[: max(0, len(pkg) - (node.level - 1))]
        base = ".".join([*pkg, *([node.module] if node.module else [])])
    return base


def _star_target(tree: ast.Module, attrs: list[str], modname: str, is_pkg: bool, roots: list[str]) -> str | None:
    """The module a `from x import *` re-export of ``attrs`` comes from (e.g. pathlib -> pathlib._local), else None."""
    for imp in tree.body:
        if isinstance(imp, ast.ImportFrom) and any(a.name == "*" for a in imp.names):
            base = _abs_base(imp, modname, is_pkg)
            hit = _resolve_module(base.split("."), roots) if base and _MOD_RE.fullmatch(base) else None
            if hit is None or hit[2] or not hit[1].origin or not str(hit[1].origin).endswith(".py"):
                continue
            try:
                sub, _ = _module_source(hit[1].origin, roots)
            except (ToolError, SyntaxError, ValueError, RecursionError, MemoryError):
                continue
            if _find_attr(sub, attrs) is not None:
                return base
    return None


def pydoc_lookup(args: dict) -> dict:
    name = args.get("name")
    if not isinstance(name, str) or not _MOD_RE.fullmatch(name.strip()) or len(name) > 120:
        raise ToolError("name must be a dotted Python name such as json, json.loads or pathlib.Path.glob")
    name = name.strip()
    roots = _py_roots()
    parts = name.split(".")
    hops = 0
    while True:
        found = _resolve_module(parts, roots)
        if found is None:
            if parts[0] in sys.stdlib_module_names or parts[0] in sys.builtin_module_names:
                return _finish({"name": name, "found": True, "compiled": True,
                                "note": "this is a built-in or compiled module with no Python source to read "
                                        "(IRIS does not import modules to document them)"}, (), "file")
            return _fail(f"no standard-library or installed module named '{_clean_str(parts[0], 40)}' was found")
        modname, spec, attrs = found
        origin = spec.origin
        if origin is None or not str(origin).endswith(".py"):
            return _finish({"name": name, "module": modname, "found": True, "compiled": True,
                            "note": "namespace package or compiled extension: no Python source to read"}, (), "file")
        try:
            tree, real = _module_source(origin, roots)
        except SyntaxError:
            return _fail("that module's source could not be parsed")
        except (ValueError, RecursionError, MemoryError):
            return _fail("that module's source could not be parsed safely")
        where = "standard library" if any(_inside(real, r) for r in roots[:2]) else "installed package"
        if not attrs:
            names = []
            for n in tree.body:
                if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and not n.name.startswith("_"):
                    names.append({"kind": "class" if isinstance(n, ast.ClassDef) else "function", "name": n.name,
                                  "doc": _first_doc_line(n)})
            out = {"name": name, "module": modname, "found": True, "kind": "module", "where": where,
                   "doc": _doc(tree), "public_names": names[:80], "truncated": len(names) > 80}
            return _finish(out, ("public_names",), "file")
        node = _find_attr(tree, attrs)
        if node is None and hops < 3:
            star = _star_target(tree, attrs, modname, bool(spec.submodule_search_locations), roots)
            if star is not None:
                parts, hops = [*star.split("."), *attrs], hops + 1
                continue
        if node is None:
            return _fail(f"'{_clean_str('.'.join(attrs), 60)}' is not defined at the top level of {modname}")
        if isinstance(node, (ast.Import, ast.ImportFrom)) and hops < 3:
            # re-exported name: follow ONE statically-known hop
            hops += 1
            tgt = None
            for al in node.names:
                if (al.asname or al.name.split(".")[0]) == attrs[0]:
                    if isinstance(node, ast.ImportFrom):
                        base = _abs_base(node, modname, bool(spec.submodule_search_locations))
                        tgt = f"{base}.{al.name}" if al.name != "*" else None
                    else:
                        tgt = al.name if al.asname else al.name.split(".")[0]
            if tgt and _MOD_RE.fullmatch(tgt):
                parts = [*tgt.split("."), *attrs[1:]]
                continue
            return _fail(f"{attrs[0]} is imported from elsewhere in {modname}; look it up at its source module")
        out = {"name": name, "module": modname, "found": True, "where": where, **_describe(node, name)}
        return _finish(out, ("methods",), "file")


# ====================================================================================================== license_scan
_COPYLEFT = re.compile(r"(?i)\b(?:a?gpl|sspl|gnu\s+(?:affero\s+)?general|gpl-?[23]|cc-by-sa|osl-?3)")
_WEAK = re.compile(r"(?i)\b(?:lgpl|gnu\s+lesser|mpl|mozilla\s+public|epl|eclipse\s+public|cddl|eupl)")
_PERMISSIVE = re.compile(r"(?i)\b(?:mit|bsd|apache|isc|psf|python\s+software|zpl|unlicense|0bsd|zlib|cc0|public\s+domain|"
                         r"hpnd|bsl|wtfpl|blueoak)")
MAX_PACKAGES = 2000
META_HEAD = 64 * 1024


def _lic_class(lic: str) -> str:
    if not lic or lic.upper() in ("UNKNOWN", "NONE", "N/A"):
        return "unknown"
    if _WEAK.search(lic):
        return "weak-copyleft"
    if _COPYLEFT.search(lic):
        return "copyleft"
    if _PERMISSIVE.search(lic):
        return "permissive"
    return "other"


def _py_license(meta: str) -> tuple[str, str, str]:
    name = ver = lic = expr = ""
    classifiers: list[str] = []
    for ln in meta.splitlines():
        if not ln.strip():
            break
        if ln[:1] in " \t":
            continue
        k, _, v = ln.partition(":")
        v = v.strip()
        k = k.lower()
        if k == "name":
            name = v
        elif k == "version":
            ver = v
        elif k == "license" and not lic:
            lic = v
        elif k == "license-expression":
            expr = v
        elif k == "classifier" and v.startswith("License ::"):
            classifiers.append(v.split("::")[-1].strip())
    chosen = expr or (classifiers[0] if classifiers else "") or (lic if len(lic) <= 100 and lic else "")
    return name, ver, chosen


def _scan_python() -> list[dict]:
    rows: list[dict] = []
    seen: set[str] = set()
    for key in ("purelib", "platlib"):
        try:
            base = sysconfig.get_path(key)
        except (KeyError, OSError):
            continue
        if not base or not os.path.isdir(base):
            continue
        try:
            entries = sorted(os.scandir(base), key=lambda e: e.name.lower())
        except OSError:
            continue
        for e in entries:
            if len(rows) >= MAX_PACKAGES:
                return rows
            if not e.name.endswith(".dist-info") or os.path.normcase(e.path) in seen:
                continue
            seen.add(os.path.normcase(e.path))
            meta = Path(e.path) / "METADATA"
            try:
                with open(meta, "rb") as fh:
                    head = fh.read(META_HEAD).decode("utf-8", "replace")
            except OSError:
                continue
            n, v, lic = _py_license(head)
            rows.append({"name": n or e.name[:-10], "version": v, "license": lic or "UNKNOWN"})
    return rows


def _scan_node(project: Path) -> list[dict]:
    nm = project / "node_modules"
    base = os.path.realpath(file_system._ALLOWED_ROOT)
    rows: list[dict] = []
    if not nm.is_dir():
        raise ToolError("that folder has no node_modules")
    pkgs: list[Path] = []
    try:
        for e in sorted(os.scandir(nm), key=lambda x: x.name.lower()):
            if e.name.startswith("@") and e.is_dir():
                pkgs += [Path(s.path) for s in sorted(os.scandir(e.path), key=lambda x: x.name.lower())][:500]
            elif not e.name.startswith("."):
                pkgs.append(Path(e.path))
            if len(pkgs) >= MAX_PACKAGES:
                break
    except OSError as ex:
        raise ToolError(f"cannot read node_modules ({type(ex).__name__})") from ex
    for pk in pkgs[:MAX_PACKAGES]:
        pj = pk / "package.json"
        try:
            real = os.path.realpath(pj)
            if not _inside(real, base) or file_system.is_protected(Path(real)):
                continue
            if os.path.getsize(real) > 256 * 1024:
                continue
            data = json.loads(Path(real).read_text(encoding="utf-8", errors="replace"))
        except (OSError, ValueError, RecursionError):
            continue
        if not isinstance(data, dict):
            continue
        lic = data.get("license")
        if isinstance(lic, dict):
            lic = lic.get("type")
        if not lic and isinstance(data.get("licenses"), list):
            lic = " OR ".join(str(x.get("type", "")) if isinstance(x, dict) else str(x) for x in data["licenses"][:4])
        rows.append({"name": str(data.get("name") or pk.name)[:100], "version": str(data.get("version") or "")[:30],
                     "license": str(lic)[:100] if isinstance(lic, (str, int)) and str(lic) else "UNKNOWN"})
    return rows


def license_scan(args: dict) -> dict:
    source = str(args.get("source") or "python").strip().lower()
    show = str(args.get("show") or "all").strip().lower()
    if source not in ("python", "node"):
        raise ToolError("source must be 'python' (the hub's installed packages) or 'node' (a project's node_modules)")
    if show not in ("all", "copyleft", "unknown", "attention"):
        raise ToolError("show must be all, copyleft, unknown or attention")
    needle = args.get("filter")
    if needle not in (None, "") and (not isinstance(needle, str) or not re.fullmatch(r"[A-Za-z0-9 ._@/-]{1,64}", needle)):
        raise ToolError("filter must be a short package-name fragment")
    taint = "file"
    if source == "node":
        p = _sandbox(args.get("path"), want="dir")
        rows = _scan_node(p)
        taint = _src_of(p) if p.is_file() else "file"
    else:
        rows = _scan_python()
    for r in rows:
        r["license"] = _clean_str(r["license"], 100)
        r["class"] = _lic_class(r["license"])
    counts: dict[str, int] = {}
    for r in rows:
        counts[r["class"]] = counts.get(r["class"], 0) + 1
    lic_counts: dict[str, int] = {}
    for r in rows:
        lic_counts[r["license"]] = lic_counts.get(r["license"], 0) + 1
    sel = rows
    if needle:
        sel = [r for r in sel if needle.lower() in r["name"].lower()]
    if show == "copyleft":
        sel = [r for r in sel if r["class"] in ("copyleft", "weak-copyleft")]
    elif show == "unknown":
        sel = [r for r in sel if r["class"] == "unknown"]
    elif show == "attention":
        sel = [r for r in sel if r["class"] in ("copyleft", "weak-copyleft", "unknown")]
    top = sorted(lic_counts.items(), key=lambda kv: -kv[1])[:15]
    out = {"source": source, "packages": len(rows), "by_class": counts,
           "top_licenses": [{"license": k, "count": v} for k, v in top],
           "rows": sel[:MAX_LIST], "matched": len(sel), "truncated": len(sel) > MAX_LIST,
           "note": "Licence text comes from package metadata; this is an inventory, not legal advice."}
    return _finish(out, ("rows",), taint)


# ====================================================================================================== shell_explain
_PROGRAMS: dict[str, tuple[str, str]] = {
    # name: (what it does, effect: read | write | delete | net | exec | system | env)
    "dir": ("lists files in a folder", "read"), "ls": ("lists files in a folder", "read"), "gci": ("lists files in a folder", "read"),
    "get-childitem": ("lists files in a folder", "read"), "tree": ("draws a folder tree", "read"),
    "cd": ("changes the current folder", "env"), "pushd": ("changes the current folder", "env"), "popd": ("returns to the previous folder", "env"),
    "pwd": ("prints the current folder", "read"), "echo": ("prints text", "read"), "write-output": ("prints text", "read"),
    "type": ("prints a file", "read"), "cat": ("prints a file", "read"), "get-content": ("prints a file", "read"), "gc": ("prints a file", "read"),
    "more": ("pages through text", "read"), "head": ("shows the first lines", "read"), "tail": ("shows the last lines", "read"),
    "findstr": ("searches text", "read"), "grep": ("searches text", "read"), "select-string": ("searches text", "read"), "find": ("searches text or files", "read"),
    "where": ("locates a program", "read"), "which": ("locates a program", "read"), "whoami": ("shows the current user", "read"),
    "hostname": ("shows the machine name", "read"), "ipconfig": ("shows network settings", "read"), "ifconfig": ("shows network settings", "read"),
    "ping": ("sends test packets to a host", "net"), "tracert": ("traces the route to a host", "net"), "nslookup": ("looks up a DNS name", "net"),
    "netstat": ("lists network connections", "read"), "tasklist": ("lists running programs", "read"), "get-process": ("lists running programs", "read"),
    "get-service": ("lists services", "read"), "systeminfo": ("shows system details", "read"), "sort": ("sorts lines", "read"),
    "wc": ("counts lines/words", "read"), "uniq": ("removes repeated lines", "read"), "diff": ("compares files", "read"),
    "date": ("shows the date", "read"), "time": ("shows the time", "read"), "ver": ("shows the Windows version", "read"),
    "copy": ("copies files", "write"), "cp": ("copies files", "write"), "xcopy": ("copies files and folders", "write"),
    "robocopy": ("copies/mirrors folders (can delete with /mir)", "write"), "copy-item": ("copies files", "write"),
    "move": ("moves or renames files", "write"), "mv": ("moves or renames files", "write"), "move-item": ("moves files", "write"),
    "ren": ("renames a file", "write"), "rename": ("renames a file", "write"), "rename-item": ("renames a file", "write"),
    "mkdir": ("creates a folder", "write"), "md": ("creates a folder", "write"), "new-item": ("creates a file or folder", "write"),
    "touch": ("creates an empty file", "write"), "set-content": ("overwrites a file", "write"), "add-content": ("appends to a file", "write"),
    "out-file": ("writes output to a file", "write"), "tee": ("copies output to a file", "write"), "tar": ("packs or unpacks archives", "write"),
    "zip": ("creates an archive", "write"), "unzip": ("extracts an archive", "write"), "expand-archive": ("extracts an archive", "write"),
    "compress-archive": ("creates an archive", "write"), "chmod": ("changes file permissions", "write"), "chown": ("changes file owner", "write"),
    "icacls": ("changes or shows file permissions", "write"), "takeown": ("takes ownership of files", "write"),
    "del": ("deletes files", "delete"), "erase": ("deletes files", "delete"), "rm": ("deletes files", "delete"),
    "rmdir": ("deletes a folder", "delete"), "rd": ("deletes a folder", "delete"), "remove-item": ("deletes files or folders", "delete"),
    "ri": ("deletes files or folders", "delete"), "format": ("ERASES a disk by formatting it", "delete"), "diskpart": ("partitions disks", "delete"),
    "cipher": ("encrypts files or wipes free space (/w)", "delete"), "shred": ("overwrites and deletes files", "delete"),
    "curl": ("transfers data from/to a URL", "net"), "wget": ("downloads a URL", "net"), "invoke-webrequest": ("fetches a URL", "net"),
    "iwr": ("fetches a URL", "net"), "invoke-restmethod": ("calls a web API", "net"), "irm": ("calls a web API", "net"),
    "ssh": ("opens a remote shell", "net"), "scp": ("copies files over SSH", "net"), "ftp": ("transfers files", "net"),
    "invoke-expression": ("RUNS text as code", "exec"), "iex": ("RUNS text as code", "exec"), "start": ("starts a program or opens a file", "exec"),
    "start-process": ("starts a program", "exec"), "powershell": ("runs PowerShell", "exec"), "pwsh": ("runs PowerShell", "exec"),
    "cmd": ("runs the Windows command line", "exec"), "bash": ("runs a shell", "exec"), "sh": ("runs a shell", "exec"),
    "python": ("runs Python", "exec"), "python3": ("runs Python", "exec"), "py": ("runs Python", "exec"), "node": ("runs JavaScript", "exec"),
    "pip": ("manages Python packages", "write"), "npm": ("manages JavaScript packages / runs scripts", "write"), "npx": ("downloads and runs a package", "exec"),
    "git": ("version control", "write"), "docker": ("manages containers", "exec"), "code": ("opens VS Code", "exec"),
    "explorer": ("opens File Explorer", "exec"), "sudo": ("runs a command as administrator/root", "system"),
    "runas": ("runs a program as another user", "system"), "taskkill": ("force-stops programs", "system"), "kill": ("stops a process", "system"),
    "stop-process": ("stops a process", "system"), "stop-service": ("stops a service", "system"), "sc": ("controls services", "system"),
    "net": ("manages users/shares/services", "system"), "netsh": ("changes network configuration", "system"), "reg": ("edits the Windows registry", "system"),
    "regedit": ("opens the registry editor", "system"), "schtasks": ("manages scheduled tasks", "system"), "shutdown": ("shuts down or restarts the machine", "system"),
    "restart-computer": ("restarts the machine", "system"), "stop-computer": ("shuts down the machine", "system"), "sfc": ("repairs system files", "system"),
    "chkdsk": ("checks (and with /f fixes) a disk", "system"), "bcdedit": ("changes boot settings", "system"), "wmic": ("queries/changes system settings", "system"),
    "set": ("shows or sets an environment variable", "env"), "setx": ("PERMANENTLY sets an environment variable", "system"),
    "export": ("sets an environment variable", "env"), "clip": ("copies text to the clipboard", "write"), "set-clipboard": ("sets the clipboard", "write"),
}
_GIT_SUB = {"status": "read", "log": "read", "diff": "read", "show": "read", "branch": "read", "remote": "read", "blame": "read",
            "ls-files": "read", "describe": "read", "rev-parse": "read", "stash": "write", "add": "write", "commit": "write",
            "checkout": "write", "switch": "write", "merge": "write", "rebase": "write", "pull": "net", "fetch": "net",
            "clone": "net", "push": "net", "reset": "write", "clean": "delete", "restore": "write", "tag": "write", "init": "write",
            "cherry-pick": "write", "revert": "write", "config": "write"}
_FLAGS: dict[str, dict[str, str]] = {
    "rm": {"-r": "recursive (folders and everything in them)", "-f": "no prompts, ignore errors", "-rf": "recursive and forced",
           "-fr": "recursive and forced", "-i": "ask before each delete"},
    "del": {"/s": "also in subfolders", "/q": "quiet (no prompts)", "/f": "force read-only files", "/a": "by attribute"},
    "ls": {"-l": "long listing", "-a": "include hidden files", "-la": "long listing with hidden files", "-r": "reverse order", "-h": "human sizes"},
    "dir": {"/s": "include subfolders", "/b": "bare names only", "/a": "include hidden/system", "/o": "sort order", "/w": "wide columns"},
    "curl": {"-o": "save to a file", "-O": "save with the remote name", "-L": "follow redirects", "-s": "silent", "-X": "choose the HTTP method",
             "-d": "send data (POST)", "-H": "add a header", "-k": "skip TLS verification (unsafe)", "-I": "headers only", "-u": "send credentials"},
    "git": {"--force": "overwrites remote history", "-f": "force", "--hard": "discards local changes", "-fd": "deletes untracked files and folders",
            "-fdx": "deletes untracked AND ignored files", "-d": "delete", "-D": "force delete", "--amend": "rewrites the last commit", "--no-verify": "skips hooks"},
    "pip": {"-r": "from a requirements file", "--user": "per-user install", "--upgrade": "upgrade to newest", "-U": "upgrade to newest"},
    "taskkill": {"/f": "force stop", "/im": "by program name", "/pid": "by process id", "/t": "also child processes"},
    "robocopy": {"/mir": "MIRROR: deletes extra files in the destination", "/e": "include subfolders", "/purge": "deletes extra files in the destination",
                 "/move": "moves (deletes from source)"},
    "remove-item": {"-recurse": "everything inside", "-force": "including hidden/read-only", "-r": "everything inside"},
    "powershell": {"-encodedcommand": "runs a base64-hidden command", "-enc": "runs a base64-hidden command", "-executionpolicy": "changes the script policy",
                   "-noprofile": "skips the profile", "-command": "runs the following text", "-file": "runs a script file"},
}
_EFFECT_TEXT = {"read": "reads only", "write": "can create or change files/settings", "delete": "can delete data", "net": "uses the network",
                "exec": "starts other programs or runs code", "system": "changes system state", "env": "changes the shell's state only"}
_PIPE_EXEC = re.compile(r"(?i)\|\s*(?:iex|invoke-expression|sh|bash|cmd|powershell|pwsh|python3?|node)\b")
_DANGER = (
    (re.compile(r"(?i)\brm\s+(?:-\w*r\w*f\w*|-\w*f\w*r\w*|-r\s+-f|-f\s+-r)\b"), "rm -rf deletes a whole folder tree with no prompt"),
    (re.compile(r"(?i)\bdel\s+(?:/\w\s+)*/s\b"), "del /s deletes matching files in every subfolder"),
    (re.compile(r"(?i)\b(?:rmdir|rd)\s+(?:/\w+\s+)*/s\b"), "rmdir /s removes a folder and everything in it"),
    (re.compile(r"(?i)\bremove-item\b[^|;&]*-recurse"), "Remove-Item -Recurse deletes a folder tree"),
    (re.compile(r"(?i)\bformat\s+[a-z]:"), "format erases a whole drive"),
    (re.compile(r"(?i)\bgit\s+(?:reset\s+--hard|clean\s+-\w*f|push\s+(?:\S+\s+)*(?:--force|-f)\b)"), "this git command throws away work or rewrites history"),
    (re.compile(r"(?i)-(?:encodedcommand|enc|e)\s+[A-Za-z0-9+/=]{16,}"), "the command is hidden inside base64 (a common way to hide malware)"),
    (re.compile(r"(?i)-executionpolicy\s+bypass"), "it turns off PowerShell's script safety policy"),
    (re.compile(r"(?i)-verb\s+runas"), "it asks for administrator rights"),
    (re.compile(r"(?i)\breg\s+(?:add|delete|import)\b"), "it edits the Windows registry"),
    (re.compile(r"(?i)\bchmod\s+(?:-R\s+)?0?777\b"), "chmod 777 makes files writable by everyone"),
    (re.compile(r"(?i)\bnet\s+user\b[^|;&]*/add"), "it creates a user account"),
    (re.compile(r"(?i)\bcipher\s+/w\b"), "cipher /w wipes free space on a drive"),
    (re.compile(r"(?i)\b(?:curl|wget|iwr|irm|invoke-webrequest|invoke-restmethod)\b[^|;&]*\|\s*(?:iex|sh|bash|powershell|pwsh|python3?)\b"),
     "it downloads text from the internet and immediately runs it"),
    (re.compile(r"(?i)\bsudo\b"), "it runs with administrator/root rights"),
    (re.compile(r"(?i)\bshutdown\b|\brestart-computer\b|\bstop-computer\b"), "it shuts down or restarts the machine"),
)


def _split_command(cmd: str) -> tuple[list[str], list[str], list[str]]:
    """(segments, operators, redirects) split outside quotes. Backslash is NOT an escape (Windows paths)."""
    segs: list[str] = []
    ops: list[str] = []
    redirs: list[str] = []
    cur: list[str] = []
    q = ""
    i = 0
    n = len(cmd)
    while i < n:
        c = cmd[i]
        if q:
            cur.append(c)
            if c == q:
                q = ""
            i += 1
            continue
        if c in "'\"":
            q = c
            cur.append(c)
            i += 1
            continue
        two = cmd[i:i + 2]
        if two in ("&&", "||", ">>", "2>"):
            if two in (">>", "2>"):
                redirs.append(two)
                cur.append(two)
            else:
                segs.append("".join(cur))
                cur = []
                ops.append(two)
            i += 2
            continue
        if c in "|;&":
            segs.append("".join(cur))
            cur = []
            ops.append(c)
            i += 1
            continue
        if c in "<>":
            redirs.append(c)
        cur.append(c)
        i += 1
    segs.append("".join(cur))
    return [s.strip() for s in segs], ops, redirs


def _tokens(seg: str) -> list[str]:
    toks, cur, q = [], [], ""
    for c in seg:
        if q:
            if c == q:
                q = ""
            else:
                cur.append(c)
        elif c in "'\"":
            q = c
        elif c.isspace():
            if cur:
                toks.append("".join(cur))
                cur = []
        else:
            cur.append(c)
    if cur:
        toks.append("".join(cur))
    return toks[:60]


def shell_explain(args: dict) -> dict:
    cmd = args.get("command")
    if not isinstance(cmd, str) or not cmd.strip():
        raise ToolError("give the command to explain")
    if len(cmd) > CMD_MAX_CHARS:
        raise ToolError(f"command is too long to explain (over {CMD_MAX_CHARS} characters)")
    warnings: list[str] = []
    cleaned = _CTRL.sub(" ", text_safety.strip(cmd)).strip()
    if cleaned != cmd.strip():
        warnings.append("the command contains invisible or control characters, which is a common trick to disguise what it "
                        "does (they were removed for this explanation)")
    from hub.tools.system_read2 import redact_cmdline
    for rx, why in _DANGER:
        if rx.search(cleaned):
            warnings.append(why)
    if _PIPE_EXEC.search(cleaned) and not any("immediately runs" in w for w in warnings):
        warnings.append("its output is piped into something that executes it")
    segs, ops, redirs = _split_command(cleaned)
    rows: list[dict] = []
    worst = "read"
    order = ["read", "env", "net", "write", "exec", "system", "delete"]
    for seg in segs[:20]:
        toks = _tokens(seg)
        if not toks:
            continue
        prog = re.sub(r"^.*[\\/]", "", toks[0]).lower()
        if prog.endswith((".exe", ".cmd", ".bat", ".ps1")):
            prog = prog.rsplit(".", 1)[0]
        what, eff = _PROGRAMS.get(prog, ("is not a command IRIS recognises", "exec"))
        known = prog in _PROGRAMS
        sub = ""
        if prog == "git" and len(toks) > 1:
            sub = toks[1].lower()
            eff = _GIT_SUB.get(sub, "write")
            what = f"git {sub[:30]}: " + {"read": "inspects the repository", "write": "changes the local repository", "net": "talks to the remote",
                                         "delete": "deletes untracked files"}.get(eff, "runs git")
        flag_table = _FLAGS.get(prog, {})
        fl = [{"flag": _clean_str(t, 40), "meaning": flag_table[t.lower() if t.lower() in flag_table else t]}
              for t in toks[1:] if (t.lower() in flag_table or t in flag_table)][:8]
        if known and prog == "robocopy" and any(f["flag"].lower() in ("/mir", "/purge") for f in fl):
            eff = "delete"
        rows.append({"command": redact_cmdline(seg, 200, strict=False), "program": _clean_str(prog, 40), "recognised": known, "what_it_does": what,
                     "effect": _EFFECT_TEXT.get(eff, eff), "flags": fl})
        if order.index(eff) > order.index(worst):
            worst = eff
    if redirs:
        warnings.append("it redirects output with '>'/'>>', which writes (or overwrites) a file")
        if order.index("write") > order.index(worst):
            worst = "write"
    if any(not r["recognised"] for r in rows):
        warnings.append("it contains a program IRIS does not recognise, so the explanation is incomplete")
    ro = False
    try:
        from hub.agent import shellclass
        ro = bool(shellclass.is_read_only(cleaned))
    except Exception:  # noqa: BLE001 - classifier trouble: report "not known read-only"
        ro = False
    danger = any(w for w in warnings if not w.startswith(("it redirects", "it contains a program", "the command contains")))
    risk = "dangerous" if danger else ("read_only" if ro else ("changes_things" if worst in ("write", "delete", "system", "exec", "net") else "unclear"))
    joiner = {"|": "pipes the result into", "&&": "then, if that worked,", "||": "or, if that failed,", ";": "then", "&": "and in parallel"}
    summary = "; ".join(f"{r['program']} {r['what_it_does']}" for r in rows[:6])
    if ops:
        summary += " (steps are joined with: " + ", ".join(sorted({joiner.get(o, o) for o in ops})) + ")"
    out = {"command": redact_cmdline(cleaned, 400, strict=False), "ran": False, "summary": summary[:500], "risk": risk,
           "iris_would_treat_as_read_only": ro, "steps": rows, "operators": sorted(set(ops)), "warnings": warnings[:10]}
    return _finish(out, ("steps",), None)


# ====================================================================================================== registry
_SYNC = {"code_outline": code_outline, "traceback_to_source": traceback_to_source, "yaml_check": yaml_check,
         "toml_check": toml_check, "pydoc_lookup": pydoc_lookup, "license_scan": license_scan, "shell_explain": shell_explain}
_ASYNC = {"sqlite_query": sqlite_query, "docker_status": docker_status, "wsl_status": wsl_status,
          "dev_env_info": dev_env_info, "ci_status": ci_status}

TOOL_DEFINITIONS = [
    _fn("code_outline", "List the classes, functions, methods and constants in a source file with their line numbers, so you can "
        "find your way around without reading it all. Use for 'what's in main.py', 'outline this file', 'where is the "
        "connect function defined', 'show me the structure of this module'. Works on Python, JavaScript/TypeScript and "
        "Verilog files inside the allowed folder. Read-only.",
        {"path": {"type": "string", "description": "path of the .py/.js/.ts/.v/.sv file"}}, ["path"]),
    _fn("traceback_to_source", "Turn an error traceback into the actual source lines it points at, from the owner's registered "
        "projects. Use for 'where did this error come from', 'show me the code that crashed', or after pasting a Python, "
        "Node or pytest traceback. Only files inside registered dev projects are shown. Read-only.",
        {"traceback": {"type": "string", "description": "the traceback / stack trace text"},
         "context": {"type": "integer", "description": "lines of code to show around each frame, 0-10 (default 3)"}}, ["traceback"]),
    _fn("yaml_check", "Check whether a YAML file or pasted YAML is valid and say what top-level keys it has (never prints the "
        "values). Use for 'is this docker-compose valid', 'why won't my config parse', 'check this workflow file'. Safe "
        "parsing only. Give either a file path or the text.",
        {"path": {"type": "string", "description": "path of a .yml/.yaml file in the allowed folder"},
         "text": {"type": "string", "description": "pasted YAML (instead of a path)"}}),
    _fn("toml_check", "Check whether a TOML file or pasted TOML is valid and list its top-level tables and keys (never prints "
        "values). Use for 'is my pyproject.toml valid', 'why won't this Cargo.toml parse'. Give either a file path or the text.",
        {"path": {"type": "string", "description": "path of a .toml file in the allowed folder"},
         "text": {"type": "string", "description": "pasted TOML (instead of a path)"}}),
    _fn("sqlite_query", "Run a read-only SELECT on a SQLite database the owner registered (not IRIS's own database), or list its "
        "tables when no SQL is given. Use for 'what tables are in my notes db', 'how many rows are in the orders table', "
        "'show the latest entries in my project database'. Up to 500 rows, 5 seconds. Cannot change anything.",
        {"db": {"type": "string", "description": "registered database file name (optional when only one is registered)"},
         "sql": {"type": "string", "description": "one SELECT statement; leave empty to list tables and their schema"}}),
    _fn("docker_status", "Show Docker containers (running and stopped) or images on the hub machine. Use for 'what containers are "
        "running', 'is Docker up', 'what docker images do I have'. Read-only.",
        {"what": {"type": "string", "enum": ["containers", "images"], "description": "containers (default) or images"}}),
    _fn("wsl_status", "Show the Windows Subsystem for Linux distributions and whether each is running, or the WSL status. Use for "
        "'is WSL running', 'which Linux distros do I have', 'what WSL version'. Read-only.",
        {"what": {"type": "string", "enum": ["list", "status"], "description": "list (default) or status"}}),
    _fn("dev_env_info", "Report the developer environment on the hub machine: Python, Git, Node, GitHub CLI, Docker, Rust and Go "
        "versions, and duplicate or missing folders on the PATH. Use for 'what versions do I have', 'is node installed', "
        "'why is my PATH messy', 'check my dev setup'. Read-only.", {}),
    _fn("shell_explain", "Explain in plain language what a shell or PowerShell command does, WITHOUT running it: each step, what "
        "the flags mean, whether it reads or changes things, and any danger (deletes, downloads-and-runs, hidden "
        "characters). Use for 'what does this command do', 'is this safe to run', 'explain this one-liner'.",
        {"command": {"type": "string", "description": "the command line to explain"}}, ["command"]),
    _fn("ci_status", "Check GitHub Actions (CI) for a repository: the latest workflow runs, whether they passed, and for a failed run "
        "the failing job, step and the tail of its log. Use for 'did CI pass', 'why is the build red', 'what failed in "
        "the last run', 'check the checks on owner/repo'. Needs the GitHub CLI signed in. Read-only.",
        {"repo": {"type": "string", "description": "owner/name, e.g. octocat/hello"},
         "branch": {"type": "string", "description": "only runs on this branch (optional)"},
         "run_id": {"type": "integer", "description": "a specific run's number (optional)"},
         "failing_log": {"type": "boolean", "description": "include the failing job's log tail (default true)"}}, ["repo"]),
    _fn("pydoc_lookup", "Look up documentation for a Python standard-library or installed-package module, class or function (its "
        "signature, docstring and methods) without importing it. Use for 'how do I use pathlib.Path.glob', 'what does "
        "json.loads take', 'docs for requests.get', 'what's in the shutil module'.",
        {"name": {"type": "string", "description": "dotted name such as json, json.loads or pathlib.Path.glob"}}, ["name"]),
    _fn("license_scan", "List the licences of the installed Python packages (or a project's node_modules) and flag copyleft or "
        "unknown ones. Use for 'what licences do my dependencies use', 'any GPL packages', 'which packages have no "
        "licence'. An inventory from package metadata, not legal advice. Read-only.",
        {"source": {"type": "string", "enum": ["python", "node"], "description": "python (default, the hub's packages) or node"},
         "path": {"type": "string", "description": "project folder (only for source=node)"},
         "show": {"type": "string", "enum": ["all", "copyleft", "unknown", "attention"], "description": "which rows to list"},
         "filter": {"type": "string", "description": "only package names containing this text"}}),
]


async def run(name: str, args: dict, origin_device_id: str | None = None) -> dict:
    args = args if isinstance(args, dict) else {}
    try:
        if name in _SYNC:
            return await asyncio.to_thread(_SYNC[name], args)
        fn = _ASYNC.get(name)
        if fn is None:
            return {"ok": False, "error": f"unknown tool '{name}'"}
        return await fn(args)
    except ToolError as e:
        return _fail(str(e))
    except Exception as e:  # noqa: BLE001 - a reader bug must not escape as a traceback to the model
        log.warning("%s failed: %s", name, type(e).__name__)
        return _fail(f"{name} could not finish ({type(e).__name__})")


dispatch = async_dispatch = run

_P = policy_decl.ToolPolicy
for _n, _rt, _where in (
        ("code_outline", "file", "hub machine (reads one file inside the file sandbox)"),
        ("traceback_to_source", "file", "hub machine (reads files inside registered dev_projects roots)"),
        ("yaml_check", "file", "hub machine (parses one file inside the file sandbox, or pasted text)"),
        ("toml_check", "file", "hub machine (parses one file inside the file sandbox, or pasted text)"),
        ("sqlite_query", "private", "hub machine (read-only SELECT on a database in the admin-only sqlite_allowed setting)"),
        ("docker_status", "private", "hub machine (docker ps / docker images, read-only)"),
        ("wsl_status", "-", "hub machine (wsl -l -v / --status, read-only)"),
        ("dev_env_info", "-", "hub machine (tool --version queries and the PATH)"),
        ("shell_explain", "-", "hub machine (static text analysis; runs nothing)"),
        ("pydoc_lookup", "file", "hub machine (reads stdlib/site-packages source; never imports)"),
        ("license_scan", "file", "hub machine (reads package metadata; node mode reads a sandbox project)")):
    policy_decl.declare(_n, _P(policy="read_only", egress="local", domain="observe", runs_on=_where, result_taint=_rt))
policy_decl.declare("ci_status", _P(policy="read_only", egress="cloud", domain="observe",
                                    runs_on="hub machine (gh api GET of GitHub Actions run, job and log endpoints)",
                                    result_taint="private"))
