"""Read-only data tools (W1-b): ``xlsx_read``, ``table_query``, ``json_query``, ``stats_describe``.

Design rules (each has adversarial tests in ``tests/test_tools_data.py``):

* READ-ONLY and local. Every path goes through ``file_system._safe_path`` (FILE_SYSTEM_ROOT sandbox, protected
  locations refused). The result is marked untrusted exactly like ``file_read`` (``untrusted_source`` of the file).
* NOTHING IS EVALUATED. Workbook formulas are returned as text (``formulas``), never calculated; the cached value
  the file already holds is shown. Filters use a small grammar defined here (``compile_where``): comparison /
  contains / startswith / endswith / in / is null joined by and / or / not. No ``eval``, no SQL, no regexes (no
  ReDoS), no function calls. A structured list-of-dicts form compiles to the same tree.
* Budgets everywhere: source bytes, decompressed bytes (shared with ``doc_text._Budget``: zip bomb / ratio / part
  count / DTD+entity refusal), rows, columns, cells, characters per cell, groups, result size and wall-clock time.
  A result that did not cover the whole file says so (``complete: false`` plus a warning in ``summary``).
* CSV-injection safe display: a string cell that starts with ``= + - @`` (or a tab / CR) is shown with a leading
  apostrophe so it is text, and counted / located in ``formula_like`` (numbers such as ``-5`` are numbers, not flagged).
* Encodings: UTF-8 (with or without BOM), UTF-16 with BOM, else Windows-1252 (never crashes). NUL / control
  characters are stripped from the display. NaN / inf / huge numbers are shown as strings, never as invalid JSON.
* Only the standard library is used (no openpyxl / pandas: neither is in ``hub/requirements.lock.txt``).
"""
from __future__ import annotations

import asyncio
import csv
import io
import json
import math
import posixpath
import re
import time
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from xml.etree import ElementTree as ET

from hub import logs
from hub.tools import doc_text, file_system, policy_decl

# ---- budgets --------------------------------------------------------------------------------------------------------
MAX_SOURCE_BYTES = 25 * 1024 * 1024
MAX_JSON_BYTES = 10 * 1024 * 1024
MAX_ROWS = 100_000            # data rows scanned
MAX_COLS = 200
MAX_CELLS = 500_000
MAX_CELL_CHARS = 2_000        # kept per cell while loading
DISPLAY_CHARS = 500           # shown per cell
MAX_GROUPS = 50_000
MAX_LIMIT = 200
DEFAULT_LIMIT = 50
MAX_READ_CELLS = 5_000        # xlsx_read output cells
MAX_SHEETS = 256
MAX_ZIP_ENTRIES = 2_000
MAX_SHARED_STRINGS = 500_000
TIME_BUDGET_S = 8.0
TOOL_TIMEOUT_S = 30.0
MAX_EXPR_CHARS = 1_000
MAX_EXPR_NODES = 200
MAX_EXPR_DEPTH = 20
MAX_JSON_DEPTH = 64
MAX_JSON_SEGMENTS = 30
MAX_JSON_VISITS = 200_000
MAX_JSON_MATCHES = 200
MAX_RESULT_CHARS = 40_000

TABLE_EXTS = {".csv": ",", ".tsv": "\t", ".tab": "\t", ".txt": ","}
XLSX_EXTS = (".xlsx", ".xlsm")
JSON_EXTS = (".json", ".jsonl", ".ndjson")
_FORMULA_LEAD = ("=", "+", "-", "@", "\t", "\r")
_CTRL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_NUM = re.compile(r"^[+-]?(\d+(\.\d*)?|\.\d+)([eE][+-]?\d+)?$")
_REF = re.compile(r"^([A-Za-z]{1,3})(\d{1,7})$")


class DataError(Exception):
    """Expected failure; the message is shown to the model as-is."""


class _Clock:
    def __init__(self, seconds: float | None = None) -> None:
        self.deadline = time.monotonic() + (TIME_BUDGET_S if seconds is None else seconds)

    def check(self) -> None:
        if time.monotonic() > self.deadline:
            raise DataError(f"time budget exceeded ({TIME_BUDGET_S:g}s): the file or query is too big for this tool; "
                            "narrow it (range, where, limit)")


# ---- display (CSV-injection safe, JSON safe) -------------------------------------------------------------------------
class Display:
    """Turns raw values into JSON-safe display values and records formula-like text cells."""

    def __init__(self) -> None:
        self.flagged = 0
        self.examples: list[str] = []

    def text(self, s: str, where: str = "") -> str:
        s = _CTRL.sub("", s)
        if s[:1] in _FORMULA_LEAD:
            self.flagged += 1
            if len(self.examples) < 10 and where:
                self.examples.append(where)
            s = "'" + s
        return s[:DISPLAY_CHARS] + ("..." if len(s) > DISPLAY_CHARS else "")

    def val(self, v, where: str = ""):
        if v is None or isinstance(v, bool):
            return v
        if isinstance(v, int):
            return v if abs(v) < 10 ** 30 else str(v)[:40] + "..."
        if isinstance(v, float):
            return v if math.isfinite(v) else ("NaN" if math.isnan(v) else ("Infinity" if v > 0 else "-Infinity"))
        return self.text(v if isinstance(v, str) else str(v), where)

    def report(self) -> dict:
        if not self.flagged:
            return {}
        return {"formula_like": {"count": self.flagged, "examples": self.examples,
                                 "note": "text starting with = + - @ is shown with a leading apostrophe: it is text, "
                                         "never a formula and was not evaluated"}}


def _parse_cell(raw: str):
    """CSV cell text -> None | number | str. Leading-zero ids, NaN/inf spellings and huge numbers stay strings."""
    s = raw.strip()
    if s == "":
        return None
    if len(s) <= 40 and _NUM.match(s) and not (len(s.lstrip("+-")) > 1 and s.lstrip("+-")[0] == "0"
                                                and s.lstrip("+-")[1].isdigit()):
        try:
            if re.fullmatch(r"[+-]?\d+", s):
                return int(s)
            f = float(s)
            if math.isfinite(f):
                return f
        except (ValueError, OverflowError):
            pass
    return raw[:MAX_CELL_CHARS]


def _num(v) -> float | None:
    if isinstance(v, bool) or v is None:
        return None
    if isinstance(v, (int, float)):
        try:
            f = float(v)
        except OverflowError:
            return None
        return f if math.isfinite(f) else None
    return None


# ---- files ----------------------------------------------------------------------------------------------------------
def _resolve(path: object, exts: tuple[str, ...] | dict) -> Path:
    if not isinstance(path, str) or not path.strip():
        raise DataError("path is required")
    if "\x00" in path:
        raise DataError("path contains a NUL byte")
    rest = re.sub(r"^\s*[A-Za-z]:", "", path, count=1)       # a leading drive letter is fine; any other ':' is a stream
    if ":" in rest:
        raise DataError("alternate data streams (':' after the drive) are not allowed in paths")
    try:
        p = file_system._safe_path(path.strip())
    except PermissionError as e:
        raise DataError(str(e)) from e
    except (OSError, ValueError) as e:
        raise DataError(f"bad path ({type(e).__name__})") from e
    try:
        if not p.is_file():
            raise DataError(f"File not found: {path}")
        if p.suffix.lower() not in exts:
            raise DataError(f"unsupported file type {p.suffix or '(none)'}: expected one of {', '.join(sorted(exts))}")
        return p
    except OSError as e:
        raise DataError(f"cannot access {path} ({type(e).__name__})") from e


def _read_bytes(p: Path, cap: int) -> bytes:
    try:
        if p.stat().st_size > cap:
            raise DataError(f"{p.name} is too large for this tool (over {cap // (1024 * 1024)} MB)")
        with open(p, "rb") as f:
            data = f.read(cap + 1)   # bounded even if the size changed under us
    except OSError as e:
        raise DataError(f"cannot read {p.name} ({type(e).__name__})") from e
    if len(data) > cap:
        raise DataError(f"{p.name} is too large for this tool (over {cap // (1024 * 1024)} MB)")
    return data


def _decode(data: bytes) -> tuple[str, str]:
    if data.startswith(b"\xef\xbb\xbf"):
        return data[3:].decode("utf-8", "replace"), "utf-8-sig"
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        return data.decode("utf-16", "replace"), "utf-16"
    try:
        return data.decode("utf-8"), "utf-8"
    except UnicodeDecodeError:
        return data.decode("cp1252", "replace"), "cp1252 (fallback)"


