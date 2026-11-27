"""Hardware file readers (W6-02): ``vcd_read``, ``vcd_plot``, ``vivado_report_read``, ``vivado_runs``, ``bitstream_info``,
``xdc_lookup``, ``kicad_report_read``, ``bom_check``.

Every tool READS an owner file the project already produced (a simulation dump, a Vivado report, a bitstream header,
the constraints file, a KiCad DRC report, a BOM). Nothing here launches a program (the VCD parser runs in a limited
child of IRIS's own interpreter), touches the network or edits a file. ``vcd_plot`` is the only writer: it draws a NEW
PNG/SVG through ``hub.artifacts.write_artifact`` (like ``chart_make``) and has no path argument for the output.

Common rules (tests in ``tests/test_tools_hw_read.py``):

* PATHS: file sandbox root (``file_system._safe_path``) + ``is_protected``; refused before any open: UNC and
  ``\\\\?\\`` / ``\\\\.\\`` device paths, drive-relative ``C:x``, alternate data streams, NUL / control characters.
  Symlink / junction / 8.3 aliases are compared by real path, so they cannot escape the root.
* BYTE CAP before any parse (``MAX_TEXT_BYTES`` 5 MB for reports, 1 MB for CSV, 25 MB for VCD), ROW CAP on output
  (``DEFAULT_ROWS`` 200), and the bounded ``_fit`` routine keeps the serialised result within ``MAX_RESULT_CHARS``.
* TEXT from the file (net names, design names, BOM cells, comments) is stripped of control / bidi / invisible
  characters, length-capped, secret-redacted, and the whole result is marked untrusted (``file`` taint) so the model
  reads it as data, never as instructions.
"""
from __future__ import annotations

import asyncio
import csv
import datetime as _dt
import hashlib
import io
import json
import os
import re
import struct
from pathlib import Path

from hub import artifacts, logs, text_safety
from hub.tools import chart_tools as ct
from hub.tools import file_system, policy_decl, vcd

MAX_TEXT_BYTES = 5 * 1024 * 1024
MAX_CSV_BYTES = 1 * 1024 * 1024
MAX_JSON_BYTES = 2 * 1024 * 1024
MAX_BIT_BYTES = 25 * 1024 * 1024
DEFAULT_ROWS = 200
MAX_ROWS = 200
MAX_RESULT_CHARS = 40_000
MAX_STR = 300
MAX_LINES = 200_000
MAX_RUN_DIRS = 100
TOOL_TIMEOUT_S = 60.0
_MAX_FIT_ROUNDS = 40
REPORT_EXTS = (".rpt", ".txt", ".log")


class HwError(Exception):
    """Expected failure; the message is shown to the model as-is."""


# ---- paths ----------------------------------------------------------------------------------------------------------
def _check_raw(path: object) -> str:
    if not isinstance(path, str) or not path.strip():
        raise HwError("path is required")
    s = path.strip()
    if any(ord(c) < 32 or ord(c) == 127 for c in s):
        raise HwError("path contains control characters")
    if s.startswith(("\\\\", "//")):
        raise HwError("network (UNC) and device paths (\\\\server, \\\\?\\, \\\\.\\) are not allowed; use a path inside "
                      "your file area")
    if re.match(r"^[A-Za-z]:(?![\\/])", s):
        raise HwError("drive-relative paths (C:name) are not allowed; give the full path")
    if ":" in re.sub(r"^[A-Za-z]:", "", s):
        raise HwError("alternate data streams (':' after the drive) are not allowed in paths")
    return s


def _resolve(path: object, exts: tuple[str, ...] | None, *, want: str = "file") -> Path:
    s = _check_raw(path)
    try:
        p = file_system._safe_path(s)
    except PermissionError as e:
        raise HwError(str(e)) from e
    except (OSError, ValueError) as e:
        raise HwError(f"bad path ({type(e).__name__})") from e
    try:
        if want == "dir":
            if not p.is_dir():
                raise HwError(f"Folder not found: {s}")
            return p
        if not p.is_file():
            raise HwError(f"File not found: {s}")
        if exts and p.suffix.lower() not in exts:
            raise HwError(f"unsupported file type {p.suffix or '(none)'}: expected {', '.join(exts)}")
    except OSError as e:
        raise HwError(f"cannot access {s} ({type(e).__name__})") from e
    return p


def _default_hw_file(*parts: str) -> str:
    return str(Path(__file__).resolve().parents[2].joinpath("hardware", *parts))


def _read_bytes(p: Path, cap: int, limit: int | None = None) -> bytes:
    try:
        if p.stat().st_size > cap and limit is None:
            raise HwError(f"{p.name} is too large for this tool (over {cap // 1024} KB)")
        with open(p, "rb") as f:
            data = f.read((limit if limit is not None else cap) + 1)
    except OSError as e:
        raise HwError(f"cannot read {p.name} ({type(e).__name__})") from e
    if limit is None and len(data) > cap:
        raise HwError(f"{p.name} is too large for this tool (over {cap // 1024} KB)")
    return data[:limit] if limit is not None else data


def _decode(data: bytes) -> str:
    if data.startswith(b"\xef\xbb\xbf"):
        return data[3:].decode("utf-8", "replace")
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        return data.decode("utf-16", "replace")
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return data.decode("cp1252", "replace")


_CTRL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")


def _clean_str(s: str, cap: int = MAX_STR) -> str:
    s = _CTRL.sub(" ", text_safety.strip(s[:cap + 64]))  # cap first (SA-W6-A L6)
    if len(s) >= 6:
        s = logs.redact_output(s)
    return s[:cap]


def _clean(v, depth: int = 0):
    if isinstance(v, str):
        return _clean_str(v)
    if depth > 8:
        return None
    if isinstance(v, list):
        return [_clean(x, depth + 1) for x in v]
    if isinstance(v, dict):
        return {_clean_str(str(k), 80): _clean(x, depth + 1) for k, x in v.items()}
    return v


def _size(o: dict) -> int:
    return len(json.dumps(o, default=str))


def _shrink(v, scap: int):
    if isinstance(v, str):
        return v[:scap]
    if isinstance(v, list):
        return [_shrink(x, scap) for x in v[:5]]
    if isinstance(v, dict):
        return {k: _shrink(x, scap) for k, x in list(v.items())[:12]}
    return v


