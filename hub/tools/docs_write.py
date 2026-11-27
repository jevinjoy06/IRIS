"""docs_write (docx / xlsx / md / txt) and pdf_text.

.docx and .xlsx are zip+XML, so they are written with the standard library only (no python-docx /
openpyxl needed; the files open in Word/Excel). Writes stay inside the file sandbox
(FILE_SYSTEM_ROOT), never overwrite, and the risk policy asks unless the target is in the scratch
folder. pdf_text extracts text from a PDF (needs ``pip install pypdf``) and marks it untrusted.
"""
from __future__ import annotations

import asyncio
import csv
import io
import json
import logging
import os
import re
import zipfile
from pathlib import Path
from xml.sax.saxutils import escape

from hub.tools import doc_text, file_system, fileops

log = logging.getLogger("iris.docs_write")

KINDS = ("docx", "xlsx", "md", "txt")
MAX_CONTENT_CHARS = 1_000_000
MAX_ROWS = 20_000
MAX_COLS = 200
PDF_PAGE_CHARS = 12_000
_BAD_XML = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f￾￿]")


def _x(text: object) -> str:
    return escape(_BAD_XML.sub("", str(text)))


# ------------------------------------------------------------------ docx
_CT_DOCX = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?><Types xmlns="http://schemas.openxmlformats.org/'
            'package/2006/content-types"><Default Extension="rels" ContentType="application/vnd.openxmlformats-'
            'package.relationships+xml"/><Default Extension="xml" ContentType="application/xml"/><Override '
            'PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.'
            'wordprocessingml.document.main+xml"/><Override PartName="/word/styles.xml" ContentType="application/vnd.'
            'openxmlformats-officedocument.wordprocessingml.styles+xml"/></Types>')
_DOC_RELS = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?><Relationships xmlns="http://schemas.openxmlformats.'
             'org/package/2006/relationships"><Relationship Id="rId1" Type="http://schemas.openxmlformats.org/'
             'officeDocument/2006/relationships/styles" Target="styles.xml"/></Relationships>')


def _heading_style(n: int, size: int) -> str:
    return (f'<w:style w:type="paragraph" w:styleId="Heading{n}"><w:name w:val="heading {n}"/><w:basedOn w:val="Normal"/>'
            f'<w:next w:val="Normal"/><w:qFormat/><w:pPr><w:keepNext/><w:spacing w:before="240" w:after="80"/>'
            f'<w:outlineLvl w:val="{n - 1}"/></w:pPr><w:rPr><w:b/><w:sz w:val="{size}"/></w:rPr></w:style>')


# Real Word heading styles (Heading1-3), so Word's navigation pane, doc_outline and doc_convert see the headings. Before,
# a '# Title' line was only a big bold run: no heading in any outline.
_STYLES = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?><w:styles xmlns:w="http://schemas.openxmlformats.org/'
           'wordprocessingml/2006/main"><w:style w:type="paragraph" w:default="1" w:styleId="Normal"><w:name w:val="Normal"/>'
           '<w:qFormat/></w:style>' + _heading_style(1, 40) + _heading_style(2, 32) + _heading_style(3, 28) + '</w:styles>')
_RELS = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?><Relationships xmlns="http://schemas.openxmlformats.'
         'org/package/2006/relationships"><Relationship Id="rId1" Type="http://schemas.openxmlformats.org/'
         'officeDocument/2006/relationships/officeDocument" Target="{target}"/></Relationships>')


def _para(line: str) -> str:
    m = re.match(r"^(#{1,3})\s+(.*)$", line)
    if m:
        return (f'<w:p><w:pPr><w:pStyle w:val="Heading{len(m.group(1))}"/></w:pPr><w:r><w:t xml:space="preserve">'
                f'{_x(m.group(2))}</w:t></w:r></w:p>')
    b = re.match(r"^\s*[-*]\s+(.*)$", line)
    if b:
        line = "• " + b.group(1)
    return f'<w:p><w:r><w:t xml:space="preserve">{_x(line)}</w:t></w:r></w:p>'


def build_docx(content: str) -> bytes:
    body = "".join(_para(ln) for ln in content.replace("\r\n", "\n").split("\n"))
    doc = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?><w:document xmlns:w="http://schemas.openxmlformats.'
           f'org/wordprocessingml/2006/main"><w:body>{body}</w:body></w:document>')
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("[Content_Types].xml", _CT_DOCX)
        z.writestr("_rels/.rels", _RELS.format(target="word/document.xml"))
        z.writestr("word/document.xml", doc)
        z.writestr("word/styles.xml", _STYLES)
        z.writestr("word/_rels/document.xml.rels", _DOC_RELS)
    return buf.getvalue()