def _redact(v):
    """Mask secret-looking text (same redactor as file_tail/file_diff) in every string of a result."""
    if isinstance(v, str):
        return logs.redact_output(v) if len(v) >= 6 else v
    if isinstance(v, list):
        return [_redact(x) for x in v]
    if isinstance(v, dict):
        return {k: _redact(x) for k, x in v.items()}
    return v


def _mark(p: Path, out: dict) -> dict:
    out = _redact(out)
    src = file_system.untrusted_source(p)
    return file_system.mark_untrusted_file(out, src) if src else out


# ---- tables ---------------------------------------------------------------------------------------------------------
@dataclass
class Table:
    columns: list[str]
    rows: list[list]
    complete: bool = True
    notes: list[str] = field(default_factory=list)
    source: str = ""


def _dedupe_headers(raw: list) -> list[str]:
    seen: dict[str, int] = {}
    out = []
    for i, h in enumerate(raw):
        name = "" if h is None else (h if isinstance(h, str) else str(h))
        name = _CTRL.sub("", name).strip()[:100] or f"col{i + 1}"
        base, n = name, seen.get(name.lower(), 0)
        while name.lower() in seen:
            n += 1
            name = f"{base}_{n}"
        seen[name.lower()] = 1
        out.append(name)
    return out


def _load_csv(p: Path, delimiter: str | None, header: bool, clock: _Clock) -> Table:
    text, enc = _decode(_read_bytes(p, MAX_SOURCE_BYTES))
    text = text.replace("\x00", "")
    delim = delimiter or TABLE_EXTS.get(p.suffix.lower(), ",")
    if delim not in {",", ";", "\t", "|"}:
        raise DataError("delimiter must be one of , ; tab |")
    csv.field_size_limit(1 << 20)
    reader = csv.reader(io.StringIO(text, newline=""), delimiter=delim, strict=False)
    rows: list[list] = []
    raw_header: list | None = None
    notes = [f"encoding: {enc}"]
    complete = True
    ncols = 0
    cells = 0
    try:
        for i, rec in enumerate(reader):
            if i % 500 == 0:
                clock.check()
            if not rec:
                continue
            if len(rec) > MAX_COLS:
                if "columns" not in " ".join(notes):
                    notes.append(f"only the first {MAX_COLS} columns are read")
                rec = rec[:MAX_COLS]
            if header and raw_header is None:
                raw_header = rec
                continue
            if len(rows) >= MAX_ROWS or cells > MAX_CELLS:
                complete = False
                break
            cells += len(rec)
            rows.append([_parse_cell(c) for c in rec])
            ncols = max(ncols, len(rec))
    except csv.Error as e:
        raise DataError(f"not valid delimited text ({e})") from e
    ncols = max(ncols, len(raw_header or []))
    if ncols == 0:
        raise DataError("the file has no data")
    cols = _dedupe_headers((raw_header or []) + [None] * (ncols - len(raw_header or [])) if header
                           else [None] * ncols)
    for r in rows:
        if len(r) < ncols:
            r.extend([None] * (ncols - len(r)))
    if not complete:
        notes.append(f"only the first {MAX_ROWS} data rows were read")
    return Table(cols, rows, complete, notes, "csv")


_COLRE = re.compile(r"^[A-Za-z]{1,3}$")


def _col_index(letters: str) -> int:
    n = 0
    for ch in letters.upper():
        n = n * 26 + (ord(ch) - 64)
    return n


def _col_letters(n: int) -> str:
    s = ""
    while n > 0:
        n, r = divmod(n - 1, 26)
        s = chr(65 + r) + s
    return s


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


_ENC = re.compile(rb"encoding\s*=\s*[\"']([^\"']+)[\"']", re.I)


def _xml_part(b: doc_text._Budget, z: zipfile.ZipFile, name: str) -> bytes:
    try:
        data = b.take_part(z, name)
    except doc_text.Unreadable as e:
        raise DataError(f"cannot read workbook: {e}") from e
    except KeyError:
        raise DataError(f"not an Excel workbook: missing part {name}") from None
    if data[:2] in (b"\xff\xfe", b"\xfe\xff") or b"\x00" in data[:4]:
        raise DataError("workbook part is not UTF-8 XML (refused)")
    m = _ENC.search(data[:200])
    if m and m.group(1).lower() not in (b"utf-8", b"us-ascii"):
        raise DataError("workbook part uses an unsupported XML encoding (refused)")
    return data


@dataclass
class Sheet:
    name: str
    path: str
    hidden: bool
    dimension: str | None = None


@dataclass
class SheetData:
    cells: dict[int, dict[int, object]]
    formulas: dict[str, str]
    complete: bool
    max_row: int
    max_col: int
    notes: list[str]


class Workbook:
    def __init__(self, p: Path) -> None:
        self.p = p
        self.clock = _Clock()
        self.budget = doc_text._Budget()
        data = _read_bytes(p, doc_text.MAX_SOURCE_BYTES)
        try:
            self.z = zipfile.ZipFile(io.BytesIO(data))
        except zipfile.BadZipFile:
            raise DataError("not a valid .xlsx (corrupt, an old .xls, or password-protected)") from None
        if len(self.z.infolist()) > MAX_ZIP_ENTRIES:
            raise DataError(f"refused: workbook has more than {MAX_ZIP_ENTRIES} parts")
        self.sheets = self._sheets()
        self._shared: list[str] | None = None

    def _sheets(self) -> list[Sheet]:
        wb = ET.fromstring(_xml_part(self.budget, self.z, "xl/workbook.xml"))
        rels: dict[str, str] = {}
        if "xl/_rels/workbook.xml.rels" in self.z.namelist():
            for r in ET.fromstring(_xml_part(self.budget, self.z, "xl/_rels/workbook.xml.rels")):
                rels[r.get("Id", "")] = r.get("Target", "")
        out = []
        for el in wb.iter():
            if _local(el.tag) != "sheet":
                continue
            if len(out) >= MAX_SHEETS:
                break
            rid = next((v for k, v in el.attrib.items() if _local(k) == "id"), "")
            target = rels.get(rid, "")
            if target.startswith("/"):
                part = posixpath.normpath(target.lstrip("/"))
            else:
                part = posixpath.normpath("xl/" + target)
            if not target or part.startswith("..") or not part.startswith("xl/"):
                continue
            out.append(Sheet(_CTRL.sub("", el.get("name") or f"Sheet{len(out) + 1}")[:100], part,
                             (el.get("state") or "visible") != "visible"))
        if not out:
            raise DataError("the workbook has no readable sheets")
        return out

    def pick(self, sheet) -> Sheet:
        if sheet in (None, ""):
            return next((s for s in self.sheets if not s.hidden), self.sheets[0])
        if isinstance(sheet, bool):
            raise DataError("sheet must be a name or a 1-based number")
        if isinstance(sheet, int) or (isinstance(sheet, str) and sheet.strip().isdigit()):
            i = int(sheet)
            if 1 <= i <= len(self.sheets):
                return self.sheets[i - 1]
            raise DataError(f"sheet number {i} is out of range (1..{len(self.sheets)})")
        if isinstance(sheet, str):
            hit = [s for s in self.sheets if s.name == sheet] or [s for s in self.sheets
                                                                  if s.name.lower() == sheet.lower()]
            if hit:
                return hit[0]
        raise DataError(f"no such sheet: {str(sheet)[:60]!r}; sheets are {[s.name for s in self.sheets]}")

    def shared(self) -> list[str]:
        if self._shared is not None:
            return self._shared
        out: list[str] = []
        if "xl/sharedStrings.xml" in self.z.namelist():
            data = _xml_part(self.budget, self.z, "xl/sharedStrings.xml")
            try:
                for _ev, el in ET.iterparse(io.BytesIO(data), events=("end",)):
                    if _local(el.tag) == "si":
                        out.append(self.budget.add_chars("".join(
                            t.text or "" for t in el.iter() if _local(t.tag) == "t"))[:MAX_CELL_CHARS])
                        el.clear()
                        if len(out) > MAX_SHARED_STRINGS:
                            raise DataError("too many shared strings (refused)")
            except ET.ParseError as e:
                raise DataError(f"malformed workbook XML ({e})") from e
            except doc_text.Unreadable as e:
                raise DataError(f"cannot read workbook: {e}") from e
        self._shared = out
        return out

    def dimension(self, s: Sheet) -> str | None:
        try:
            info = self.z.getinfo(s.path)
            with self.z.open(info) as f:
                head = f.read(4096)
        except (KeyError, OSError, zipfile.BadZipFile):
            return None
        m = re.search(rb"<dimension\s+ref=\"([A-Za-z0-9:]{1,24})\"", head)
        return m.group(1).decode() if m else None

    def read(self, s: Sheet, *, min_row=1, max_row=MAX_ROWS + 1, min_col=1, max_col=MAX_COLS,
             max_cells=MAX_CELLS) -> SheetData:
        shared = self.shared()
        data = _xml_part(self.budget, self.z, s.path)
        cells: dict[int, dict[int, object]] = {}
        formulas: dict[str, str] = {}
        notes: list[str] = []
        complete = True
        n_cells = 0
        mr = mc = 0
        next_row = 0
        try:
            row_no = 0
            col_no = 0
            for ev, el in ET.iterparse(io.BytesIO(data), events=("start", "end")):
                tag = _local(el.tag)
                if ev == "start":
                    if tag == "row":
                        row_no = int(el.get("r")) if (el.get("r") or "").isdigit() else row_no + 1
                        col_no = 0
                    continue
                if tag == "c":
                    m = _REF.match(el.get("r") or "")
                    if m:
                        col_no = _col_index(m.group(1))
                    else:
                        col_no += 1
                    if m and int(m.group(2)) != row_no:
                        row_no = int(m.group(2))
                    if row_no > max_row:
                        complete = False
                        break
                    if col_no > MAX_COLS and col_no > max_col:
                        el.clear()
                        continue
                    if min_row <= row_no <= max_row and min_col <= col_no <= max_col:
                        if n_cells % 1000 == 0:
                            self.clock.check()
                        if n_cells >= max_cells:
                            complete = False
                            break
                        val, formula = self._cell(el, shared)
                        if formula is not None:
                            if len(formulas) < 5000:
                                formulas[f"{_col_letters(col_no)}{row_no}"] = formula[:1000]
                        if val is not None:
                            cells.setdefault(row_no, {})[col_no] = val
                            n_cells += 1
                            mr, mc = max(mr, row_no), max(mc, col_no)
                    el.clear()
                elif tag == "row":
                    next_row += 1
                    if next_row % 2000 == 0:
                        self.clock.check()
                    el.clear()
        except ET.ParseError as e:
            raise DataError(f"malformed workbook XML ({e})") from e
        if not complete:
            notes.append("the sheet was cut at a size limit; later rows/cells were not read")
        return SheetData(cells, formulas, complete, mr, mc, notes)

    @staticmethod
    def _cell(el, shared: list[str]):
        t = el.get("t")
        v = f = inline = None
        for ch in el:
            tg = _local(ch.tag)
            if tg == "v":
                v = ch.text
            elif tg == "f":
                f = (ch.text or "") or "(shared formula)"
            elif tg == "is":
                inline = "".join(x.text or "" for x in ch.iter() if _local(x.tag) == "t")
        formula = f
        if t == "inlineStr" or (inline is not None and v is None):
            val: object = inline
        elif v is None:
            val = None
        elif t == "s":
            val = shared[int(v)] if v.strip().isdigit() and int(v) < len(shared) else None
        elif t == "b":
            val = v.strip() == "1"
        elif t == "e":
            val = "#ERR:" + v.strip()[:20]
        elif t in ("str", "d"):
            val = v[:MAX_CELL_CHARS]
        else:
            vs = v.strip()
            if len(vs) <= 40 and _NUM.match(vs):
                try:
                    num = float(vs)
                    val = (int(vs) if re.fullmatch(r"[+-]?\d+", vs) else num) if math.isfinite(num) else vs
                except (ValueError, OverflowError):
                    val = vs
            else:
                val = vs[:100]
        if isinstance(val, str) and val == "":
            val = None
        return val, formula