def _fit(out: dict, keys: tuple[str, ...]) -> dict:
    """Keep ``json.dumps(out)`` within MAX_RESULT_CHARS by shrinking the named lists. Bounded: every round shrinks a
    list or a step index, the number of rounds is capped, and the last resort empties the lists."""
    step = 0
    for _ in range(_MAX_FIT_ROUNDS):
        if _size(out) <= MAX_RESULT_CHARS:
            return out
        lists = [k for k in keys if isinstance(out.get(k), list) and out[k]]
        if not lists:
            break
        k = max(lists, key=lambda x: len(json.dumps(out[x], default=str)))
        items = out[k]
        if len(items) > 1:
            del items[len(items) // 2:]
        elif step < 3:
            items[0] = _shrink(items[0], (120, 40, 12)[step])
            step += 1
        else:
            items.clear()
        out["truncated_for_size"] = True
    if _size(out) > MAX_RESULT_CHARS:
        for k in keys:
            if isinstance(out.get(k), list):
                out[k] = []
        out["truncated_for_size"] = True
    return out


def _finish(out: dict, p: Path | None, keys: tuple[str, ...]) -> dict:
    out = _fit(_clean(out), keys)
    src = None
    if p is not None:
        try:
            src = file_system.untrusted_source(p)
        except Exception:  # noqa: BLE001 - classification only; fall back to the file taint
            src = None
    return file_system.mark_untrusted_file({"ok": True, **out}, src or "file")


def _rows_arg(a: dict, default: int = DEFAULT_ROWS) -> int:
    try:
        n = int(a.get("max_rows") or default)
    except (TypeError, ValueError):
        raise HwError("max_rows must be a whole number") from None
    return max(1, min(n, MAX_ROWS))


def _num(s: str):
    s = s.strip().replace(",", "")
    try:
        f = float(s)
    except ValueError:
        return None
    if f != f or f in (float("inf"), float("-inf")):
        return None
    return int(f) if f.is_integer() and "." not in s and "e" not in s.lower() else f


# =====================================================================================================================
# Vivado reports
# =====================================================================================================================
_HDR = re.compile(r"^\|\s*(Date|Design|Device|Tool Version|Host|Command)\s*:\s*(.*?)\s*\|?\s*$")
_SECTION = re.compile(r"^(\d+(?:\.\d+)*)\.?\s+(\S.*)$")
_TIMING_NAMES = ("WNS", "TNS", "TNS_failing_endpoints", "TNS_total_endpoints", "WHS", "THS", "THS_failing_endpoints",
                 "THS_total_endpoints", "WPWS", "TPWS", "TPWS_failing_endpoints", "TPWS_total_endpoints")
_KEY_RESOURCES = {"slice luts": "lut", "clb luts": "lut", "slice registers": "ff", "clb registers": "ff",
                  "block ram tile": "bram", "dsps": "dsp", "bonded iob": "io"}


def _cells(line: str) -> list[str]:
    return [c.strip() for c in line.strip().strip("|").split("|")]


def parse_vivado_report(text: str, match: str = "") -> dict:
    lines = text.splitlines()[:MAX_LINES]
    header: dict[str, str] = {}
    tables: list[dict] = []
    rows: list[dict] = []
    timing: dict = {}
    met = None
    section = ""
    cols: list[str] | None = None
    key_res: dict = {}
    for i, raw in enumerate(lines):
        line = raw.rstrip()
        m = _HDR.match(line)
        if m and m.group(1) not in header:
            header[m.group(1).lower().replace(" ", "_")] = m.group(2)
            continue
        low = line.lower()
        if "all user specified timing constraints are met" in low:
            met = True
        elif "timing constraints are not met" in low:
            met = False
        if line.lstrip().startswith("WNS(ns)") and i + 2 < len(lines):
            vals = lines[i + 2].split()
            if len(vals) >= 4:
                for n, v in zip(_TIMING_NAMES, vals):
                    f = _num(v)
                    if f is not None and n not in timing:
                        timing[n] = f
            continue
        if line.startswith("+-") and set(line) <= set("+-"):
            continue
        if line.startswith("|"):
            cells = _cells(line)
            if "Used" in cells or "Available" in cells or "Site Type" in cells or "Ref Name" in cells:
                cols = cells
                tables.append({"section": section, "columns": cells})
                continue
            if cols is not None and cells and len(cells) >= 2 and cells[0] != cols[0]:
                row = {"section": section, "name": cells[0].rstrip("*").strip()}
                for c, v in zip(cols[1:], cells[1:]):
                    f = _num(v)
                    row[c] = f if f is not None else v
                key = row["name"].lower()
                if key in _KEY_RESOURCES and "Used" in row:
                    tag = _KEY_RESOURCES[key]
                    if tag not in key_res:
                        key_res[tag] = {"used": row.get("Used"), "available": row.get("Available"),
                                        "util_percent": row.get("Util%", row.get("Utilization (%)"))}
                if not match or match.lower() in key or match.lower() in section.lower():
                    rows.append(row)
            continue
        if not line.strip():
            continue
        sm = _SECTION.match(line)
        if sm and i + 1 < len(lines) and lines[i + 1].strip() and set(lines[i + 1].strip()) <= {"-"}:
            section = f"{sm.group(1)} {sm.group(2).strip()}"[:100]
            cols = None
    if not rows and not timing and met is None:
        raise HwError("this does not look like a Vivado utilization or timing report")
    out: dict = {"header": header}
    if timing:
        out["timing"] = timing
        if "WNS" in timing:
            out["setup_met"] = timing["WNS"] >= 0
        if "WHS" in timing:
            out["hold_met"] = timing["WHS"] >= 0
    if met is not None:
        out["all_constraints_met"] = met
    if key_res:
        out["key_resources"] = key_res
    out["rows"] = rows
    return out


def vivado_report_read(a: dict) -> dict:
    p = _resolve(a.get("path"), REPORT_EXTS)
    text = _decode(_read_bytes(p, MAX_TEXT_BYTES))
    cap = _rows_arg(a)
    res = parse_vivado_report(text, str(a.get("match") or "")[:80])
    total = len(res["rows"])
    res["rows"] = res["rows"][:cap]
    res["total_rows"] = total
    if total > cap:
        res["truncated"] = True
    res["file"] = p.name
    return _finish(res, p, ("rows",))


# =====================================================================================================================
# Bitstream header
# =====================================================================================================================
_BIT_MAGIC = bytes.fromhex("0ff00ff00ff00ff000")
_SYNC = bytes.fromhex("aa995566")


def parse_bit_header(data: bytes) -> dict:
    if len(data) < 13 or struct.unpack(">H", data[:2])[0] != 9 or data[2:11] != _BIT_MAGIC:
        raise HwError("this is not a Xilinx .bit file (header magic missing); raw .bin files carry no design info")
    pos = 11
    if data[pos:pos + 2] != b"\x00\x01":
        raise HwError("unexpected .bit header layout")
    pos += 2
    out: dict = {}
    names = {ord("a"): "design", ord("b"): "part", ord("c"): "date", ord("d"): "time"}
    for _ in range(8):
        if pos >= len(data):
            raise HwError("the .bit header is cut short")
        key = data[pos]
        if key == ord("e"):
            if pos + 5 > len(data):
                raise HwError("the .bit header is cut short")
            out["payload_bytes"] = struct.unpack(">I", data[pos + 1:pos + 5])[0]
            out["payload_offset"] = pos + 5
            return out
        if key not in names or pos + 3 > len(data):
            raise HwError("unexpected field in the .bit header")
        ln = struct.unpack(">H", data[pos + 1:pos + 3])[0]
        if ln > 512 or pos + 3 + ln > len(data):
            raise HwError("the .bit header field is too long")
        out[names[key]] = data[pos + 3:pos + 3 + ln].split(b"\x00")[0].decode("latin-1", "replace")
        pos += 3 + ln
    raise HwError("the .bit header has no payload section")


def bitstream_info(a: dict) -> dict:
    p = _resolve(a.get("path"), (".bit",))
    try:
        size = p.stat().st_size
    except OSError as e:
        raise HwError(f"cannot read {p.name} ({type(e).__name__})") from e
    if size > MAX_BIT_BYTES:
        raise HwError(f"{p.name} is too large for this tool (over {MAX_BIT_BYTES // (1024 * 1024)} MB)")
    head = _read_bytes(p, MAX_BIT_BYTES, limit=4096)
    h = parse_bit_header(head)
    design_raw = h.pop("design", "")
    parts = design_raw.split(";")
    meta = {}
    for kv in parts[1:]:
        k, _s, v = kv.partition("=")
        if k and v:
            meta[k.strip()[:30]] = v.strip()[:60]
    off = h.pop("payload_offset", 0)
    sha = hashlib.sha256()
    try:
        with open(p, "rb") as f:
            while True:
                blk = f.read(1 << 20)
                if not blk:
                    break
                sha.update(blk)
    except OSError as e:
        raise HwError(f"cannot read {p.name} ({type(e).__name__})") from e
    payload = h.get("payload_bytes", 0)
    date, tm = h.get("date", ""), h.get("time", "")
    out = {"file": p.name, "size_bytes": size, "sha256": sha.hexdigest(), "design": parts[0], "design_attributes": meta,
           "part": h.get("part", ""), "build_date": date, "build_time": tm, "payload_bytes": payload,
           "payload_matches_file": size - off == payload,
           "sync_word_found": _SYNC in head[off:off + 512] if off < len(head) else None}
    return _finish(out, p, ())


# =====================================================================================================================
# Vivado run history
# =====================================================================================================================
_SHA_DIR = re.compile(r"(?<![0-9a-f])([0-9a-f]{7,40})(?![0-9a-f])")
_SHA_TEXT = re.compile(r"(?:git[ _-]?(?:sha|rev|commit|hash)|commit|sha)\W{1,3}([0-9a-f]{7,40})\b", re.I)
_STATUS_WNS = re.compile(r"WNS\s*[=:]?\s*(-?\d+(?:\.\d+)?)", re.I)
_STATUS_WHS = re.compile(r"WHS\s*[=:]?\s*(-?\d+(?:\.\d+)?)", re.I)
_RUN_REPORTS = ("timing_summary.rpt", "utilization_impl.rpt", "utilization_synth.rpt")


def _under(child: str, root: str) -> bool:
    c, r = os.path.normcase(os.path.realpath(child)), os.path.normcase(os.path.realpath(root))
    try:
        return os.path.commonpath([c, r]) == r
    except ValueError:
        return False


def _small_text(path: str, root: str, cap: int = 1024 * 1024) -> str | None:
    """Read a report file inside ``root`` (no links out, not protected, size-capped) or None."""
    try:
        if not _under(path, root) or file_system.is_protected(Path(os.path.realpath(path))):
            return None
        if os.path.islink(path) or os.path.getsize(path) > cap:
            return None
        with open(path, "rb") as f:
            return _decode(f.read(cap + 1)[:cap])
    except OSError:
        return None


def _run_row(d: str, name: str, root: str) -> dict | None:
    row: dict = {"run": name}
    try:
        names = {e.name.lower(): e for e in os.scandir(d) if e.is_file(follow_symlinks=False)}
    except OSError:
        return None
    mt = 0.0
    sha = None
    m = _SHA_DIR.search(name.lower())
    if m:
        sha = m.group(1)
    status = names.get("status.txt")
    if status is not None:
        t = _small_text(status.path, root)
        if t is not None:
            first = t.strip().splitlines()[0] if t.strip() else ""
            row["status"] = first[:200]
            w = _STATUS_WNS.search(t)
            if w:
                row["wns"] = float(w.group(1))
            w = _STATUS_WHS.search(t)
            if w:
                row["whs"] = float(w.group(1))
            s = _SHA_TEXT.search(t)
            if s and not sha:
                sha = s.group(1)
            mt = max(mt, status.stat(follow_symlinks=False).st_mtime)
    for rn in _RUN_REPORTS:
        e = names.get(rn)
        if e is None:
            continue
        t = _small_text(e.path, root)
        if t is None:
            continue
        mt = max(mt, e.stat(follow_symlinks=False).st_mtime)
        if not sha:
            s = _SHA_TEXT.search(t[:4000])
            if s:
                sha = s.group(1)
        try:
            rep = parse_vivado_report(t)
        except HwError:
            continue
        if rn.startswith("timing"):
            tm = rep.get("timing", {})
            row.setdefault("wns", tm.get("WNS"))
            row.setdefault("whs", tm.get("WHS"))
            if "all_constraints_met" in rep:
                row["timing_met"] = rep["all_constraints_met"]
        else:
            for tag, v in rep.get("key_resources", {}).items():
                if tag in ("lut", "ff", "bram", "dsp"):
                    row.setdefault(f"{tag}_percent", v.get("util_percent"))
            row.setdefault("design", rep["header"].get("design"))
    for e in names.values():
        if e.name.lower().endswith(".bit"):
            try:
                if _under(e.path, root) and e.stat(follow_symlinks=False).st_size <= MAX_BIT_BYTES:
                    with open(e.path, "rb") as f:
                        h = parse_bit_header(f.read(4096))
                    row["bitstream"] = {"file": e.name, "design": h.get("design", "").split(";")[0],
                                        "part": h.get("part", ""), "built": f"{h.get('date', '')} {h.get('time', '')}".strip()}
                    mt = max(mt, e.stat(follow_symlinks=False).st_mtime)
            except (OSError, HwError):
                row["bitstream"] = {"file": e.name, "unreadable": True}
            break
    if len(row) == 1 and not mt:
        return None
    row["git_sha"] = sha
    row["modified"] = _dt.datetime.fromtimestamp(mt).isoformat(timespec="seconds") if mt else None
    row["_mt"] = mt
    return row


def vivado_runs(a: dict) -> dict:
    p = _resolve(a.get("path") or _default_hw_file("vivado", "out"), None, want="dir")
    root = os.path.realpath(p)
    try:
        limit = max(1, min(int(a.get("limit") or 20), 100))
    except (TypeError, ValueError):
        raise HwError("limit must be a whole number") from None
    runs: list[dict] = []
    skipped = 0
    dirs = [(root, p.name or "(root)")]
    try:
        with os.scandir(root) as it:
            subs = [e for e in it if e.is_dir(follow_symlinks=False)]
    except OSError as e:
        raise HwError(f"cannot list the folder ({type(e).__name__})") from e
    if len(subs) > MAX_RUN_DIRS:
        skipped = len(subs) - MAX_RUN_DIRS
        subs = sorted(subs, key=lambda e: e.stat(follow_symlinks=False).st_mtime, reverse=True)[:MAX_RUN_DIRS]
    dirs += [(e.path, e.name) for e in subs if not file_system.is_protected(Path(e.path))]
    for d, name in dirs:
        if not _under(d, root):
            continue
        r = _run_row(d, name, root)
        if r:
            runs.append(r)
    runs.sort(key=lambda r: r.get("_mt") or 0, reverse=True)
    for r in runs:
        r.pop("_mt", None)
    out: dict = {"folder": p.name, "run_count": len(runs), "runs": runs[:limit]}
    if len(runs) > limit:
        out["truncated"] = True
    if skipped:
        out["subfolders_skipped"] = skipped
    if not runs:
        out["note"] = ("no Vivado outputs found here (status.txt, timing_summary.rpt, utilization_*.rpt, *.bit); "
                       "Vivado has never been run on this project if hardware/vivado/out does not exist")
    return _finish(out, p, ("runs",))


# =====================================================================================================================
# XDC constraints
# =====================================================================================================================
_XDC_PIN = re.compile(r"^\s*(#*)\s*set_property\s+PACKAGE_PIN\s+(\S+)\s+\[\s*get_ports\s+(\{[^}]*\}|\S+?)\s*\]\s*(?:#\s*(.*))?$",
                      re.I)
_XDC_IO = re.compile(r"^\s*#*\s*set_property\s+IOSTANDARD\s+(\S+)\s+\[\s*get_ports\s+(\{[^}]*\}|\S+?)\s*\]", re.I)
# Bounded, tempered gaps (SA-W6-A H3): linear even on "create_clock -period 1 " repeated thousands of times.
_XDC_CLK = re.compile(r"create_clock\b(?:(?!create_clock)[^\n]){0,200}?-period\s+([\d.]+)"
                      r"(?:(?!create_clock)[^\n]){0,200}?get_ports\s+(\{[^}]*\}|[^\s\]]+)", re.I)
MAX_LINE_CHARS = 400  # every text line is clipped to this BEFORE any regex runs (SA-W6-A H3)


def _clip_lines(text: str, n: int = MAX_LINE_CHARS) -> list[str]:
    return [ln[:n] for ln in text.splitlines()[:MAX_LINES]]
# Digilent Basys 3 Pmod header labels (board reference manual / master XDC); pins 5, 6, 11, 12 are GND / VCC.
BASYS3_PMOD = {
    **{f"JA{n}": p for n, p in zip((1, 2, 3, 4, 7, 8, 9, 10), "J1 L2 J2 G2 H1 K2 H2 G3".split())},
    **{f"JB{n}": p for n, p in zip((1, 2, 3, 4, 7, 8, 9, 10), "A14 A16 B15 B16 A15 A17 C15 C16".split())},
    **{f"JC{n}": p for n, p in zip((1, 2, 3, 4, 7, 8, 9, 10), "K17 M18 N17 P18 L17 M19 P17 R18".split())},
    **{f"JXADC{n}": p for n, p in zip((1, 2, 3, 4, 7, 8, 9, 10), "J3 L3 M2 N2 K3 M3 M1 N1".split())},
}
_PIN_TO_LABEL = {v: k for k, v in BASYS3_PMOD.items()}


def parse_xdc(text: str) -> list[dict]:
    ports: dict[tuple[str, bool], dict] = {}
    order: list[dict] = []
    io: dict[str, str] = {}
    for ln, raw in enumerate(_clip_lines(text, 1000), 1):
        m = _XDC_IO.match(raw)
        if m:
            io.setdefault(m.group(2).strip("{} "), m.group(1))
            continue
        m = _XDC_PIN.match(raw)
        if m:
            port = m.group(3).strip("{} ")
            row = {"port": port, "pin": m.group(2).upper(), "commented_out": bool(m.group(1)), "line": ln}
            if m.group(4):
                row["comment"] = m.group(4).strip()
            order.append(row)
    for r in order:
        r["iostandard"] = io.get(r["port"], "")
        lab = _PIN_TO_LABEL.get(r["pin"])
        if lab:
            r["basys3_label"] = lab
    return order


def xdc_lookup(a: dict) -> dict:
    p = _resolve(a.get("path") or _default_hw_file("constraints", "basys3.xdc"), (".xdc",))
    text = _decode(_read_bytes(p, MAX_TEXT_BYTES))
    rows = parse_xdc(text)
    q = str(a.get("query") or "").strip()[:80]
    cap = _rows_arg(a)
    out: dict = {"file": p.name, "constraints_total": len(rows)}
    sel = rows
    if q:
        ql = q.lower().replace(" ", "")
        label = q.upper().replace(" ", "")
        pin_from_label = BASYS3_PMOD.get(label)
        if pin_from_label:
            out["board_label"] = {"label": label, "pin": pin_from_label}
        sel = [r for r in rows if r["pin"] == q.upper() or r["pin"] == pin_from_label or ql in r["port"].lower()
               or (r.get("basys3_label", "").lower() == ql)]
        if not sel and pin_from_label:
            out["note"] = f"{label} is FPGA pin {pin_from_label} on the board, but no constraint uses it in this file"
        elif not sel:
            out["note"] = "no constraint matches that port name, pin or Pmod label"
    if not args_flag(a, "include_commented"):
        active = [r for r in sel if not r["commented_out"]]
        if len(active) != len(sel):
            out["commented_out_matches"] = len(sel) - len(active)
        sel = active if (active or not q) else sel
    out["matches"] = len(sel)
    out["rows"] = sel[:cap]
    if len(sel) > cap:
        out["truncated"] = True
    clocks = [{"port": m.group(2).strip("{} "), "period_ns": float(m.group(1))}
              for m in _XDC_CLK.finditer(text[:200_000])][:5] if not q else []
    if clocks:
        out["clocks"] = clocks
    return _finish(out, p, ("rows",))


def args_flag(a: dict, k: str) -> bool:
    v = a.get(k)
    return v is True or (isinstance(v, str) and v.lower() in ("1", "true", "yes"))


# =====================================================================================================================
# KiCad DRC / ERC reports
# =====================================================================================================================
_K_FOUND = re.compile(r"^\*\*\s*Found\s+(\d+)\s+([^*]{1,80}?)\s*\*\*\s*$", re.I)
_K_VIOL = re.compile(r"^\[([\w.\-]+)\]:\s*(.*)$")
_W = r"[ \t]{0,8}"
_K_AT = re.compile(r"^[ \t]{0,40}@\(" + _W + r"(-?[\d.]{1,30})" + _W + r"(mm|mils|in)?" + _W + r"," + _W + r"(-?[\d.]{1,30})" + _W
                   + r"(?:mm|mils|in)?" + _W + r"\)" + _W + ":" + _W + r"(.*)$", re.I)
_K_SEV = re.compile(r"(?:Severity:\s*|;\s*|^\s*)(error|warning|info|exclusion|ignore)\s*$", re.I)
_K_RULE = re.compile(r"^\s*Rule:\s*(.*?)(?:;\s*Severity:\s*\w+)?\s*$", re.I)


def parse_kicad_text(text: str) -> dict:
    lines = _clip_lines(text)
    if not any(ln.startswith("**") for ln in lines[:12]):
        raise HwError("this does not look like a KiCad DRC/ERC text report")
    out: dict = {"format": "text"}
    declared: dict[str, int] = {}
    rows: list[dict] = []
    cur: dict | None = None
    section = "violations"
    ignored: list[str] = []
    in_ignored = False
    for ln in lines:
        m = _K_FOUND.match(ln.strip())
        if m:
            section = m.group(2).strip().lower()
            declared[section] = int(m.group(1))
            in_ignored = False
            cur = None
            continue
        s = ln.strip()
        if s.startswith("** Drc report for") or s.startswith("** Erc report for"):
            out["board"] = s.strip("* ").split(" for ", 1)[-1][:120]
            continue
        if s.startswith("** Created on"):
            out["created"] = s.strip("* ").replace("Created on", "").strip()
            continue
        if s.startswith("** Ignored checks"):
            in_ignored = True
            continue
        if s.startswith("** End of Report"):
            break
        if in_ignored:
            if s.startswith("- "):
                ignored.append(s[2:])
            continue
        v = _K_VIOL.match(s) if not ln.startswith((" ", "\t")) else None
        if v:
            cur = {"section": section, "rule": v.group(1), "message": v.group(2), "severity": "", "items": []}
            rows.append(cur)
            continue
        if cur is None:
            continue
        r = _K_RULE.match(ln)
        if r and "rule_text" not in cur:
            cur["rule_text"] = r.group(1)
        sv = _K_SEV.search(ln)
        if sv and not cur["severity"]:
            cur["severity"] = sv.group(1).lower()
        at = _K_AT.match(ln)
        if at:
            cur["items"].append({"x": float(at.group(1)), "y": float(at.group(3)), "unit": at.group(2) or "mm",
                                 "what": at.group(4)})
    out["declared_counts"] = declared
    out["rows"] = rows
    if ignored:
        out["ignored_checks"] = ignored[:40]
    return out


def parse_kicad_json(text: str) -> dict:
    try:
        d = json.loads(text)
    except (ValueError, RecursionError):
        raise HwError("the JSON report could not be parsed") from None
    if not isinstance(d, dict):
        raise HwError("unexpected KiCad JSON report shape")
    out: dict = {"format": "json", "board": str(d.get("source", ""))[:120], "created": str(d.get("date", ""))[:40],
                 "kicad_version": str(d.get("kicad_version", ""))[:40], "unit": str(d.get("coordinate_units", "mm"))[:8]}
    rows: list[dict] = []
    declared: dict[str, int] = {}
    keys = [k for k in ("violations", "unconnected_items", "schematic_parity") if isinstance(d.get(k), list)]
    lists = {k: d[k] for k in keys}
    if isinstance(d.get("sheets"), list):          # ERC report (erc.v1): violations are nested per sheet
        lists["violations"] = list(lists.get("violations", [])) + [
            v for sh in d["sheets"][:200] if isinstance(sh, dict) and isinstance(sh.get("violations"), list)
            for v in sh["violations"]]
        keys = [k for k in ("violations", "unconnected_items", "schematic_parity") if k in lists]
        out["board"] = out["board"] or str(d.get("source", "schematic"))[:120]
    if not keys:
        raise HwError("no violations / unconnected_items list in this JSON; is it a KiCad DRC or ERC report?")
    for k in keys:
        declared[k] = len(lists[k])
        for v in lists[k][:5000]:
            if not isinstance(v, dict):
                continue
            items = []
            for it in (v.get("items") or [])[:4]:
                if not isinstance(it, dict):
                    continue
                pos = it.get("pos") if isinstance(it.get("pos"), dict) else {}
                items.append({"x": pos.get("x"), "y": pos.get("y"), "what": it.get("description", "")})
            rows.append({"section": k, "rule": v.get("type", ""), "message": v.get("description", ""),
                         "severity": str(v.get("severity", "")).lower(), "items": items})
    out["declared_counts"] = declared
    out["rows"] = rows
    return out


def kicad_report_read(a: dict) -> dict:
    p = _resolve(a.get("path"), (".txt", ".rpt", ".json"))
    is_json = p.suffix.lower() == ".json"
    text = _decode(_read_bytes(p, MAX_JSON_BYTES if is_json else MAX_TEXT_BYTES))
    res = parse_kicad_json(text) if is_json else parse_kicad_text(text)
    sev = str(a.get("severity") or "").lower()
    rows = res["rows"]
    tally: dict[str, int] = {}
    for r in rows:
        tally[r["severity"] or "unknown"] = tally.get(r["severity"] or "unknown", 0) + 1
    res["parsed_by_severity"] = tally
    res["parsed_total"] = len(rows)
    if sev:
        rows = [r for r in rows if r["severity"] == sev]
    cap = _rows_arg(a)
    res["rows"] = rows[:cap]
    if len(rows) > cap:
        res["truncated"] = True
    total_declared = sum(res["declared_counts"].values())
    res["clean"] = total_declared == 0 and not res["parsed_total"]
    res["file"] = p.name
    return _finish(res, p, ("rows",))


# =====================================================================================================================
# BOM check
# =====================================================================================================================
MAX_CELL = 200
MAX_REF_CELL = 20_000
MAX_BOM_REFS = 20_000   # total expanded references per file (SA-W6-A H4)
MAX_BOM_ISSUES = 2_000  # stored/counted issues (SA-W6-A H4)
_COLS = {
    "ref": ("reference", "references", "designator", "ref", "refs", "refdes"),
    "value": ("value", "comment", "val"),
    "footprint": ("footprint", "package", "footprint name"),
    "qty": ("quantity", "qty", "count"),
    "mpn": ("mpn", "manufacturer part number", "manufacturer part", "mfr part #", "mfr part", "manufacturer_part_number",
            "mfg part number", "manufacturer pn", "part number", "partnumber", "mfr. part #"),
    "mfr": ("manufacturer", "mfr", "mfg", "mfr."),
}
_CAP = re.compile(r"^\d+(?:[.,]\d+)?\s*(?:p|n|u|µ|μ|m)?f$", re.I)
_IND = re.compile(r"^\d+(?:[.,]\d+)?\s*(?:p|n|u|µ|μ|m)?h$", re.I)
_RES = re.compile(r"^\d+(?:[.,]\d*)?\s*(?:[kmgr]\d*)?\s*(?:ω|ohms?|r)?$", re.I)
_PREFIX_KIND = {"R": "resistor", "C": "capacitor", "L": "inductor"}
_FP_HINT = {"resistor": ("resistor", "_r_", "r_0", "r_1", "res"), "capacitor": ("capacitor", "_c_", "c_0", "c_1", "cap"),
            "inductor": ("inductor", "_l_", "l_0", "l_1", "ind")}


def _find_cols(header: list[str]) -> dict[str, int]:
    out: dict[str, int] = {}
    for i, h in enumerate(header):
        hl = h.strip().lower()
        for k, names in _COLS.items():
            if k not in out and hl in names:
                out[k] = i
    return out


def _split_refs(s: str) -> list[str]:
    refs: list[str] = []
    for tok in re.split(r"[,\s;]+", s.strip()):
        m = re.fullmatch(r"([A-Za-z]+)(\d+)\s*-\s*([A-Za-z]*)(\d+)", tok)
        if m and (not m.group(3) or m.group(3) == m.group(1)) and 0 <= int(m.group(4)) - int(m.group(2)) < 500:
            refs += [f"{m.group(1)}{n}" for n in range(int(m.group(2)), int(m.group(4)) + 1)]
        elif tok:
            refs.append(tok)
        if len(refs) > 5000:
            break
    return refs


def _kind_mismatch(prefix: str, value: str, fp: str) -> str | None:
    kind = _PREFIX_KIND.get(prefix.upper())
    v = value.strip().replace(" ", "")
    if kind is None or not v or len(v) > 40:  # real values are short; skip the heuristic on junk (SA-W6-A H2)
        return None
    if kind == "resistor" and (_CAP.match(v) or _IND.match(v)):
        return f"{prefix}-reference with value {value!r} looks like a {'capacitor' if _CAP.match(v) else 'inductor'}"
    if kind == "capacitor" and (_IND.match(v) or (_RES.match(v) and re.search(r"[kmgrω]|ohm", v, re.I))):
        return f"C-reference with value {value!r} does not look like a capacitance"
    if kind == "inductor" and (_CAP.match(v) or (_RES.match(v) and re.search(r"[kgrω]|ohm", v, re.I))):
        return f"L-reference with value {value!r} does not look like an inductance"
    f = fp.lower()
    for other, hints in _FP_HINT.items():
        if other != kind and f and any(h in f for h in hints[:1]):
            return f"{prefix}-reference uses a {other} footprint ({fp!r})"
    return None


def bom_check(a: dict) -> dict:
    p = _resolve(a.get("path") or _default_hw_file("pcb", "iris_mic_pmod", "bom.csv"), (".csv", ".tsv", ".txt"))
    text = _decode(_read_bytes(p, MAX_CSV_BYTES))
    first = text.splitlines()[0] if text.strip() else ""
    delim = max((",", ";", "\t"), key=lambda d: first.count(d))
    try:
        rows = list(csv.reader(io.StringIO(text, newline=""), delimiter=delim))
    except csv.Error as e:
        raise HwError(f"the CSV could not be read ({str(e)[:80]})") from None
    rows = [r for r in rows if any(c.strip() for c in r)][:5001]
    if rows:  # clip cells right after parsing (SA-W6-A H2/H4); the reference column may legitimately be long
        ref_i = _find_cols(rows[0]).get("ref")
        rows = [[c[:MAX_REF_CELL] if i == ref_i else c[:MAX_CELL] for i, c in enumerate(r[:64])] for r in rows]
    if len(rows) < 2:
        raise HwError("the BOM has no data rows")
    cols = _find_cols(rows[0])
    if "ref" not in cols:
        raise HwError("no Reference / Designator column found in the BOM header")
    data = rows[1:]
    issues: list[dict] = []

    capped = False

    def issue(sev: str, kind: str, row: int | None, detail: str, ref: str = "") -> None:
        nonlocal capped
        if len(issues) >= MAX_BOM_ISSUES:
            capped = True
            return
        issues.append({"severity": sev, "kind": kind, "row": row, "reference": ref[:60], "detail": detail})

    def cell(r: list[str], k: str) -> str:
        i = cols.get(k)
        return r[i].strip() if i is not None and i < len(r) else ""

    if "mpn" not in cols:
        issue("warning", "no_mpn_column", None, "the BOM has no manufacturer part number column, so no part can be ordered "
                                                 "unambiguously")
    seen: dict[str, int] = {}
    groups: dict[tuple[str, str], dict] = {}
    total = 0
    variants: dict[str, set] = {}
    refs_truncated = False
    for n, r in enumerate(data, start=2):
        if total >= MAX_BOM_REFS or capped:
            refs_truncated = True
            break
        refs = _split_refs(cell(r, "ref"))[:MAX_BOM_REFS - total]
        val, fp = cell(r, "value"), cell(r, "footprint")
        if not refs:
            issue("error", "no_reference", n, "row has no reference designator")
            continue
        qty_raw = cell(r, "qty")
        if qty_raw:
            q = _num(qty_raw)
            if q is None or q != len(refs):
                issue("warning", "quantity_mismatch", n, f"quantity {qty_raw!r} but {len(refs)} reference(s) listed",
                      refs[0])
        total += len(refs)
        for ref in refs:
            if ref in seen:
                issue("error", "duplicate_reference", n, f"{ref} is already listed on row {seen[ref]}", ref)
            else:
                seen[ref] = n
        if not val:
            issue("warning", "missing_value", n, "no value", refs[0])
        if not fp:
            issue("warning", "missing_footprint", n, "no footprint", refs[0])
        if "mpn" in cols and not cell(r, "mpn"):
            issue("warning", "missing_mpn", n, "no manufacturer part number", refs[0])
        prefix = re.match(r"[A-Za-z]+", refs[0])
        if prefix:
            msg = _kind_mismatch(prefix.group(0), val, fp)
            if msg:
                issue("warning", "value_or_footprint_mismatch", n, msg, refs[0])
            variants.setdefault(f"{prefix.group(0).upper()}|{val.lower()}", set()).add(fp)
        g = groups.setdefault((val, fp), {"value": val, "footprint": fp, "quantity": 0, "references": []})
        g["quantity"] += len(refs)
        if len(g["references"]) < 12:
            g["references"] += refs[:12 - len(g["references"])]
    for key, fps in variants.items():
        if len(fps) > 1:
            pre, val = key.split("|", 1)
            issue("info", "same_value_different_footprints", None,
                  f"{pre} value {val!r} appears with {len(fps)} footprints: {', '.join(sorted(f or '(none)' for f in fps))[:160]}")
    cap = _rows_arg(a)
    order = {"error": 0, "warning": 1, "info": 2}
    issues.sort(key=lambda i: (order[i["severity"]], i["row"] or 0))
    tally: dict[str, int] = {}
    for i in issues:
        tally[i["severity"]] = tally.get(i["severity"], 0) + 1
    glist = sorted(groups.values(), key=lambda g: -g["quantity"])
    out = {"file": p.name, "columns_found": sorted(cols), "rows": len(data), "parts": total, "distinct_lines": len(glist),
           "issue_counts": tally, "issues": issues[:cap], "groups": glist[:cap]}
    if len(issues) > cap:
        out["issues_truncated"] = True
    if len(glist) > cap:
        out["groups_truncated"] = True
    if capped:
        out["issues_capped"] = True
    if refs_truncated:
        out["refs_truncated"] = True
        out["note"] = f"checking stopped after {MAX_BOM_REFS} references or {MAX_BOM_ISSUES} issues; fix those first"
    elif len(data) >= 5000:
        out["note"] = "only the first 5000 BOM rows were checked"
    return _finish(out, p, ("issues", "groups"))


# =====================================================================================================================
# VCD tools
# =====================================================================================================================
def _vcd_path(a: dict) -> Path:
    return _resolve(a.get("path"), (".vcd",))


def vcd_read(a: dict) -> dict:
    p = _vcd_path(a)
    req = {k: a[k] for k in ("action", "signals", "signal", "filter", "limit", "time", "t_start", "t_end", "value", "expect")
           if k in a}
    req.setdefault("action", "signals")
    try:
        res = vcd.run_isolated(os.fspath(p), req)
    except vcd.VcdError as e:
        raise HwError(str(e)) from None
    res["file"] = p.name
    return _finish(res, p, ("signals",))


_PLOT_SIZES = {"small": (700, 40), "medium": (1000, 48), "large": (1400, 56)}
_LANE_COLORS = ct.PALETTE


def _plot(res: dict, title: str, fmt: str, size: str) -> bytes:
    width, lane_h = _PLOT_SIZES[size]
    sigs = res["signals"]
    ta, tb = res["t_start"], res["t_end"]
    left, right, top = 170, 20, 44
    h = top + lane_h * len(sigs) + 40
    while width * h > ct.MAX_PIXELS:
        width -= 100
    sc = ct.Scene(width, h, title_text=title)
    sc.text(width / 2, 10, ct.fit(title, width - 20, 2), ct.BLACK, 2, "middle")
    x0, x1 = left, width - right
    span = max(tb - ta, 1)

    def X(t: int) -> float:
        return x0 + (min(max(t, ta), tb) - ta) / span * (x1 - x0)

    for k in range(6):
        gx = x0 + (x1 - x0) * k / 5
        sc.line(gx, top - 6, gx, top + lane_h * len(sigs), ct.GRID, 1)
        sc.text(gx, top + lane_h * len(sigs) + 6, ct.fmt_num(ta + span * k / 5), ct.AXIS, 1, "middle")
    unit = res.get("timescale") or "ticks"
    sc.text(x0, h - 16, ct.fit(f"time (ticks of {unit})", x1 - x0), ct.AXIS, 1)
    for n, s in enumerate(sigs):
        col = _LANE_COLORS[n % len(_LANE_COLORS)]
        y_top = top + n * lane_h + 6
        y_bot = top + (n + 1) * lane_h - 8
        sc.text(6, (y_top + y_bot) / 2 - 3, ct.fit(ct.clean_text(s["name"].split(".")[-1], 40), left - 14), ct.BLACK, 1)
        segs: list[tuple[int, str | None]] = []
        before = (s.get("value_before") or {}).get("v")
        if before is not None:
            segs.append((ta, before))
        for c in s["changes"]:
            segs.append((c["t"], c["v"]))
        segs.sort(key=lambda t: t[0])
        scalar = s["width"] == 1
        prev_y = None
        for i, (t, v) in enumerate(segs):
            te = segs[i + 1][0] if i + 1 < len(segs) else tb
            xa, xb = X(t), X(te)
            if scalar:
                if v in ("0", "1"):
                    y = y_top if v == "1" else y_bot
                    sc.line(xa, y, max(xb, xa + 1), y, col, 2)
                    if prev_y is not None and prev_y != y:
                        sc.line(xa, y_top, xa, y_bot, col, 1)
                    prev_y = y
                else:
                    sc.rect(xa, y_top, max(xb - xa, 1), y_bot - y_top, (230, 150, 150))
                    prev_y = None
            else:
                wpx = xb - xa
                if wpx < 1.5:
                    sc.line(xa, y_top, xa, y_bot, ct.AXIS, 1)
                    continue
                sc.line(xa, y_top, xb, y_top, col, 1)
                sc.line(xa, y_bot, xb, y_bot, col, 1)
                sc.line(xa, y_top, xa, y_bot, col, 1)
                sc.line(xb, y_top, xb, y_bot, col, 1)
                lab = ("0x%X" % int(v, 2)) if v and set(v) <= {"0", "1"} else ct.clean_text(v, 12)
                if wpx > 20:
                    sc.text(xa + 3, (y_top + y_bot) / 2 - 3, ct.fit(lab, wpx - 6), ct.BLACK, 1)
    return ct.render_svg(sc) if fmt == "svg" else ct.render_png(sc)


def vcd_plot(a: dict) -> dict:
    p = _vcd_path(a)
    names = a.get("signals")
    if not isinstance(names, list) or not names or len(names) > 8:
        raise HwError("signals: give 1 to 8 signal names to plot (use vcd_read with action 'signals' to list them)")
    fmt = a.get("format", "png")
    size = a.get("size", "medium")
    if fmt not in ("png", "svg"):
        raise HwError("format must be png or svg")
    if size not in _PLOT_SIZES:
        raise HwError("size must be small, medium or large")
    req = {"action": "changes", "signals": names, "t_start": a.get("t_start", 0)}
    if a.get("t_end") not in (None, ""):
        req["t_end"] = a["t_end"]
    try:
        res = vcd.run_isolated(os.fspath(p), req)
    except vcd.VcdError as e:
        raise HwError(str(e)) from None
    tb = res.get("t_end")
    if tb is None:
        tb = max([c["t"] for s in res["signals"] for c in s["changes"]] + [res["t_start"] + 1, res["last_time_in_file"]])
        res["t_end"] = tb
    if tb <= res["t_start"]:
        res["t_end"] = res["t_start"] + 1
    for s in res["signals"]:
        s["name"] = _clean_str(s["name"], 120)
        s["changes"] = [{"t": c["t"], "v": c["v"]} for c in s["changes"]]
    title = ct.clean_text(a.get("title") or p.stem, 60)
    try:
        data = _plot(res, title, fmt, size)
        ref = artifacts.write_artifact(fmt, a.get("name") or p.stem, data)
        path = str(artifacts.artifact_path(ref))
    except artifacts.ArtifactError as e:
        raise HwError(f"could not save the plot: {e}") from None
    except (ct.ChartError, ValueError, OverflowError, MemoryError) as e:
        raise HwError(f"could not draw the waveform ({type(e).__name__})") from None
    notes = [f"{s['name']}: {s['total_changes'] - len(s['changes'])} later changes not drawn (10k cap)"
             for s in res["signals"] if s.get("truncated")]
    out = {"artifact": ref.ref, "path": path, "kind": fmt, "size_bytes": ref.size, "signals": [s["name"] for s in res["signals"]],
           "t_start": res["t_start"], "t_end": res["t_end"], "timescale": res.get("timescale"), "notes": notes}
    return _finish(out, p, ())


# =====================================================================================================================
# Registration
# =====================================================================================================================
_PATH_DOC = "Path of the file inside the file sandbox (full path; no network/UNC paths)."
TOOL_DEFINITIONS = [
    {"type": "function", "function": {
        "name": "vcd_read",
        "description": "Read a simulation waveform (.vcd, from Icarus Verilog / Vivado / Verilator) and answer questions about it: "
                       "action 'signals' lists the signals (optional name filter); 'value_at' gives the value of signals at a time; "
                       "'changes' lists value changes in a time window (max 10000 per signal); 'edges' counts rising/falling edges "
                       "and the clock period of a 1-bit signal; 'assert' checks a simple property of one signal in a window "
                       "(expect always/never/eventually equal to a value, or stable). Use it for 'what is led_wake at 2us in "
                       "wave.vcd', 'did the wake signal ever go high', 'how many clock edges'. Times are tick numbers or like '50ns'. "
                       "Read-only; large files are parsed in a limited helper process.",
        "parameters": {"type": "object", "properties": {
            "path": {"type": "string", "description": _PATH_DOC},
            "action": {"type": "string", "enum": list(vcd.ACTIONS), "description": "Default: signals."},
            "signals": {"type": "array", "items": {"type": "string"},
                        "description": "Signal names (full hierarchical name, or a unique short name), up to 32."},
            "signal": {"type": "string", "description": "Single signal for edges/assert."},
            "filter": {"type": "string", "description": "Substring filter for action 'signals'."},
            "time": {"type": ["integer", "string"], "description": "Time for value_at (ticks or like '2us')."},
            "t_start": {"type": ["integer", "string"]}, "t_end": {"type": ["integer", "string"]},
            "value": {"type": ["string", "integer"], "description": "Value for assert: 0, 1, x, z, 0b0101, 0x1F or decimal."},
            "expect": {"type": "string", "enum": ["always", "never", "eventually", "stable"]},
            "limit": {"type": "integer", "description": "Max signals listed (default 200)."}},
            "required": ["path"]}}},
    {"type": "function", "function": {
        "name": "vcd_plot",
        "description": "Draw a waveform picture (PNG, or SVG) of up to 8 signals from a .vcd simulation dump over a time window, "
                       "and save it as a NEW image in IRIS's artifacts folder; returns the artifact path. Use it for 'show me the "
                       "waveform of clk and led_wake'. Buses are drawn as labelled boxes, x/z as red bands.",
        "parameters": {"type": "object", "properties": {
            "path": {"type": "string", "description": _PATH_DOC},
            "signals": {"type": "array", "items": {"type": "string"}, "description": "1 to 8 signal names."},
            "t_start": {"type": ["integer", "string"]}, "t_end": {"type": ["integer", "string"]},
            "title": {"type": "string"}, "format": {"type": "string", "enum": ["png", "svg"]},
            "size": {"type": "string", "enum": list(_PLOT_SIZES)},
            "name": {"type": "string", "description": "Cosmetic file-name prefix."}},
            "required": ["path", "signals"]}}},
    {"type": "function", "function": {
        "name": "vivado_report_read",
        "description": "Read a Vivado report file (.rpt) from a synthesis or implementation run and turn it into rows: resource "
                       "utilization (LUTs, registers, BRAM, DSP with used/available/percent) and the timing summary (WNS, TNS, "
                       "WHS, whether constraints are met). Use it for 'did timing pass', 'how much of the FPGA does the "
                       "design use', 'what's the worst slack'. Optional 'match' filters rows by name or section.",
        "parameters": {"type": "object", "properties": {
            "path": {"type": "string", "description": _PATH_DOC},
            "match": {"type": "string", "description": "Only rows whose name/section contains this."},
            "max_rows": {"type": "integer", "description": "Default and maximum 200."}},
            "required": ["path"]}}},
    {"type": "function", "function": {
        "name": "vivado_runs",
        "description": "Summarise the history of Vivado builds in a folder (default hardware/vivado/out): one row per run with "
                       "its git commit (from the folder name or report text), status, WNS/WHS, LUT/FF/BRAM/DSP percent and "
                       "bitstream info, newest first. Use it for 'did the last FPGA build pass', 'compare my Vivado runs', "
                       "'which bitstream is for which commit'. Reads report files only; never runs Vivado.",
        "parameters": {"type": "object", "properties": {
            "path": {"type": "string", "description": "Folder holding run outputs or run sub-folders (default hardware/vivado/out)."},
            "limit": {"type": "integer", "description": "Runs to return (default 20, max 100)."}}}}},
    {"type": "function", "function": {
        "name": "bitstream_info",
        "description": "Read the header of a Xilinx .bit file: design name, FPGA part, build date and time, size, SHA-256 and "
                       "whether the payload length is consistent. Use it for 'what is in this bitstream', 'is this the "
                       "bitstream for the Basys 3', 'when was it built'. Read-only; never programs the board.",
        "parameters": {"type": "object", "properties": {"path": {"type": "string", "description": _PATH_DOC}},
                       "required": ["path"]}}},
    {"type": "function", "function": {
        "name": "xdc_lookup",
        "description": "Look up FPGA pin assignments in the project's XDC constraints file (default hardware/constraints/"
                       "basys3.xdc): which pin a port uses ('led_wake', 'i2s_bclk'), which port sits on a pin ('J1'), or what "
                       "a Basys 3 Pmod label means ('JA1' is pin J1). Returns port, pin, IO standard, whether the line is "
                       "commented out. Use it for 'which pin is JA1', 'where is the mic data wired', 'what is on pin L2'.",
        "parameters": {"type": "object", "properties": {
            "query": {"type": "string", "description": "Port name part, FPGA pin (J1) or Pmod label (JA1). Empty lists everything."},
            "path": {"type": "string", "description": "XDC file (default the project's basys3.xdc)."},
            "include_commented": {"type": "boolean", "description": "Also show commented-out assignments."},
            "max_rows": {"type": "integer"}}}}},
    {"type": "function", "function": {
        "name": "kicad_report_read",
        "description": "Read an existing KiCad DRC/ERC report (drc_report*.txt, .rpt or kicad-cli .json) into rows: rule, "
                       "message, severity and board positions, plus the declared violation counts and whether the board is clean. "
                       "Use it for 'is the PCB DRC clean', 'what DRC errors are left'. It does not run KiCad.",
        "parameters": {"type": "object", "properties": {
            "path": {"type": "string", "description": _PATH_DOC},
            "severity": {"type": "string", "enum": ["error", "warning", "info", "exclusion"]},
            "max_rows": {"type": "integer"}},
            "required": ["path"]}}},
    {"type": "function", "function": {
        "name": "bom_check",
        "description": "Check a bill-of-materials CSV (default the mic Pmod's hardware/pcb/iris_mic_pmod/bom.csv): groups parts by "
                       "value and footprint and flags missing manufacturer part numbers (MPN), missing values/footprints, "
                       "duplicate references, quantity vs reference-count mismatches and value/footprint that don't match the "
                       "reference type (a capacitor value on an R reference). Use it for 'is my BOM ready to order', 'check "
                       "the BOM for problems'. Read-only.",
        "parameters": {"type": "object", "properties": {
            "path": {"type": "string", "description": "BOM CSV (default the project's mic Pmod BOM)."},
            "max_rows": {"type": "integer"}}}}},
]
HW_TOOL_NAMES = frozenset(d["function"]["name"] for d in TOOL_DEFINITIONS)

for _n in sorted(HW_TOOL_NAMES - {"vcd_plot"}):
    policy_decl.declare(_n, policy_decl.ToolPolicy(
        policy="read_only", egress="local", domain="observe",
        runs_on="hub machine (reads one owner file inside the file sandbox)", result_taint="file"))
policy_decl.declare("vcd_plot", policy_decl.ToolPolicy(
    policy="gated", egress="local", domain="files_scratch",
    runs_on="hub machine (reads one VCD; writes one new image in the artifacts folder)", result_taint="file"))

_IMPL = {"vcd_read": vcd_read, "vcd_plot": vcd_plot, "vivado_report_read": vivado_report_read, "vivado_runs": vivado_runs,
         "bitstream_info": bitstream_info, "xdc_lookup": xdc_lookup, "kicad_report_read": kicad_report_read,
         "bom_check": bom_check}


def _run_sync(name: str, a: dict) -> dict:
    fn = _IMPL.get(name)
    if fn is None:
        return {"ok": False, "error": f"unknown hardware tool {name}"}
    try:
        return fn(a)
    except HwError as e:
        return {"ok": False, "error": _clean_str(str(e), 400)}
    except (vcd.VcdError, PermissionError) as e:
        return {"ok": False, "error": _clean_str(str(e), 400)}
    except (MemoryError, RecursionError, OverflowError):
        return {"ok": False, "error": "the file is too large or extreme to read"}
    except (OSError, ValueError, KeyError, IndexError, TypeError, AttributeError) as e:
        return {"ok": False, "error": f"could not read the file ({type(e).__name__})"}


async def run(name: str, args: dict, origin_device_id: str | None = None) -> dict:
    a = args if isinstance(args, dict) else {}
    try:
        return await asyncio.wait_for(asyncio.to_thread(_run_sync, name, a), TOOL_TIMEOUT_S)
    except asyncio.TimeoutError:
        return {"ok": False, "error": "reading the file took too long and was abandoned"}
