"""Plain-text extraction from office/PDF files, stdlib-first and best effort.

.docx/.pptx/.xlsx are zip+XML, so they need no third-party library. .pdf uses
``pypdf`` when installed and otherwise reports that it cannot be read (never a
silent empty string: callers must be able to say "not searched").
"""
from __future__ import annotations

import os
import re
import time
import zipfile
from xml.etree import ElementTree as ET

OFFICE_EXTS = frozenset({".docx", ".pptx", ".xlsx"})
DOC_EXTS = OFFICE_EXTS | {".pdf"}
MAX_ZIP_ENTRY = 8 * 1024 * 1024        # bytes read from any single part
MAX_DECOMPRESSED = 20 * 1024 * 1024    # total decompressed bytes across ALL parts
MAX_PARTS = 500                        # parts processed per document
MAX_RATIO = 100                        # compression ratio treated as a zip bomb
RATIO_MIN_SIZE = 256 * 1024            # (tiny parts compress absurdly well legitimately)
MAX_SOURCE_BYTES = 25 * 1024 * 1024    # refuse source files bigger than this
MAX_SECONDS = 10.0
MAX_TEXT_CHARS = 2_000_000
# Strict mode (attachments, TL-02 L3): a hostile 8 MB part of nested elements costs ~50x in parser memory, so an XML part
# over 2 MB decompressed, or compressing better than 20:1 once it is over 32 KB, is refused before it is parsed.
STRICT_PART_BYTES = 2 * 1024 * 1024
STRICT_RATIO = 20
STRICT_RATIO_MIN = 32 * 1024
HIDDEN = "[hidden] "
try:    # defusedxml is preferred when it is installed; otherwise DTD/entities are refused by the byte check below
    from defusedxml import ElementTree as _SAFE_ET  # type: ignore[import-not-found]
except ImportError:
    _SAFE_ET = None


class Unreadable(Exception):
    """The file could not be turned into text (reason is the message)."""


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


class _Budget:
    """Running totals across every part of one document (not per part)."""

    def __init__(self, strict: bool = False) -> None:
        self.strict = strict
        self.bytes = 0
        self.chars = 0
        self.parts = 0
        self.deadline = time.monotonic() + MAX_SECONDS

    def take_part(self, z: zipfile.ZipFile, name: str) -> bytes:
        self.parts += 1
        if self.parts > MAX_PARTS:
            raise Unreadable(f"too large: more than {MAX_PARTS} parts")
        if time.monotonic() > self.deadline:
            raise Unreadable(f"too large: extraction exceeded {MAX_SECONDS:g}s")
        info = z.getinfo(name)
        remaining = min(MAX_ZIP_ENTRY, MAX_DECOMPRESSED - self.bytes)
        ratio_min, max_ratio = RATIO_MIN_SIZE, MAX_RATIO
        if self.strict:
            remaining = min(remaining, STRICT_PART_BYTES)
            ratio_min, max_ratio = STRICT_RATIO_MIN, STRICT_RATIO
        if info.file_size > remaining:
            raise Unreadable("too large: document expands to more than "
                             f"{MAX_DECOMPRESSED // (1024 * 1024)} MB of XML")
        if info.file_size > ratio_min and info.compress_size and info.file_size / info.compress_size > max_ratio:
            raise Unreadable("refused: compression ratio is absurd (zip bomb)")
        with z.open(info) as f:
            data = f.read(remaining + 1)  # bounded: never the whole (possibly lying) entry
        if len(data) > remaining:
            raise Unreadable("too large: part is bigger than it declared")
        self.bytes += len(data)
        if data[:2] in (b"\xff\xfe", b"\xfe\xff") or b"\x00" in data[:4]:   # BOM-less UTF-16 hides DOCTYPE bytes
            raise Unreadable("part is not UTF-8 XML (refused)")
        if b"<!ENTITY" in data or b"<!DOCTYPE" in data:  # XXE / billion laughs: Office XML never needs these
            raise Unreadable("document contains DTD/entity declarations (refused)")
        return data

    def add_chars(self, text: str) -> str:
        self.chars += len(text)
        if self.chars > MAX_TEXT_CHARS:
            raise Unreadable(f"too large: more than {MAX_TEXT_CHARS} characters of text")
        return text


def _parse(data: bytes):
    """Parse one XML part. DTD/entity declarations were already refused by ``take_part``; defusedxml adds a second wall
    when it is installed. Raises Unreadable on malformed XML."""
    try:
        if _SAFE_ET is not None:
            return _SAFE_ET.fromstring(data, forbid_dtd=True)
        return ET.fromstring(data)
    except ET.ParseError as e:
        raise Unreadable(f"malformed XML ({e})") from e
    except Unreadable:
        raise
    except Exception as e:  # noqa: BLE001 - defusedxml's own refusal types (DTD / entity / external)
        raise Unreadable(f"unsafe XML refused ({type(e).__name__})") from e