def _load_xlsx(p: Path, sheet, header: bool) -> Table:
    wb = Workbook(p)
    s = wb.pick(sheet)
    sd = wb.read(s, max_row=MAX_ROWS + 2)
    if not sd.cells:
        raise DataError(f"sheet {s.name!r} has no data")
    rn = sorted(sd.cells)
    ncols = min(sd.max_col, MAX_COLS)

    def dense(r: int) -> list:
        row = sd.cells[r]
        return [row.get(c) for c in range(1, ncols + 1)]
    raw_header = dense(rn[0]) if header else [None] * ncols
    body = rn[1:] if header else rn
    complete = sd.complete
    if len(body) > MAX_ROWS:
        body, complete = body[:MAX_ROWS], False
    notes = [f"sheet: {s.name}"] + sd.notes
    if not complete:
        notes.append(f"only the first {MAX_ROWS} data rows were read")
    return Table(_dedupe_headers(raw_header), [dense(r) for r in body], complete, notes, "xlsx")


def load_table(p: Path, *, sheet=None, header=True, delimiter=None, clock: _Clock) -> Table:
    if p.suffix.lower() in XLSX_EXTS:
        return _load_xlsx(p, sheet, header)
    return _load_csv(p, delimiter, header, clock)


# ---- filter grammar -------------------------------------------------------------------------------------------------
# or   := and ('or' and)*          and := not ('and' not)*        not := 'not' not | atom
# atom := '(' or ')' | operand ( cmp operand | 'contains' operand | 'startswith' operand | 'endswith' operand
#                              | 'in' '(' lit (',' lit)* ')' | 'is' ['not'] 'null' )
# operand := column | literal      column := bare_name | [bracketed name]      literal := 'str' | "str" | number | true | false | null
_TOKEN = re.compile(r"""\s*(?:
    (?P<str>'(?:[^'\\]|\\.|'')*'|"(?:[^"\\]|\\.|"")*")|
    (?P<br>\[[^\]\r\n]{1,100}\])|
    (?P<num>[+-]?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?)(?![\w.])|
    (?P<op><=|>=|==|!=|<>|=|<|>)|
    (?P<punct>[(),])|
    (?P<id>(?:@\.)?[^\W\d][\w.]*|(?:@\.)?\d[\w.]*[^\W\d_][\w.]*)
)""", re.X | re.U)
_KEYWORDS = {"and", "or", "not", "contains", "startswith", "endswith", "in", "is", "null", "true", "false"}


def _tokenize(text: str) -> list[tuple[str, str]]:
    if len(text) > MAX_EXPR_CHARS:
        raise DataError(f"filter is too long (max {MAX_EXPR_CHARS} characters)")
    toks, pos = [], 0
    text = text.strip()
    while pos < len(text):
        m = _TOKEN.match(text, pos)
        if not m or m.end() == pos:
            raise DataError(f"filter: cannot read near {text[pos:pos + 20]!r}")
        pos = m.end()
        kind = m.lastgroup
        tok = m.group(kind)
        if kind == "id" and tok.lower() in _KEYWORDS:
            kind, tok = "kw", tok.lower()
        toks.append((kind, tok))
        if len(toks) > 400:
            raise DataError("filter is too complex")
    return toks