# ------------------------------------------------------------------ xlsx
_CT_XLSX = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?><Types xmlns="http://schemas.openxmlformats.org/'
            'package/2006/content-types"><Default Extension="rels" ContentType="application/vnd.openxmlformats-'
            'package.relationships+xml"/><Default Extension="xml" ContentType="application/xml"/><Override '
            'PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.'
            'sheet.main+xml"/><Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.'
            'openxmlformats-officedocument.spreadsheetml.worksheet+xml"/></Types>')
_WB = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?><workbook xmlns="http://schemas.openxmlformats.org/'
       'spreadsheetml/2006/main" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
       '<sheets><sheet name="Sheet1" sheetId="1" r:id="rId1"/></sheets></workbook>')
_WB_RELS = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?><Relationships xmlns="http://schemas.openxmlformats.'
            'org/package/2006/relationships"><Relationship Id="rId1" Type="http://schemas.openxmlformats.org/'
            'officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/></Relationships>')


def parse_rows(content: str) -> list[list[str]]:
    """JSON array of arrays, or CSV/TSV text (one row per line)."""
    text = content.strip()
    if text.startswith("["):
        try:
            data = json.loads(text)
        except ValueError as e:
            raise fileops.OpError(f"content looks like JSON but is invalid: {e}") from None
        if not all(isinstance(r, (list, tuple)) for r in data):
            raise fileops.OpError("for a spreadsheet, JSON content must be a list of rows (lists)")
        return [[("" if c is None else c) for c in r] for r in data]
    delim = "\t" if "\t" in text.split("\n", 1)[0] else ","
    return [row for row in csv.reader(io.StringIO(text), delimiter=delim)]


def _col(n: int) -> str:
    s = ""
    n += 1
    while n:
        n, r = divmod(n - 1, 26)
        s = chr(65 + r) + s
    return s


def build_xlsx(content: str) -> bytes:
    rows = parse_rows(content)
    if not rows:
        raise fileops.OpError("spreadsheet content is empty")
    if len(rows) > MAX_ROWS or any(len(r) > MAX_COLS for r in rows):
        raise fileops.OpError(f"spreadsheet too large (max {MAX_ROWS} rows x {MAX_COLS} columns)")
    out = []
    for i, row in enumerate(rows, 1):
        cells = []
        for j, v in enumerate(row):
            ref = f"{_col(j)}{i}"
            if isinstance(v, bool):
                cells.append(f'<c r="{ref}" t="b"><v>{int(v)}</v></c>')
            elif isinstance(v, (int, float)):
                cells.append(f'<c r="{ref}"><v>{v}</v></c>')
            else:
                sv = str(v)
                if re.fullmatch(r"-?\d+(\.\d+)?", sv.strip()) and len(sv.strip()) < 16:
                    cells.append(f'<c r="{ref}"><v>{sv.strip()}</v></c>')
                elif sv != "":
                    cells.append(f'<c r="{ref}" t="inlineStr"><is><t xml:space="preserve">{_x(sv)}</t></is></c>')
        out.append(f'<row r="{i}">{"".join(cells)}</row>')
    sheet = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?><worksheet xmlns="http://schemas.openxmlformats.'
             f'org/spreadsheetml/2006/main"><sheetData>{"".join(out)}</sheetData></worksheet>')
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("[Content_Types].xml", _CT_XLSX)
        z.writestr("_rels/.rels", _RELS.format(target="xl/workbook.xml"))
        z.writestr("xl/workbook.xml", _WB)
        z.writestr("xl/_rels/workbook.xml.rels", _WB_RELS)
        z.writestr("xl/worksheets/sheet1.xml", sheet)
    return buf.getvalue()


# ------------------------------------------------------------------ tools
def docs_write(kind: object, path: object, content: object) -> dict:
    k = str(kind or "").strip().lower().lstrip(".")
    if k not in KINDS:
        return {"ok": False, "error": "kind must be one of: " + ", ".join(KINDS)}
    if not isinstance(content, str):
        return {"ok": False, "error": "content is required (text; for xlsx, rows as CSV or a JSON list of lists)"}
    if len(content) > MAX_CONTENT_CHARS:
        return {"ok": False, "error": f"content is too long (max {MAX_CONTENT_CHARS} characters)"}
    try:
        p = fileops.literal_path(path, "path", must_exist=False)
        if p.suffix.lower() != f".{k}":
            return {"ok": False, "error": f"path must end in .{k} for kind '{k}'"}
        if os.path.lexists(p):
            return {"ok": False, "error": f"{p} already exists; nothing was changed (choose another file name)"}
        data = (build_docx(content) if k == "docx" else build_xlsx(content) if k == "xlsx"
                else content.encode("utf-8"))
        p.parent.mkdir(parents=True, exist_ok=True)
        with open(p, "xb") as f:
            f.write(data)
    except fileops.OpError as e:
        return {"ok": False, "error": str(e)}
    except OSError as e:
        return {"ok": False, "error": f"could not write the file: {e}"}
    file_system.note_written(p)
    return {"ok": True, "path": str(p), "kind": k, "bytes_written": len(data)}