_W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"


def _wattr(el, name: str) -> str:
    return (el.get(_W + name) or el.get(name) or "").lower()


def _run_hidden(run) -> bool:
    """A docx run that a reader of the page would not see: ``w:vanish`` or white text at 2 pt or smaller."""
    for rpr in run:
        if _local(rpr.tag) != "rPr":
            continue
        color = size = None
        for x in rpr:
            name = _local(x.tag)
            if name == "vanish" and _wattr(x, "val") not in ("0", "false", "off"):
                return True
            if name == "color":
                color = _wattr(x, "val")
            if name == "sz":
                try:
                    size = int(_wattr(x, "val") or 0)
                except ValueError:
                    size = None
        if color == "ffffff" and size is not None and 0 < size <= 4:
            return True
    return False


def _xml_text(data: bytes, para_tags: tuple[str, ...], text_tag: str, mark_hidden: bool = False, docx: bool = False) -> str:
    out: list[str] = []
    root = _parse(data)
    if mark_hidden and root.get("show") == "0":       # pptx hidden slide
        out.append("[hidden slide]")
    for para in root.iter():
        if _local(para.tag) not in para_tags:
            continue
        if docx and mark_hidden:
            line = "".join((HIDDEN if _run_hidden(r) else "") + "".join(t.text or "" for t in r.iter() if _local(t.tag) == text_tag)
                           for r in para.iter() if _local(r.tag) == "r")
        else:
            line = "".join(t.text or "" for t in para.iter() if _local(t.tag) == text_tag)
        if line.strip():
            out.append(line)
    return "\n".join(out)


def _natural(n: str) -> list:
    return [int(x) if x.isdigit() else x for x in re.split(r"(\d+)", n)]


def _parts(z: zipfile.ZipFile, pattern: str) -> list[str]:
    names = sorted((n for n in z.namelist() if re.fullmatch(pattern, n)), key=_natural)
    if len(names) > MAX_PARTS:
        raise Unreadable(f"too large: {len(names)} parts (limit {MAX_PARTS})")
    return names


def _docx(path: str, strict: bool = False, mark_hidden: bool = False) -> str:
    with zipfile.ZipFile(path) as z:
        names = _parts(z, r"word/(document|header\d*|footer\d*|footnotes)\.xml")
        if "word/document.xml" not in names:
            raise Unreadable("not a Word document")
        b = _Budget(strict)
        return "\n".join(b.add_chars(_xml_text(b.take_part(z, n), ("p",), "t", mark_hidden, docx=True)) for n in names)


def _pptx(path: str, strict: bool = False, mark_hidden: bool = False) -> str:
    with zipfile.ZipFile(path) as z:
        slides = _parts(z, r"ppt/(slides|notesSlides)/[^/]+\.xml")
        if not slides:
            raise Unreadable("no slides found")
        b = _Budget(strict)
        return "\n".join(b.add_chars(_xml_text(b.take_part(z, n), ("p",), "t", mark_hidden)) for n in slides)


def _hidden_sheet_files(z: zipfile.ZipFile, b: _Budget) -> set[str]:
    """Part names of worksheets whose workbook state is hidden / veryHidden (best effort; failures mark nothing)."""
    try:
        names = set(z.namelist())
        if "xl/workbook.xml" not in names or "xl/_rels/workbook.xml.rels" not in names:
            return set()
        wb = _parse(b.take_part(z, "xl/workbook.xml"))
        rels = _parse(b.take_part(z, "xl/_rels/workbook.xml.rels"))
        target = {r.get("Id"): (r.get("Target") or "") for r in rels.iter() if _local(r.tag) == "Relationship"}
        hidden: set[str] = set()
        for sh in wb.iter():
            if _local(sh.tag) == "sheet" and (sh.get("state") or "").lower() in ("hidden", "veryhidden"):
                rid = next((v for k, v in sh.attrib.items() if k.endswith("}id")), None)
                t = target.get(rid, "").lstrip("/")
                if t:
                    hidden.add(t if t.startswith("xl/") else "xl/" + t)
        return hidden
    except Unreadable:
        raise
    except Exception:  # noqa: BLE001 - the marking is a convenience; the text is still extracted
        return set()


def _col_index(ref: str) -> int:
    n = 0
    for ch in ref:
        if not ch.isalpha():
            break
        n = n * 26 + (ord(ch.upper()) - 64)
    return n