class _Parser:
    def __init__(self, toks: list[tuple[str, str]]) -> None:
        self.t, self.i, self.nodes = toks, 0, 0

    def peek(self):
        return self.t[self.i] if self.i < len(self.t) else (None, None)

    def take(self):
        tok = self.peek()
        self.i += 1
        return tok

    def node(self, n, depth):
        self.nodes += 1
        if self.nodes > MAX_EXPR_NODES or depth > MAX_EXPR_DEPTH:
            raise DataError("filter is too complex")
        return n

    def parse(self):
        n = self.or_(0)
        if self.i != len(self.t):
            raise DataError(f"filter: unexpected {self.peek()[1]!r}")
        return n

    def or_(self, d):
        parts = [self.and_(d + 1)]
        while self.peek() == ("kw", "or"):
            self.take()
            parts.append(self.and_(d + 1))
        return self.node(parts[0] if len(parts) == 1 else ("or", parts), d)

    def and_(self, d):
        parts = [self.not_(d + 1)]
        while self.peek() == ("kw", "and"):
            self.take()
            parts.append(self.not_(d + 1))
        return self.node(parts[0] if len(parts) == 1 else ("and", parts), d)

    def not_(self, d):
        if self.peek() == ("kw", "not"):
            self.take()
            return self.node(("not", self.not_(d + 1)), d)
        return self.atom(d + 1)

    def operand(self):
        kind, tok = self.take()
        if kind == "str":
            q = tok[0]
            body = tok[1:-1].replace(q + q, q)
            return ("lit", re.sub(r"\\(.)", r"\1", body))
        if kind == "num":
            try:
                f = float(tok)
            except (ValueError, OverflowError):
                raise DataError(f"filter: bad number {tok!r}") from None
            if not math.isfinite(f):
                raise DataError(f"filter: number out of range {tok[:20]!r}")
            return ("lit", int(tok) if re.fullmatch(r"[+-]?\d+", tok) and len(tok) < 18 else f)
        if kind == "kw" and tok in ("true", "false"):
            return ("lit", tok == "true")
        if kind == "kw" and tok == "null":
            return ("lit", None)
        if kind == "br":
            return ("col", tok[1:-1].strip())
        if kind == "id":
            return ("col", tok[2:] if tok.startswith("@.") else tok.lstrip("@"))
        raise DataError(f"filter: expected a column or value, got {tok!r}" if tok else "filter: unexpected end")

    def atom(self, d):
        if self.peek() == ("punct", "("):
            self.take()
            n = self.or_(d + 1)
            if self.take() != ("punct", ")"):
                raise DataError("filter: missing )")
            return n
        lhs = self.operand()
        kind, tok = self.peek()
        if kind == "op":
            self.take()
            return self.node(("cmp", {"==": "=", "<>": "!="}.get(tok, tok), lhs, self.operand()), d)
        if kind == "kw" and tok in ("contains", "startswith", "endswith"):
            self.take()
            return self.node((tok, lhs, self.operand()), d)
        if kind == "kw" and tok == "in":
            self.take()
            if self.take() != ("punct", "("):
                raise DataError("filter: 'in' needs a parenthesised list")
            vals = []
            while True:
                vals.append(self.operand())
                if len(vals) > 200:
                    raise DataError("filter: 'in' list is too long")
                k = self.take()
                if k == ("punct", ")"):
                    break
                if k != ("punct", ","):
                    raise DataError("filter: bad 'in' list")
            return self.node(("in", lhs, vals), d)
        if kind == "kw" and tok == "is":
            self.take()
            neg = self.peek() == ("kw", "not")
            if neg:
                self.take()
            if self.take() != ("kw", "null"):
                raise DataError("filter: expected 'null' after 'is'")
            return self.node(("isnull", lhs, neg), d)
        raise DataError(f"filter: incomplete condition near {tok!r}" if tok else "filter: incomplete condition")


_STRUCT_OPS = {"=": "=", "==": "=", "eq": "=", "!=": "!=", "ne": "!=", "<>": "!=", "<": "<", "lt": "<", "<=": "<=",
               "le": "<=", ">": ">", "gt": ">", ">=": ">=", "ge": ">=", "contains": "contains",
               "startswith": "startswith", "endswith": "endswith", "in": "in", "is_null": "isnull",
               "not_null": "notnull"}


def _from_struct(w, depth=0, count=None):
    count = count if count is not None else [0]
    count[0] += 1
    if count[0] > MAX_EXPR_NODES or depth > MAX_EXPR_DEPTH:
        raise DataError("filter is too complex")
    if isinstance(w, list):
        if not w:
            raise DataError("filter: empty condition list")
        parts = [_from_struct(x, depth + 1, count) for x in w]
        return parts[0] if len(parts) == 1 else ("and", parts)
    if not isinstance(w, dict):
        raise DataError("filter: each condition must be an object like {col, op, value}")
    if "any" in w or "or" in w:
        lst = w.get("any", w.get("or"))
        if not isinstance(lst, list) or not lst:
            raise DataError("filter: 'any' needs a non-empty list")
        return ("or", [_from_struct(x, depth + 1, count) for x in lst])
    if "all" in w or "and" in w:
        lst = w.get("all", w.get("and"))
        if not isinstance(lst, list) or not lst:
            raise DataError("filter: 'all' needs a non-empty list")
        return ("and", [_from_struct(x, depth + 1, count) for x in lst])
    if "not" in w:
        return ("not", _from_struct(w["not"], depth + 1, count))
    col, op = w.get("col", w.get("column")), str(w.get("op", "=")).lower()
    if not isinstance(col, str) or op not in _STRUCT_OPS:
        raise DataError(f"filter: condition needs col and op (one of {sorted(set(_STRUCT_OPS))})")
    op = _STRUCT_OPS[op]
    lhs = ("col", col)
    if op in ("isnull", "notnull"):
        return ("isnull", lhs, op == "notnull")
    val = w.get("value")
    if op == "in":
        if not isinstance(val, list) or len(val) > 200:
            raise DataError("filter: 'in' needs a list of at most 200 values")
        return ("in", lhs, [("lit", _lit(v)) for v in val])
    if op in ("contains", "startswith", "endswith"):
        return (op, lhs, ("lit", _lit(val)))
    return ("cmp", op, lhs, ("lit", _lit(val)))


def _lit(v):
    if v is None or isinstance(v, (bool, int, float, str)):
        if isinstance(v, float) and not math.isfinite(v):
            raise DataError("filter: value out of range")
        return v
    raise DataError("filter: values must be strings, numbers, booleans or null")


def _eq(a, b) -> bool:
    if a is None or b is None:
        return False
    fa, fb = (_num(a), _num(b)) if not isinstance(a, bool) and not isinstance(b, bool) else (None, None)
    if fa is not None and fb is not None:
        return fa == fb
    return str(a).casefold() == str(b).casefold()


def _order(a, b) -> int | None:
    """-1/0/1, or None when the two cannot be ordered (null, or text vs number that is not numeric)."""
    if a is None or b is None:
        return None
    fa, fb = _num(a), _num(b)
    if fa is None and isinstance(a, str) and _NUM.match(a.strip() or "x"):
        fa = _num(_parse_cell(a))
    if fb is None and isinstance(b, str) and _NUM.match(b.strip() or "x"):
        fb = _num(_parse_cell(b))
    if fa is not None and fb is not None:
        return (fa > fb) - (fa < fb)
    if isinstance(a, str) and isinstance(b, str):
        x, y = a.casefold(), b.casefold()
        return (x > y) - (x < y)
    return None


def compile_where(where, resolve, getter):
    """-> predicate(row). ``resolve(name)`` maps a column name to a key (raising DataError), ``getter(row, key)``."""
    if where in (None, "", [], {}):
        return None
    if not isinstance(where, str):
        try:
            n_chars = len(json.dumps(where, default=str))
        except (TypeError, ValueError, RecursionError):
            raise DataError("filter is not valid JSON-like data") from None
        if n_chars > MAX_EXPR_CHARS:
            raise DataError(f"filter is too long (max {MAX_EXPR_CHARS} characters)")
    tree = _Parser(_tokenize(where)).parse() if isinstance(where, str) else _from_struct(where)

    def operand(o):
        if o[0] == "lit":
            v = o[1]
            return lambda row: v
        key = resolve(o[1])
        return lambda row: getter(row, key)

    def build(n):
        k = n[0]
        if k in ("and", "or"):
            subs = [build(x) for x in n[1]]
            return (lambda row: all(s(row) for s in subs)) if k == "and" else (lambda row: any(s(row) for s in subs))
        if k == "not":
            s = build(n[1])
            return lambda row: not s(row)
        if k == "cmp":
            op, a, b = n[1], operand(n[2]), operand(n[3])
            if op == "=":
                return lambda row: _eq(a(row), b(row))
            if op == "!=":
                return lambda row: (a(row) is not None and b(row) is not None and not _eq(a(row), b(row)))

            def cmp(row):
                c = _order(a(row), b(row))
                return c is not None and {"<": c < 0, "<=": c <= 0, ">": c > 0, ">=": c >= 0}[op]
            return cmp
        if k in ("contains", "startswith", "endswith"):
            a, b = operand(n[1]), operand(n[2])

            def text(row):
                x, y = a(row), b(row)
                if x is None or y is None:
                    return False
                x, y = str(x).casefold(), str(y).casefold()
                return y in x if k == "contains" else (x.startswith(y) if k == "startswith" else x.endswith(y))
            return text
        if k == "in":
            a, vals = operand(n[1]), [v[1] for v in n[2]]
            return lambda row: any(_eq(a(row), v) for v in vals)
        if k == "isnull":
            a, neg = operand(n[1]), n[2]
            return lambda row: (a(row) is not None) if neg else (a(row) is None)
        raise DataError("filter: internal error")
    return build(tree)


# ---- table_query ----------------------------------------------------------------------------------------------------
def _resolver(columns: list[str]):
    lower: dict[str, list[int]] = {}
    for i, c in enumerate(columns):
        lower.setdefault(c.lower(), []).append(i)

    def resolve(name) -> int:
        if not isinstance(name, str):
            raise DataError("column names must be strings")
        n = name.strip()
        if n in columns:
            return columns.index(n)
        hit = lower.get(n.lower(), [])
        if len(hit) == 1:
            return hit[0]
        if re.fullmatch(r"#\d{1,3}", n) and 1 <= int(n[1:]) <= len(columns):
            return int(n[1:]) - 1
        raise DataError(f"unknown column {n[:60]!r}; columns are {columns[:60]}")
    return resolve