def pdf_text(path: object, start_page: object = None, max_chars: object = None) -> dict:
    try:
        p = fileops._resolve(path)
    except fileops.OpError as e:
        return {"ok": False, "error": str(e)}
    if p.suffix.lower() != ".pdf" or not p.is_file():
        return {"ok": False, "error": "path must be an existing .pdf file"}
    try:
        from pypdf import PdfReader
    except ImportError:
        return {"ok": False, "error": "PDF text extraction needs the pypdf package: pip install pypdf"}
    try:
        limit = max(500, min(int(max_chars or PDF_PAGE_CHARS), 100_000))
        first = max(1, int(start_page or 1))
    except (TypeError, ValueError):
        return {"ok": False, "error": "start_page and max_chars must be whole numbers"}
    if p.stat().st_size > doc_text.MAX_SOURCE_BYTES:
        return {"ok": False, "error": "PDF is too large to read here"}
    try:
        reader = PdfReader(str(p))
        if reader.is_encrypted:
            return {"ok": False, "error": "PDF is encrypted/password-protected"}
        total = len(reader.pages)
        if first > total:
            return {"ok": False, "error": f"the PDF has only {total} pages"}
        parts, size, last = [], 0, first - 1
        for i in range(first - 1, total):
            t = reader.pages[i].extract_text() or ""
            parts.append(f"--- page {i + 1} ---\n{t}")
            size += len(t)
            last = i + 1
            if size >= limit:
                break
    except Exception as e:  # noqa: BLE001 - corrupt PDFs raise all sorts of things
        return {"ok": False, "error": f"PDF could not be read ({type(e).__name__})"}
    text = "\n".join(parts)
    if not re.sub(r"--- page \d+ ---", "", text).strip():
        return {"ok": False, "error": "no text found: the PDF may be scanned images (no text layer)"}
    return file_system.mark_untrusted_file(
        {"ok": True, "path": str(p), "pages": total, "pages_returned": f"{first}-{last}",
         "text": text[:limit], "truncated": len(text) > limit or last < total}, "private")


TOOL_DEFINITIONS = [
    {"type": "function", "function": {
        "name": "docs_write",
        "description": "Create a Word (.docx), Excel (.xlsx), Markdown (.md) or plain-text (.txt) document. docx: lines "
                       "starting with '# ' are headings, '- ' bullets; xlsx: rows as CSV text or a JSON list of lists. "
                       "Never overwrites; asks the user first unless inside the scratch folder. Use for 'write me a "
                       "report/spreadsheet'. (For a quick plain note use file_write.)",
        "parameters": {"type": "object", "properties": {
            "kind": {"type": "string", "enum": list(KINDS)},
            "path": {"type": "string", "description": "Path relative to the home folder, ending in the kind's extension, e.g. 'Documents/report.docx'"},
            "content": {"type": "string", "description": "The document text (xlsx: CSV lines or a JSON list of rows)"}},
            "required": ["kind", "path", "content"]}}},
    {"type": "function", "function": {
        "name": "pdf_text",
        "description": "Extract the text of a PDF file ('what does this PDF say', 'summarize the PDF in Downloads'). "
                       "Returns page-marked text; use start_page to continue a long PDF.",
        "parameters": {"type": "object", "properties": {
            "path": {"type": "string", "description": "Path of the .pdf relative to the home folder"},
            "start_page": {"type": "integer", "description": "First page to read (default 1)"},
            "max_chars": {"type": "integer", "description": "Max characters to return (default 12000)"}},
            "required": ["path"]}}},
]


async def run(name: str, args: dict, origin_device_id: str | None = None) -> dict:
    a = args if isinstance(args, dict) else {}
    if name == "docs_write":
        return await asyncio.to_thread(docs_write, a.get("kind"), a.get("path"), a.get("content"))
    if name == "pdf_text":
        return await asyncio.to_thread(pdf_text, a.get("path"), a.get("start_page"), a.get("max_chars"))
    return {"ok": False, "error": f"unknown tool '{name}'"}