def _xlsx(path: str, strict: bool = False, mark_hidden: bool = False) -> str:
    with zipfile.ZipFile(path) as z:
        names = set(z.namelist())
        sheets = _parts(z, r"xl/worksheets/[^/]+\.xml")
        b = _Budget(strict)
        shared: list[str] = []
        if "xl/sharedStrings.xml" in names:
            root = _parse(b.take_part(z, "xl/sharedStrings.xml"))
            for si in root.iter():
                if _local(si.tag) == "si":
                    shared.append(b.add_chars("".join(
                        t.text or "" for t in si.iter() if _local(t.tag) == "t")))
        hidden_sheets = _hidden_sheet_files(z, b) if mark_hidden else set()
        lines: list[str] = []
        for n in sheets:
            root = _parse(b.take_part(z, n))
            sheet_hidden = n in hidden_sheets
            hidden_cols: set[int] = set()
            if mark_hidden:
                for col in root.iter():
                    if _local(col.tag) == "col" and (col.get("hidden") or "").lower() in ("1", "true"):
                        try:
                            lo, hi = int(col.get("min", 0)), min(int(col.get("max", 0)), 16384)
                        except ValueError:
                            continue
                        hidden_cols.update(range(lo, hi + 1))
            for row in root.iter():
                if _local(row.tag) != "row":
                    continue
                row_hidden = mark_hidden and (row.get("hidden") or "").lower() in ("1", "true")
                cells = []
                for c in row:
                    v = next((x for x in c if _local(x.tag) in ("v", "is")), None)
                    if v is None:
                        continue
                    txt = "".join(t.text or "" for t in v.iter() if _local(t.tag) in ("t", "v")) or (v.text or "")
                    if c.get("t") == "s" and txt.isdigit() and int(txt) < len(shared):
                        txt = shared[int(txt)]
                    if mark_hidden and hidden_cols and _col_index(c.get("r") or "") in hidden_cols:
                        txt = HIDDEN + txt
                    cells.append(txt)
                if cells:
                    prefix = ("[hidden sheet] " if sheet_hidden else "") + ("[hidden row] " if row_hidden else "")
                    lines.append(b.add_chars(prefix + "\t".join(cells)))
        return "\n".join(lines)


def _pdf(path: str, page_sep: str = "\n") -> str:
    try:
        from pypdf import PdfReader
    except ImportError as e:
        raise Unreadable("PDF text extraction needs the pypdf package: pip install pypdf") from e
    deadline = time.monotonic() + MAX_SECONDS
    try:
        reader = PdfReader(path)
        if reader.is_encrypted:
            raise Unreadable("PDF is encrypted")
        parts: list[str] = []
        total = 0
        for page in reader.pages:
            if time.monotonic() > deadline:
                raise Unreadable(f"too large: extraction exceeded {MAX_SECONDS:g}s")
            t = page.extract_text() or ""
            parts.append(t)
            total += len(t)
            if total > MAX_TEXT_CHARS:
                break
        return page_sep.join(parts)
    except Unreadable:
        raise
    except Exception as e:  # noqa: BLE001 - corrupt PDFs raise all sorts of things
        raise Unreadable(f"PDF could not be parsed ({type(e).__name__})") from e


def extract_text(path: str, *, strict: bool = False, mark_hidden: bool = False, page_sep: str = "\n") -> str:
    """Text of a .docx/.pptx/.xlsx/.pdf. Raises :class:`Unreadable` with the reason.

    ``strict`` applies the attachment limits (XML part <= 2 MB, ratio <= 20:1); ``mark_hidden`` prefixes hidden docx
    runs, hidden xlsx sheets/rows/columns and hidden pptx slides with a ``[hidden]`` marker."""
    ext = path.lower().rsplit(".", 1)[-1] if "." in path else ""
    try:
        if os.path.getsize(path) > MAX_SOURCE_BYTES:
            raise Unreadable(f"too large: file is over {MAX_SOURCE_BYTES // (1024 * 1024)} MB")
        if ext == "docx":
            text = _docx(path, strict, mark_hidden)
        elif ext == "pptx":
            text = _pptx(path, strict, mark_hidden)
        elif ext == "xlsx":
            text = _xlsx(path, strict, mark_hidden)
        elif ext == "pdf":
            text = _pdf(path, page_sep)    # page_sep="\f": callers that must cite page numbers split on it
        else:
            raise Unreadable(f"unsupported document type .{ext}")
    except zipfile.BadZipFile as e:
        raise Unreadable("not a valid Office file (corrupt or password-protected)") from e
    except (ET.ParseError, KeyError, OSError) as e:
        raise Unreadable(f"could not read ({type(e).__name__}: {e})") from e
    return text[:MAX_TEXT_CHARS]