def _sort_key(v):
    if v is None:
        return (2, 0.0, "")
    f = _num(v)
    if f is not None:
        return (0, f, "")
    return (1, 0.0, str(v).casefold())


def _str_list(v, what: str, cap: int) -> list:
    if v in (None, "", []):
        return []
    if isinstance(v, str):
        v = [x.strip() for x in v.split(",") if x.strip()]
    if not isinstance(v, list) or len(v) > cap:
        raise DataError(f"{what} must be a list of at most {cap} items")
    return v


def _agg(fn: str, vals: list):
    nn = [v for v in vals if v is not None]
    if fn == "count":
        return len(nn)
    if fn == "count_distinct":
        return len({(_num(v) if _num(v) is not None else str(v).casefold()) for v in nn})
    nums = [x for x in (_num(v) for v in nn) if x is not None]
    if fn in ("min", "max"):
        if nums and len(nums) == len(nn):
            return min(nums) if fn == "min" else max(nums)
        return (min if fn == "min" else max)(nn, key=_sort_key) if nn else None
    if not nums:
        return None
    try:
        if fn == "sum":
            return math.fsum(nums)
        if fn == "avg":
            return math.fsum(nums) / len(nums)
        if fn == "median":
            s = sorted(nums)
            m = len(s) // 2
            return s[m] if len(s) % 2 else (s[m - 1] + s[m]) / 2
    except (OverflowError, ValueError):
        return float("inf")
    raise DataError(f"unknown aggregate {fn!r}")


AGG_FNS = ("count", "count_distinct", "sum", "avg", "min", "max", "median")


def table_query(path, sheet=None, header=True, select=None, where=None, order_by=None, group_by=None,
                aggregates=None, limit=DEFAULT_LIMIT, offset=0, delimiter=None) -> dict:
    p = _resolve(path, tuple(TABLE_EXTS) + XLSX_EXTS)
    clock = _Clock()
    limit = _int(limit, "limit", 1, MAX_LIMIT, DEFAULT_LIMIT)
    offset = _int(offset, "offset", 0, MAX_ROWS, 0)
    t = load_table(p, sheet=sheet, header=_flag(header), delimiter=delimiter, clock=clock)
    resolve = _resolver(t.columns)
    pred = compile_where(where, resolve, lambda row, k: row[k])
    rows = t.rows
    if pred is not None:
        kept = []
        for i, r in enumerate(rows):
            if i % 64 == 0:
                clock.check()
            if pred(r):
                kept.append(r)
        rows = kept
    matched = len(rows)
    gcols = [resolve(c) for c in _str_list(group_by, "group_by", 5)]
    aggs = _aggs(aggregates, resolve)
    if gcols or aggs:
        if not aggs:
            aggs = [("count", None, "count")]
        groups: dict[tuple, list[list]] = {}
        for i, r in enumerate(rows):
            if i % 64 == 0:
                clock.check()
            key = tuple(_group_key(r[c]) for c in gcols)
            g = groups.get(key)
            if g is None:
                if len(groups) >= MAX_GROUPS:
                    raise DataError(f"more than {MAX_GROUPS} groups: group by a column with fewer distinct values")
                g = groups[key] = []
            g.append(r)
        out_cols = [t.columns[c] for c in gcols] + [a[2] for a in aggs]
        out_rows = []
        for key, grp in groups.items():
            clock.check()
            out_rows.append([grp[0][c] for c in gcols]
                            + [len(grp) if (fn == "count" and c is None) else _agg(fn, [r[c] for r in grp])
                               for fn, c, _ in aggs])
        if not gcols:
            out_rows = out_rows or [[0 if fn == "count" else None for fn, _c, _a in aggs]]
        else:
            out_rows.sort(key=lambda r: [_sort_key(r[i]) for i in range(len(gcols))])
        cols, rows = _dedupe_headers(out_cols), out_rows
    else:
        cols = t.columns
    rows = _order_rows(rows, cols, order_by, clock)
    sel = [_resolver(cols)(c) for c in _str_list(select, "select", 50)] if not (gcols or aggs) else None
    sel = sel or list(range(len(cols)))
    total = len(rows)
    page = rows[offset:offset + limit]
    disp = Display()
    out_rows = [[disp.val(r[i], f"row {offset + n + 1}, column {cols[i][:40]}") for i in sel]
                for n, r in enumerate(page)]
    out = {"ok": True, "file": p.name, "columns": [disp.text(cols[i]) for i in sel], "rows": out_rows,
           "matched_rows": matched, "result_rows": total, "returned_rows": len(out_rows),
           "rows_scanned": len(t.rows), "complete": t.complete, "notes": t.notes,
           "available_columns": [disp.text(c) for c in t.columns[:100]]}
    out.update(disp.report())
    out["summary"] = (f"{len(out_rows)} of {total} result row(s) from {p.name}"
                      + ("" if t.complete else f"; WARNING: only the first {len(t.rows)} rows of the file were read, "
                                               "so counts and aggregates cover a part of it")
                      + (f"; {disp.flagged} cell(s) look like formulas and are shown as text" if disp.flagged else ""))
    return _mark(p, _cap_result(out))


def _group_key(v):
    f = _num(v)
    if f is not None:
        return ("n", f)
    return ("s", "" if v is None else str(v).casefold())


def _aggs(aggregates, resolve) -> list:
    if aggregates in (None, "", []):
        return []
    if not isinstance(aggregates, list) or len(aggregates) > 10:
        raise DataError("aggregates must be a list of at most 10 items like {fn, col, as}")
    out = []
    for a in aggregates:
        if isinstance(a, str):                     # "sum(price)" or "count"
            if len(a) > 200:
                raise DataError("aggregate text is too long")
            m = re.fullmatch(r"\s*(\w+)\s*(?:\(\s*(\*|[^()]{1,100}?)\s*\))?\s*", a.strip())
            if not m:
                raise DataError(f"bad aggregate {a[:40]!r}")
            a = {"fn": m.group(1), "col": None if m.group(2) in (None, "*") else m.group(2)}
        if not isinstance(a, dict):
            raise DataError("each aggregate must be an object like {fn, col, as}")
        fn = str(a.get("fn", "")).lower()
        if fn not in AGG_FNS:
            raise DataError(f"aggregate fn must be one of {AGG_FNS}")
        col = a.get("col", a.get("column"))
        if col is None and fn != "count":
            raise DataError(f"aggregate {fn} needs a col")
        idx = resolve(col) if col is not None else None
        alias = str(a.get("as") or (f"{fn}_{col}" if col else fn))[:60]
        out.append((fn, idx, alias))
    return out


def _order_rows(rows, cols, order_by, clock):
    specs = _str_list(order_by, "order_by", 5)
    if not specs:
        return rows
    resolve = _resolver(cols)
    keys = []
    for s in specs:
        desc = False
        if isinstance(s, dict):
            name, desc = s.get("col", s.get("column")), str(s.get("dir", s.get("order", "asc"))).lower() == "desc"
        else:
            name = str(s).strip()
            low = name.lower()
            if low.endswith(" desc") or low.endswith(" asc"):
                desc, name = low.endswith(" desc"), name[:-5 if low.endswith(" desc") else -4].strip()
            elif name.startswith("-") and name not in cols and name[1:] in cols:
                desc, name = True, name[1:]
        keys.append((resolve(name), desc))
    clock.check()
    out = list(rows)
    for idx, desc in reversed(keys):             # stable multi-key sort; nulls last in both directions
        nonnull = [r for r in out if r[idx] is not None]
        nulls = [r for r in out if r[idx] is None]
        nonnull.sort(key=lambda r: _sort_key(r[idx]), reverse=desc)
        out = nonnull + nulls
    return out


def _int(v, what, lo, hi, default):
    if v in (None, ""):
        return default
    if isinstance(v, bool) or not isinstance(v, (int, float, str)):
        raise DataError(f"{what} must be a whole number")
    try:
        n = int(float(v))
    except (ValueError, OverflowError):
        raise DataError(f"{what} must be a whole number") from None
    if n < lo or n > hi:
        raise DataError(f"{what} must be between {lo} and {hi}")
    return n


def _flag(v, default: bool = True) -> bool:
    if isinstance(v, bool):
        return v
    if isinstance(v, str):
        return v.strip().lower() not in ("false", "0", "no", "off")
    return default if v is None else bool(v)


_SHRINK_STEPS = ((2000, 50), (500, 20), (120, 8), (40, 4), (12, 2))   # (chars per string, items per container)
_MAX_FIT_ROUNDS = 80


def _shrink(v, scap: int, ccap: int):
    """Copy of ``v`` with every string cut to ``scap`` chars and every list/dict to ``ccap`` entries (marked)."""
    if isinstance(v, str):
        return v if len(v) <= scap else v[:scap] + "...[truncated]"
    if isinstance(v, list):
        out = [_shrink(x, scap, ccap) for x in v[:ccap]]
        if len(v) > ccap:
            out.append(f"... {len(v) - ccap} more items")
        return out
    if isinstance(v, dict):
        items = list(v.items())
        out = {k: _shrink(x, scap, ccap) for k, x in items[:ccap]}
        if len(items) > ccap:
            out["..."] = f"{len(items) - ccap} more keys"
        return out
    return v


def _fit_list(out: dict, key: str, mark) -> None:
    """Make ``json.dumps(out)`` fit MAX_RESULT_CHARS by shrinking ``out[key]``.

    Halves the list while it has several entries; once one entry is left (the old code looped forever here) its
    text and containers are truncated step by step, and as a last resort the entry is replaced by a marker.
    Every round strictly shrinks the list or the step index, and the number of rounds is bounded."""
    items = out.get(key)
    if not isinstance(items, list):
        return

    def size() -> int:
        return len(json.dumps(out, default=str))

    step = 0
    for _ in range(_MAX_FIT_ROUNDS):
        if size() <= MAX_RESULT_CHARS or not items:
            break
        before = (len(items), step)
        if len(items) > 1:
            del items[len(items) // 2:]
        elif step < len(_SHRINK_STEPS):
            scap, ccap = _SHRINK_STEPS[step]
            step += 1
            items[0] = _shrink(items[0], scap, ccap)
        else:
            items[0] = "[entry too large to show; narrow the query]"
            step = len(_SHRINK_STEPS) + 1
        mark(len(items))
        assert (len(items), step) != before          # progress guarantee
    if size() > MAX_RESULT_CHARS and items:           # still over after the bounded rounds: drop what is left
        del items[:]
        mark(0)


def _cap_result(out: dict) -> dict:
    """Keep the serialised result within MAX_RESULT_CHARS (drops rows, then truncates an oversized single row)."""
    def mark(n: int) -> None:
        out["returned_rows"] = n
        out["truncated_for_size"] = True

    _fit_list(out, "rows", mark)
    return out


# ---- xlsx_read ------------------------------------------------------------------------------------------------------
def _parse_range(r: str) -> tuple[int, int, int, int]:
    m = re.fullmatch(r"\s*([A-Za-z]{1,3})(\d{1,7})(?::([A-Za-z]{1,3})(\d{1,7}))?\s*", r or "")
    if not m:
        raise DataError("range must look like A1:D20 (or a single cell like B3)")
    c1, r1 = _col_index(m.group(1)), int(m.group(2))
    c2, r2 = (_col_index(m.group(3)), int(m.group(4))) if m.group(3) else (c1, r1)
    if min(r1, r2, c1, c2) < 1 or max(c1, c2) > 16384 or max(r1, r2) > 1_048_576:
        raise DataError("range is outside the worksheet limits")
    return min(r1, r2), min(c1, c2), max(r1, r2), max(c1, c2)


def xlsx_read(path, sheet=None, rng=None, headers=False, max_rows=50, max_cols=26,
              include_formulas=True) -> dict:
    p = _resolve(path, XLSX_EXTS)
    wb = Workbook(p)
    s = wb.pick(sheet)
    disp = Display()
    if rng not in (None, ""):
        r1, c1, r2, c2 = _parse_range(str(rng))
        r2 = min(r2, r1 + 100_000)
    else:
        r1, c1 = 1, 1
        r2 = r1 + _int(max_rows, "max_rows", 1, 1000, 50) - 1
        c2 = c1 + _int(max_cols, "max_cols", 1, MAX_COLS, 26) - 1
    if (r2 - r1 + 1) * (c2 - c1 + 1) > MAX_READ_CELLS:
        # shrink rows to stay inside the output budget; tell the caller
        r2 = r1 + max(1, MAX_READ_CELLS // (c2 - c1 + 1)) - 1
        shrunk = True
    else:
        shrunk = False
    sd = wb.read(s, min_row=r1, max_row=r2, min_col=c1, max_col=c2, max_cells=MAX_READ_CELLS * 4)
    rows = []
    last = max(sd.cells) if sd.cells else r1
    for r in range(r1, min(r2, last) + 1):
        row = sd.cells.get(r, {})
        rows.append([disp.val(row.get(c), f"{_col_letters(c)}{r}") for c in range(c1, c2 + 1)])
    # trim trailing empty columns / rows in the window
    while rows and all(v is None for v in rows[-1]):
        rows.pop()
    width = max((max((i for i, v in enumerate(r) if v is not None), default=-1) + 1 for r in rows), default=0)
    rows = [r[:width] for r in rows]
    hdr = None
    if _flag(headers, False) and rows:
        hdr, rows = rows[0], rows[1:]
    fm = {}
    if _flag(include_formulas):
        for ref, f in sd.formulas.items():
            m = _REF.match(ref)
            if m and r1 <= int(m.group(2)) <= r2 and c1 <= _col_index(m.group(1)) <= c2 and len(fm) < 200:
                fm[ref] = disp.text(f).lstrip("'")
    out = {"ok": True, "file": p.name, "sheet": disp.text(s.name),
           "sheets": [{"name": disp.text(x.name), "hidden": x.hidden} for x in wb.sheets],
           "dimension": wb.dimension(s), "range": f"{_col_letters(c1)}{r1}:{_col_letters(c2)}{r2}",
           "first_row": r1, "first_col": _col_letters(c1), "header": hdr, "rows": rows,
           "formulas": fm, "formulas_note": "formulas are shown as text and never evaluated; cells hold the value "
                                            "cached in the file (dates appear as Excel serial numbers)",
           "complete": sd.complete and not shrunk, "notes": sd.notes + (["range was shortened to fit the output limit"]
                                                                        if shrunk else [])}
    out.update(disp.report())
    out["summary"] = (f"{len(rows)} row(s) from sheet {s.name!r} of {p.name}"
                      + ("" if out["complete"] else "; the read was cut at a size limit")
                      + (f"; {disp.flagged} text cell(s) look like formulas and are shown as text" if disp.flagged
                         else ""))
    return _mark(p, _cap_result(out))


# ---- stats_describe -------------------------------------------------------------------------------------------------
def stats_describe(path, column, sheet=None, header=True, where=None, quantiles=None, delimiter=None) -> dict:
    p = _resolve(path, tuple(TABLE_EXTS) + XLSX_EXTS)
    clock = _Clock()
    t = load_table(p, sheet=sheet, header=_flag(header), delimiter=delimiter, clock=clock)
    resolve = _resolver(t.columns)
    idx = resolve(column)
    pred = compile_where(where, resolve, lambda row, k: row[k])
    rows = [r for i, r in enumerate(t.rows) if (i % 64 or (clock.check() or True)) and (pred is None or pred(r))]
    qs = [0.25, 0.5, 0.75] if quantiles in (None, "", []) else quantiles
    if isinstance(qs, str):
        qs = [x for x in qs.split(",") if x.strip()]
    if not isinstance(qs, list) or len(qs) > 9:
        raise DataError("quantiles must be a list of at most 9 numbers between 0 and 1")
    try:
        qs = [float(q) for q in qs]
    except (ValueError, TypeError):
        raise DataError("quantiles must be numbers between 0 and 1") from None
    if any(not math.isfinite(q) or q < 0 or q > 1 for q in qs):
        raise DataError("quantiles must be numbers between 0 and 1")
    vals = [r[idx] for r in rows]
    nonnull = [v for v in vals if v is not None]
    nums = sorted(x for x in (_num(v) for v in nonnull) if x is not None)
    disp = Display()
    out: dict = {"ok": True, "file": p.name, "column": disp.text(t.columns[idx]), "rows_considered": len(rows),
                 "count": len(nonnull), "missing": len(vals) - len(nonnull), "numeric_count": len(nums),
                 "non_numeric_count": len(nonnull) - len(nums), "complete": t.complete, "notes": t.notes}
    if nums:
        try:
            n = len(nums)
            mean = math.fsum(nums) / n
            var = math.fsum((x - mean) ** 2 for x in nums) / (n - 1) if n > 1 else None
            varp = math.fsum((x - mean) ** 2 for x in nums) / n
            out.update({"sum": math.fsum(nums), "mean": mean, "min": nums[0], "max": nums[-1],
                        "median": _quantile(nums, 0.5),
                        "std": math.sqrt(var) if var is not None else None, "std_population": math.sqrt(varp),
                        "quantiles": {f"{q:g}": _quantile(nums, q) for q in qs}})
        except (OverflowError, ValueError):
            raise DataError("the values are too large to compute statistics on") from None
        out = {k: disp.val(v) if isinstance(v, float) else v for k, v in out.items()}
        out["quantiles"] = {k: disp.val(v) for k, v in out["quantiles"].items()}
    if len(nums) < len(nonnull):
        texts: dict[str, int] = {}
        for v in nonnull:
            if _num(v) is None:
                k = str(v)[:100]
                texts[k] = texts.get(k, 0) + 1
        top = sorted(texts.items(), key=lambda kv: (-kv[1], kv[0]))[:5]
        out["non_numeric_top"] = [{"value": disp.text(k, f"value {k[:20]}"), "count": c} for k, c in top]
        out["distinct_non_numeric"] = len(texts)
    out.update(disp.report())
    out["summary"] = (f"{len(nums)} numeric value(s) of {len(rows)} row(s) in column {out['column']!r}"
                      + ("" if t.complete else "; WARNING: only part of the file was read")
                      + ("; no numeric values, only text" if not nums else ""))
    return _mark(p, out)


def _quantile(sorted_vals: list[float], q: float) -> float:
    if len(sorted_vals) == 1:
        return sorted_vals[0]
    pos = q * (len(sorted_vals) - 1)
    lo = math.floor(pos)
    hi = min(lo + 1, len(sorted_vals) - 1)
    return sorted_vals[lo] + (sorted_vals[hi] - sorted_vals[lo]) * (pos - lo)


# ---- json_query -----------------------------------------------------------------------------------------------------
def _load_json(p: Path):
    text, _enc = _decode(_read_bytes(p, MAX_JSON_BYTES))
    text = text.lstrip("﻿")

    def bad_const(name):
        return name          # NaN / Infinity / -Infinity stay as their text
    try:
        if p.suffix.lower() in (".jsonl", ".ndjson"):
            docs = []
            for i, line in enumerate(text.splitlines()):
                if i >= 100_000:
                    break
                if line.strip():
                    docs.append(json.loads(line, parse_constant=bad_const))
            data = docs
        else:
            data = json.loads(text, parse_constant=bad_const)
    except RecursionError:
        raise DataError(f"the JSON is nested too deeply (limit {MAX_JSON_DEPTH} levels)") from None
    except json.JSONDecodeError as e:
        raise DataError(f"not valid JSON ({e.msg} at line {e.lineno} column {e.colno})") from None
    except ValueError as e:
        raise DataError(f"not valid JSON ({str(e)[:80]})") from None
    stack = [(data, 1)]
    while stack:
        node, d = stack.pop()
        if d > MAX_JSON_DEPTH:
            raise DataError(f"the JSON is nested too deeply (limit {MAX_JSON_DEPTH} levels)")
        if isinstance(node, dict):
            stack.extend((v, d + 1) for v in node.values() if isinstance(v, (dict, list)))
        elif isinstance(node, list):
            stack.extend((v, d + 1) for v in node if isinstance(v, (dict, list)))
    return data


def _split_path(q: str) -> list[tuple]:
    """JSONPath-like subset -> segments. ('key',name) ('idx',n) ('slice',a,b) ('wild',) ('desc',) ('filter',expr)."""
    if not isinstance(q, str) or not q.strip():
        raise DataError("query is required, for example $.items[*].name")
    q = q.strip()
    if len(q) > MAX_EXPR_CHARS:
        raise DataError("query is too long")
    i = 1 if q.startswith("$") else 0
    segs: list[tuple] = []
    n = len(q)
    while i < n:
        if len(segs) > MAX_JSON_SEGMENTS:
            raise DataError("query has too many segments")
        if q.startswith("..", i):
            segs.append(("desc",))
            i += 2
            if i < n and q[i] not in "[*":
                m = re.match(r"[^.\[\s]+", q[i:])
                if not m:
                    raise DataError("bad query after ..")
                segs.append(("key", m.group()))
                i += m.end()
            continue
        if q[i] == ".":
            i += 1
            if i < n and q[i] == "*":
                segs.append(("wild",))
                i += 1
                continue
            m = re.match(r"[^.\[\s]+", q[i:])
            if not m:
                raise DataError("bad query: expected a name after '.'")
            segs.append(("key", m.group()))
            i += m.end()
            continue
        if q[i] == "[":
            j, depth, quote = i + 1, 1, None
            while j < n and depth:
                ch = q[j]
                if quote:
                    if ch == "\\":
                        j += 1
                    elif ch == quote:
                        quote = None
                elif ch in "'\"":
                    quote = ch
                elif ch == "[":
                    depth += 1
                elif ch == "]":
                    depth -= 1
                j += 1
            if depth:
                raise DataError("bad query: missing ]")
            inner = q[i + 1:j - 1].strip()
            i = j
            if inner == "*":
                segs.append(("wild",))
            elif re.fullmatch(r"-?\d{1,9}", inner):
                segs.append(("idx", int(inner)))
            elif re.fullmatch(r"-?\d{0,9}:-?\d{0,9}", inner):
                a, b = inner.split(":")
                segs.append(("slice", int(a) if a else None, int(b) if b else None))
            elif inner.startswith("?"):
                expr = inner[1:].strip()
                if expr.startswith("(") and expr.endswith(")"):
                    expr = expr[1:-1]
                compile_where(expr, lambda name: name, lambda row, k: None)   # validate now
                segs.append(("filter", expr))
            elif len(inner) >= 2 and inner[0] in "'\"" and inner[-1] == inner[0]:
                segs.append(("key", re.sub(r"\\(.)", r"\1", inner[1:-1])))
            else:
                raise DataError(f"bad query: unsupported bracket expression [{inner[:30]}]")
            continue
        raise DataError(f"bad query near {q[i:i + 15]!r}")
    return segs


def _json_get(node, key: str):
    cur = node
    for part in key.split("."):
        if isinstance(cur, dict) and part in cur:
            cur = cur[part]
        else:
            return None
    return cur if not isinstance(cur, (dict, list)) else None


def json_query(path, query, limit=50) -> dict:
    p = _resolve(path, JSON_EXTS)
    clock = _Clock()
    limit = _int(limit, "limit", 1, MAX_JSON_MATCHES, 50)
    segs = _split_path(query)
    data = _load_json(p)
    frontier = [data]
    visits = 0
    cut = False

    def tick():
        nonlocal visits
        visits += 1
        if visits > MAX_JSON_VISITS:
            raise DataError("the query visited too many nodes; make it more specific")
        if visits % 2000 == 0:
            clock.check()
    for seg in segs:
        nxt: list = []
        kind = seg[0]
        if kind == "desc":
            stack = list(frontier)
            while stack:
                node = stack.pop()
                tick()
                nxt.append(node)
                if isinstance(node, dict):
                    stack.extend(reversed([v for v in node.values() if isinstance(v, (dict, list))]))
                elif isinstance(node, list):
                    stack.extend(reversed([v for v in node if isinstance(v, (dict, list))]))
            frontier = nxt
            continue
        for node in frontier:
            tick()
            if kind == "key":
                if isinstance(node, dict) and seg[1] in node:
                    nxt.append(node[seg[1]])
            elif kind == "idx":
                if isinstance(node, list) and -len(node) <= seg[1] < len(node):
                    nxt.append(node[seg[1]])
            elif kind == "slice":
                if isinstance(node, list):
                    nxt.extend(node[seg[1]:seg[2]])
            elif kind == "wild":
                if isinstance(node, dict):
                    nxt.extend(node.values())
                elif isinstance(node, list):
                    nxt.extend(node)
            elif kind == "filter":
                pred = compile_where(seg[1], lambda name: name, _json_get)
                items = node if isinstance(node, list) else (list(node.values()) if isinstance(node, dict) else [])
                for it in items:
                    tick()
                    if isinstance(it, dict) and pred(it):
                        nxt.append(it)
            if len(nxt) > MAX_JSON_VISITS:
                raise DataError("the query produced too many intermediate results; make it more specific")
        frontier = nxt
    total = len(frontier)
    if total > limit:
        frontier, cut = frontier[:limit], True
    disp = Display()
    results = [_show(v, disp, 0) for v in frontier]
    out = {"ok": True, "file": p.name, "query": disp.text(query), "match_count": total, "returned": len(results),
           "results": results, "complete": not cut, "type_of_root": type(data).__name__}
    out.update(disp.report())
    def mark(n: int) -> None:
        out["returned"], out["complete"], out["truncated_for_size"] = n, False, True

    _fit_list(out, "results", mark)
    out["summary"] = (f"{total} match(es) in {p.name}" + (f"; showing the first {len(results)}"
                                                            if len(results) < total else "")
                      + (f"; {disp.flagged} text value(s) look like formulas and are shown as text"
                         if disp.flagged else ""))
    return _mark(p, out)


MAX_SHOW_NODES = 20_000


def _show(v, disp: Display, depth: int):
    disp.nodes = getattr(disp, "nodes", 0) + 1
    if disp.nodes > MAX_SHOW_NODES:
        return "<omitted: result too large>" if disp.nodes == MAX_SHOW_NODES + 1 else None
    if isinstance(v, dict):
        if depth >= 5:
            return f"<object with {len(v)} keys>"
        items = list(v.items())[:50]
        out = {disp.text(str(k))[:100]: _show(x, disp, depth + 1) for k, x in items}
        if len(v) > 50:
            out["..."] = f"{len(v) - 50} more keys"
        return out
    if isinstance(v, list):
        if depth >= 5:
            return f"<array with {len(v)} items>"
        out = [_show(x, disp, depth + 1) for x in v[:50]]
        if len(v) > 50:
            out.append(f"... {len(v) - 50} more items")
        return out
    return disp.val(v, "json value")


# ---- tool surface ---------------------------------------------------------------------------------------------------
_WHERE_HELP = ("Filter: a string like \"age > 30 and city = 'Oslo'\" or \"name contains 'smith' or not (qty is null)\" "
               "(operators = != < <= > >= contains startswith endswith in (..) is null / is not null; strings in "
               "single quotes; column names bare or [in brackets]), or a list of {col, op, value} objects "
               "(AND-ed; {any:[...]} for OR). Nothing is evaluated as code.")

TOOL_DEFINITIONS = [
    {"type": "function", "function": {
        "name": "xlsx_read",
        "description": "Read cells from an Excel workbook (.xlsx/.xlsm) inside the file sandbox: lists the sheets and "
                       "returns a window of cells. Read-only: formulas are shown as text and never evaluated (the "
                       "cached value is shown); dates appear as serial numbers. Text starting with = + - @ is shown as "
                       "text and flagged. For filtering/aggregating a whole sheet use table_query instead.",
        "parameters": {"type": "object", "properties": {
            "path": {"type": "string", "description": "Workbook path (relative to the file root)."},
            "sheet": {"type": "string", "description": "Sheet name or 1-based number (default: first visible)."},
            "range": {"type": "string", "description": "A1-style range such as B2:F40 or a single cell."},
            "headers": {"type": "boolean", "description": "Treat the first row of the window as column headers."},
            "max_rows": {"type": "integer", "description": "Rows when no range is given (default 50, max 1000)."},
            "max_cols": {"type": "integer", "description": "Columns when no range is given (default 26)."},
            "include_formulas": {"type": "boolean", "description": "Also list the formula text of cells (default true)."}},
            "required": ["path"]}}},
    {"type": "function", "function": {
        "name": "table_query",
        "description": "Query a CSV/TSV/XLSX table: select columns, filter, sort, and group with aggregates "
                       "(count, count_distinct, sum, avg, min, max, median). Read-only and safe: a small filter "
                       "grammar, no code or SQL runs. Row, size and time limits apply; the result says when it covers "
                       "only part of the file. " + _WHERE_HELP,
        "parameters": {"type": "object", "properties": {
            "path": {"type": "string", "description": "CSV, TSV or XLSX file path."},
            "sheet": {"type": "string", "description": "Sheet name or number (XLSX only)."},
            "header": {"type": "boolean", "description": "First row holds column names (default true)."},
            "select": {"type": "array", "items": {"type": "string"}, "description": "Columns to return."},
            "where": {"type": "string", "description": "Filter expression (see tool description)."},
            "order_by": {"type": "array", "items": {"type": "string"},
                         "description": "Columns, e.g. ['city', 'age desc'] (applies after grouping)."},
            "group_by": {"type": "array", "items": {"type": "string"}, "description": "Columns to group by."},
            "aggregates": {"type": "array", "items": {"type": "object"},
                           "description": "e.g. [{\"fn\":\"sum\",\"col\":\"price\",\"as\":\"total\"},{\"fn\":\"count\"}]"},
            "limit": {"type": "integer", "description": "Rows to return (default 50, max 200)."},
            "offset": {"type": "integer", "description": "Rows to skip."},
            "delimiter": {"type": "string", "description": "One of , ; tab | (default by extension)."}},
            "required": ["path"]}}},
    {"type": "function", "function": {
        "name": "json_query",
        "description": "Query a JSON (or JSON Lines) file with a safe JSONPath-like subset: $.a.b, ['key'], [0], [-1], "
                       "[*], .*, [0:5], ..name (recursive) and [?(@.price > 10 and @.tag = 'x')] filters. Read-only; "
                       "depth, size and match limits apply.",
        "parameters": {"type": "object", "properties": {
            "path": {"type": "string", "description": "JSON file path."},
            "query": {"type": "string", "description": "e.g. $.items[?(@.qty > 2)].name"},
            "limit": {"type": "integer", "description": "Max matches returned (default 50, max 200)."}},
            "required": ["path", "query"]}}},
    {"type": "function", "function": {
        "name": "stats_describe",
        "description": "Descriptive statistics of one column of a CSV/TSV/XLSX table: count, missing, sum, mean, "
                       "median, min, max, standard deviation and quantiles (text columns get their top values). "
                       "Read-only. Optional filter: " + _WHERE_HELP,
        "parameters": {"type": "object", "properties": {
            "path": {"type": "string", "description": "CSV, TSV or XLSX file path."},
            "column": {"type": "string", "description": "Column name."},
            "sheet": {"type": "string", "description": "Sheet name or number (XLSX only)."},
            "header": {"type": "boolean", "description": "First row holds column names (default true)."},
            "where": {"type": "string", "description": "Optional filter expression."},
            "quantiles": {"type": "array", "items": {"type": "number"}, "description": "Default [0.25, 0.5, 0.75]."},
            "delimiter": {"type": "string", "description": "One of , ; tab | (default by extension)."}},
            "required": ["path", "column"]}}},
]
DATA_TOOL_NAMES = frozenset(d["function"]["name"] for d in TOOL_DEFINITIONS)

for _n in sorted(DATA_TOOL_NAMES):
    policy_decl.declare(_n, policy_decl.ToolPolicy(
        policy="read_only", egress="local", domain="observe",
        runs_on="hub machine (inside the file sandbox)", result_taint="file"))


def _run_sync(name: str, a: dict) -> dict:
    try:
        if name == "xlsx_read":
            return xlsx_read(a.get("path"), a.get("sheet"), a.get("range"), a.get("headers", False),
                             a.get("max_rows"), a.get("max_cols"), a.get("include_formulas", True))
        if name == "table_query":
            return table_query(a.get("path"), a.get("sheet"), a.get("header", True), a.get("select"), a.get("where"),
                               a.get("order_by"), a.get("group_by"), a.get("aggregates"), a.get("limit"),
                               a.get("offset"), a.get("delimiter"))
        if name == "json_query":
            return json_query(a.get("path"), a.get("query"), a.get("limit"))
        if name == "stats_describe":
            return stats_describe(a.get("path"), a.get("column"), a.get("sheet"), a.get("header", True), a.get("where"),
                                  a.get("quantiles"), a.get("delimiter"))
        return {"ok": False, "error": f"unknown data tool {name}"}
    except DataError as e:
        return {"ok": False, "error": str(e)}
    except (MemoryError, RecursionError):
        return {"ok": False, "error": "the file or query is too large or too deeply nested for this tool"}
    except (zipfile.BadZipFile, ET.ParseError, OSError, ValueError, KeyError, IndexError, TypeError) as e:
        return {"ok": False, "error": f"could not read the data ({type(e).__name__}); the file may be corrupt"}


async def run(name: str, args: dict, origin_device_id: str | None = None) -> dict:
    a = args if isinstance(args, dict) else {}
    try:
        return await asyncio.wait_for(asyncio.to_thread(_run_sync, name, a), TOOL_TIMEOUT_S)
    except asyncio.TimeoutError:
        return {"ok": False, "error": "the data query took too long and was abandoned"}
