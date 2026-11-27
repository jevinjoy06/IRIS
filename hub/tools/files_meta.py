"""files_meta - read-only file METADATA tools (W1-a): file_find, recent_files, file_tail, file_diff, archive_list,
trash_list.

Same sandbox as file_read / file_search: every path goes through ``fileops._resolve`` (FILE_SYSTEM_ROOT confinement,
traversal, UNC / device prefixes, ADS, reserved device names, 8.3 aliases, symlink escape) and secret stores
(``file_system.is_protected``) are never listed, read or diffed. Walks skip links / junctions, dot-directories and the
usual cache folders, with a wall-clock and entry budget, and always say why they stopped.

Nothing here writes, extracts or follows a link. ``archive_list`` reads only the archive's directory (zip central
directory / tar headers with a decompression budget), never entry data, so a zip bomb is reported (declared sizes and
ratio) but not expanded. File and archive NAMES are third-party text: they are escaped for control / bidi characters and
the result is marked untrusted (``file``, or ``private`` for downloads / documents, as ``file_system.untrusted_source``
decides). ``trash_list`` reads the Recycle Bin through an injectable reader (``set_trash_reader``) and only reports items
whose original path was inside FILE_SYSTEM_ROOT.
"""
from __future__ import annotations

import asyncio
import difflib
import fnmatch
import heapq
import lzma
import os
import stat as _stat
import struct
import tarfile
import time
import zipfile
from collections import deque
from datetime import datetime
from pathlib import Path
from typing import Callable, Iterator

from hub.tools import file_search, file_system, fileops, policy_decl

MAX_SECONDS = 15.0
MAX_ENTRIES = 50_000
MATCH_CAP = 2_000
LIMIT_DEFAULT = 50
LIMIT_MAX = 200
TAIL_LINES_DEFAULT = 50
TAIL_LINES_MAX = 500
TAIL_READ_BYTES = 256 * 1024
TAIL_LINE_CHARS = 2_000
TAIL_OUT_CHARS = 40_000
DIFF_FILE_BYTES = 512 * 1024
DIFF_OUT_LINES = 400
DIFF_OUT_CHARS = 40_000
DIFF_LINE_CHARS = 500
ARCHIVE_ENTRIES_DEFAULT = 200
ARCHIVE_ENTRIES_MAX = 1_000
ARCHIVE_SCAN_ENTRIES = 100_000          # entries counted/examined before giving up
ZIP64_MAX_FILE = 64 * 1024 * 1024       # a zip64 directory cannot be sized up front: only small archives
ZIP_DIR_MAX = 16 * 1024 * 1024          # central directory bytes we are willing to parse
TAR_DECOMPRESS_BUDGET = 512 * 1024 * 1024
TAR_SECONDS = 10.0
MAX_HEADER_READ = 1024 * 1024           # largest single read the tar header walk may request (long names, PAX)
XZ_MEMLIMIT = 96 * 1024 * 1024          # refuse xz/lzma streams whose decoder needs more (dictionary bombs)
NAME_CHARS = 200
SUSPICIOUS_RATIO = 200
TRASH_LIMIT_DEFAULT = 50
BIN_MARKS = frozenset({"*", "?"})


class _Stop(Exception):
    """Internal: a budget ran out."""


# ------------------------------------------------------------------ helpers
_BIDI_AND_INVISIBLE = frozenset(
    list(range(0x200B, 0x2010)) + list(range(0x202A, 0x202F)) + list(range(0x2060, 0x2070)) + [0xFEFF, 0x061C, 0x180E])


def _safe_name(s: object, limit: int = NAME_CHARS) -> str:
    """Render an untrusted name inertly: control, bidi-override and zero-width characters become \\uXXXX / \\xNN."""
    out = []
    for ch in str(s):
        o = ord(ch)
        if o < 0x20 or o == 0x7F or 0x80 <= o < 0xA0 or o in _BIDI_AND_INVISIBLE or 0xD800 <= o <= 0xDFFF:
            out.append(f"\\x{o:02x}" if o < 0x100 else f"\\u{o:04x}")
        else:
            out.append(ch)
    t = "".join(out)
    return t if len(t) <= limit else t[: limit - 3] + "..."


def _int(v: object, default: int, lo: int, hi: int) -> int:
    try:
        n = int(v) if v not in (None, "") else default
    except (TypeError, ValueError):
        n = default
    return max(lo, min(n, hi))


def _num(v: object) -> float | None:
    if v in (None, ""):
        return None
    try:
        f = float(v)
    except (TypeError, ValueError):
        raise fileops.OpError(f"not a number: {_safe_name(v, 40)}") from None
    if f != f or f in (float("inf"), float("-inf")) or f < 0:
        raise fileops.OpError(f"invalid number: {_safe_name(v, 40)}")
    return f


def _when(v: object, what: str) -> float | None:
    """ISO date / datetime (local time when naive) -> epoch seconds."""
    if v in (None, ""):
        return None
    try:
        return datetime.fromisoformat(str(v).strip()).timestamp()
    except (ValueError, OverflowError, OSError):
        raise fileops.OpError(f"{what} must be an ISO date like 2026-11-21 or 2026-11-21T09:30") from None


def _iso(ts: float) -> str:
    try:
        return datetime.fromtimestamp(ts).isoformat(timespec="seconds")
    except (ValueError, OverflowError, OSError):
        return ""


def _rel(p: Path) -> str:
    root = file_system._ALLOWED_ROOT
    try:
        parts = p.relative_to(root).parts
    except ValueError:
        parts = p.parts
    return "/".join(_safe_name(x) for x in parts) or "."


def _is_link(e: os.DirEntry) -> bool:
    try:
        return e.is_symlink() or bool(getattr(e, "is_junction", lambda: False)())
    except OSError:
        return True


def _resolve_base(path: object) -> Path:
    if path in (None, ""):
        return file_system._ALLOWED_ROOT
    return fileops._resolve(path)


def _mark(out: dict, p_sources: "list[str | None]") -> dict:
    """Mark ``out`` untrusted; private beats file. ``None`` sources (IRIS-written) are ignored only if ALL are None."""
    srcs = [s for s in p_sources if s]
    if not srcs:
        return out
    return file_system.mark_untrusted_file(out, "private" if "private" in srcs else "file")


def _scan(base: Path, deadline: float, max_entries: int, stats: dict) -> Iterator[tuple[Path, bool, os.stat_result]]:
    """Breadth-first walk below ``base`` (never through links), yielding (path, is_dir, lstat). Sets stats['stopped']."""
    queue: deque[Path] = deque([base])
    while queue:
        d = queue.popleft()
        stats["dirs"] += 1
        try:
            entries = sorted(os.scandir(d), key=lambda e: e.name.lower())
        except OSError:
            stats["unreadable"] += 1
            continue
        for e in entries:
            if time.monotonic() > deadline:
                stats["stopped"] = "the time limit ran out"
                return
            if stats["entries"] >= max_entries:
                stats["stopped"] = f"the {max_entries}-entry limit was reached"
                return
            stats["entries"] += 1
            try:
                if _is_link(e):
                    continue
                p = Path(e.path)
                if file_system.is_protected(p):
                    continue
                st = e.stat(follow_symlinks=False)
                if e.is_dir(follow_symlinks=False):
                    low = e.name.lower()
                    if low not in file_search.SKIP_DIRS and not low.startswith("."):
                        queue.append(p)
                        yield p, True, st
                elif e.is_file(follow_symlinks=False):
                    yield p, False, st
            except OSError:
                stats["unreadable"] += 1


def _new_stats() -> dict:
    return {"dirs": 0, "entries": 0, "unreadable": 0, "stopped": None}


def _scope_summary(stats: dict, shown: int, noun: str, extra: str = "") -> str:
    s = f"Looked at {stats['entries']} entries in {stats['dirs']} folders; "
    s += "covered everything in scope" if not stats["stopped"] else f"INCOMPLETE: stopped because {stats['stopped']}"
    if stats["unreadable"]:
        s += f"; {stats['unreadable']} unreadable"
    return s + f". {shown} {noun}.{extra}"


def _err(e: Exception) -> dict:
    if isinstance(e, fileops.OpError):
        return {"ok": False, "error": str(e)}
    if isinstance(e, PermissionError):
        return {"ok": False, "error": f"permission denied: {_safe_name(e, 160)}"}
    return {"ok": False, "error": f"{type(e).__name__}: {_safe_name(e, 160)}"}


# ------------------------------------------------------------------ file_find
def file_find(pattern: object = "", path: object = "", kind: object = "any", min_size: object = None,
              max_size: object = None, modified_within_days: object = None, modified_after: object = None,
              modified_before: object = None, limit: object = LIMIT_DEFAULT, sort: object = "modified",
              *, max_seconds: float | None = None, max_entries: int | None = None) -> dict:
    """Find files / folders by name (substring or glob), kind, size and modified time. Reads no file content."""
    base = _resolve_base(path)
    if not base.exists():
        raise fileops.OpError(f"path not found: {_safe_name(path, 80)}")
    kind = str(kind or "any").strip().lower()
    if kind not in ("any", "file", "dir"):
        raise fileops.OpError("kind must be any, file or dir")
    sort = str(sort or "modified").strip().lower()
    if sort not in ("modified", "name", "size"):
        raise fileops.OpError("sort must be modified, name or size")
    lo, hi = _num(min_size), _num(max_size)
    after, before = _when(modified_after, "modified_after"), _when(modified_before, "modified_before")
    days = _num(modified_within_days)
    if days is not None:
        after = max(after or 0.0, time.time() - days * 86400.0)
    limit = _int(limit, LIMIT_DEFAULT, 1, LIMIT_MAX)
    pat = str(pattern or "").strip().casefold()
    glob = any(c in pat for c in BIN_MARKS) or "[" in pat
    if len(pat) > 200:
        raise fileops.OpError("pattern is too long")

    def name_ok(name: str) -> bool:
        if not pat:
            return True
        n = name.casefold()
        return fnmatch.fnmatchcase(n, pat) if glob else pat in n

    stats = _new_stats()
    deadline = time.monotonic() + (MAX_SECONDS if max_seconds is None else max_seconds)
    found: list[tuple[Path, bool, os.stat_result]] = []
    capped = False
    candidates = [(base, base.is_dir(), base.stat())] if base.is_file() else _scan(
        base, deadline, MAX_ENTRIES if max_entries is None else max_entries, stats)
    for p, is_dir, st in candidates:
        if (kind == "file" and is_dir) or (kind == "dir" and not is_dir) or not name_ok(p.name):
            continue
        if not is_dir and ((lo is not None and st.st_size < lo) or (hi is not None and st.st_size > hi)):
            continue
        if is_dir and (lo is not None or hi is not None):
            continue
        if (after is not None and st.st_mtime < after) or (before is not None and st.st_mtime > before):
            continue
        found.append((p, is_dir, st))
        if len(found) >= MATCH_CAP:
            capped = True
            stats["stopped"] = stats["stopped"] or f"the {MATCH_CAP}-match limit was reached"
            break
    if sort == "name":
        found.sort(key=lambda t: str(t[0]).casefold())
    elif sort == "size":
        found.sort(key=lambda t: -t[2].st_size)
    else:
        found.sort(key=lambda t: -t[2].st_mtime)
    shown = found[:limit]
    rows = [{"path": _rel(p), "type": "dir" if d else "file", "size": None if d else st.st_size,
             "modified": _iso(st.st_mtime)} for p, d, st in shown]
    more = f" {len(found) - len(shown)} more matched than are shown (raise limit or narrow the search)." if len(found) > len(shown) else ""
    out = {"ok": True, "scope": _rel(base), "matches": rows, "match_count": len(found), "shown": len(rows),
           "complete": not stats["stopped"] and not capped, "stopped_because": stats["stopped"],
           "summary": _scope_summary(stats, len(found), "match(es)", more
                                     + " File CONTENTS were not read (names, sizes and dates only)."
                                     + ("" if found or not stats["stopped"] else " Absence of matches is NOT confirmed."))}
    return _mark(out, [file_system.untrusted_source(p) or "file" for p, _d, _s in shown] if rows else [])


# ------------------------------------------------------------------ recent_files
_recent_reader: Callable[[], list[dict]] | None = None


def set_recent_reader(fn: "Callable[[], list[dict]] | None") -> None:
    """Test seam: ``fn() -> [{"name": str, "opened": epoch_seconds}]`` replaces the Windows Recent folder listing."""
    global _recent_reader
    _recent_reader = fn


def _lnk_target(path: str) -> str | None:
    """Local target path of a Windows .lnk (ShellLink LinkInfo), or None when it cannot be read. Parsed by hand,
    never by launching or resolving the shortcut."""
    try:
        with open(path, "rb") as fh:
            data = fh.read(65536)
        if len(data) < 76 or struct.unpack("<I", data[:4])[0] != 0x4C:
            return None
        flags = struct.unpack("<I", data[20:24])[0]
        pos = 76
        if flags & 0x1:                                       # HasLinkTargetIDList
            pos += 2 + struct.unpack("<H", data[pos:pos + 2])[0]
        if not flags & 0x2:                                   # no LinkInfo: target unknown
            return None
        li = data[pos:]
        size, hdr, li_flags = struct.unpack("<III", li[:12])
        if size > len(li) or not li_flags & 0x1:
            return None
        off = struct.unpack("<I", li[16:20])[0]
        if hdr >= 0x24 and len(li) >= 36:
            uoff = struct.unpack("<I", li[28:32])[0]
            raw = li[uoff:size]
            end = next((i for i in range(0, len(raw) - 1, 2) if raw[i:i + 2] == b"\x00\x00"), len(raw) - len(raw) % 2)
            base_s = raw[:end].decode("utf-16-le", errors="replace")
        else:
            base_s = li[off:size].split(b"\x00", 1)[0].decode("mbcs" if os.name == "nt" else "latin-1", errors="replace")
        return base_s or None
    except (OSError, struct.error, ValueError, IndexError):
        return None


def _default_recent_reader() -> list[dict]:
    """Names (never contents, never shortcut targets) from the Windows Recent folder; empty elsewhere."""
    appdata = os.environ.get("APPDATA")
    if os.name != "nt" or not appdata:
        return []
    d = Path(appdata) / "Microsoft" / "Windows" / "Recent"
    out = []
    try:
        with os.scandir(d) as it:
            for e in it:
                if e.name.lower().endswith(".lnk") and not _is_link(e):
                    out.append({"name": e.name[:-4], "opened": e.stat(follow_symlinks=False).st_mtime,
                                "target": _lnk_target(e.path)})       # None = unknown: dropped by recent_files
    except OSError:
        return []
    return out


def _recent_allowed(r: dict) -> bool:
    """A 'recently opened' name is shown only when it is inside the sandbox root and not a protected/secret file.
    The shortcut target is compared textually (drive first): other drives are never resolved or touched."""
    name = str(r.get("name", ""))
    if "target" in r:
        target = r["target"]
        if not isinstance(target, str) or not target:
            return False                                     # target unknown: cannot prove it is inside the root
        root = file_system._ALLOWED_ROOT
        if os.path.splitdrive(target)[0].lower() != os.path.splitdrive(str(root))[0].lower():
            return False
        try:
            norm = Path(os.path.normpath(target))
            norm.relative_to(root)
        except (ValueError, OSError):
            return False
        return not file_system.is_protected(norm)
    return not file_system.is_protected(Path(name))         # name-only source (test seam)


def recent_files(path: object = "", days: object = 7, limit: object = 30, include_opened: object = True,
                 *, max_seconds: float | None = None, max_entries: int | None = None) -> dict:
    """Files modified recently under a folder (newest first), plus the names Windows lists as recently opened."""
    base = _resolve_base(path)
    if not base.is_dir():
        raise fileops.OpError(f"not a folder: {_safe_name(path, 80)}")
    days_f = _num(days if days not in (None, "") else 7) or 7.0
    days_f = min(days_f, 365.0)
    limit = _int(limit, 30, 1, 100)
    cutoff = time.time() - days_f * 86400.0
    stats = _new_stats()
    deadline = time.monotonic() + (MAX_SECONDS if max_seconds is None else max_seconds)
    heap: list[tuple[float, int, Path, int]] = []
    seq = total = 0
    for p, is_dir, st in _scan(base, deadline, MAX_ENTRIES if max_entries is None else max_entries, stats):
        if is_dir or st.st_mtime < cutoff:
            continue
        total += 1
        seq += 1
        item = (st.st_mtime, seq, p, st.st_size)
        if len(heap) < limit:
            heapq.heappush(heap, item)
        else:
            heapq.heappushpop(heap, item)
    top = sorted(heap, reverse=True)
    rows = [{"path": _rel(p), "size": size, "modified": _iso(m)} for m, _s, p, size in top]
    opened: list[dict] = []
    flag = include_opened not in (False, 0, "false", "False", "0", "no")
    if flag:
        try:
            raw = (_recent_reader or _default_recent_reader)() or []
        except Exception:  # noqa: BLE001 - an unreadable Recent folder just means no extra rows
            raw = []
        items = []
        for r in raw:
            try:
                if r.get("opened", 0) >= cutoff and _recent_allowed(r):
                    items.append((float(r["opened"]), str(r["name"])))
            except (AttributeError, KeyError, TypeError, ValueError):
                continue
        items.sort(reverse=True)
        opened = [{"name": _safe_name(n), "opened": _iso(t)} for t, n in items[:limit]]
    out = {"ok": True, "scope": _rel(base), "days": days_f, "files": rows, "modified_count": total, "recently_opened": opened,
           "complete": not stats["stopped"], "stopped_because": stats["stopped"],
           "summary": _scope_summary(stats, total, f"file(s) modified in the last {days_f:g} day(s)",
                                     " Names, sizes and dates only; no file content was read.")}
    return _mark(out, [file_system.untrusted_source(p) or "file" for _m, _s, p, _z in top] + (["file"] if opened else []))


# ------------------------------------------------------------------ file_tail / file_diff
def _open_regular(p: Path):
    """Open a regular file read-only; refuse folders, devices and pipes (checked on the open handle, no TOCTOU)."""
    try:
        if not _stat.S_ISREG(p.stat().st_mode):
            raise fileops.OpError(f"not a regular file: {_safe_name(p.name)}")
    except OSError as e:
        raise fileops.OpError(f"cannot read {_safe_name(p.name)}: {type(e).__name__}") from None
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(p, flags)
    except OSError as e:
        raise fileops.OpError(f"cannot read {_safe_name(p.name)}: {type(e).__name__}") from None
    try:
        if not _stat.S_ISREG(os.fstat(fd).st_mode):
            raise fileops.OpError(f"not a regular file: {_safe_name(p.name)}")
        return os.fdopen(fd, "rb")
    except BaseException:
        os.close(fd)
        raise


def _text_file(raw: object, what: str) -> Path:
    p = fileops._resolve(raw, what)
    if file_system.is_protected(p):          # _safe_path already refuses; belt and braces for aliases
        raise fileops.OpError(f"{what} is a protected location (credentials/startup); not read")
    if p.suffix.lower() in file_search.BINARY_EXTS or p.suffix.lower() in file_system.doc_text.DOC_EXTS:
        raise fileops.OpError(f"{_safe_name(p.name)} is a binary or document format; use file_read for documents")
    return p


def _decode_text(data: bytes, name: str) -> str:
    if b"\x00" in data[:8192]:
        raise fileops.OpError(f"{_safe_name(name)} looks binary (NUL bytes); not shown")
    if data[:2] in (b"\xff\xfe", b"\xfe\xff"):
        raise fileops.OpError(f"{_safe_name(name)} is UTF-16; not supported here (use file_read)")
    return data.decode("utf-8", errors="replace")


def file_tail(path: object, lines: object = TAIL_LINES_DEFAULT) -> dict:
    """Last N lines of a text / log file. Reads at most the final 256 KB; long lines and total output are capped."""
    p = _text_file(path, "path")
    n = _int(lines, TAIL_LINES_DEFAULT, 1, TAIL_LINES_MAX)
    with _open_regular(p) as f:
        size = os.fstat(f.fileno()).st_size
        start = max(0, size - TAIL_READ_BYTES)
        f.seek(start)
        data = f.read(TAIL_READ_BYTES + 1)[:TAIL_READ_BYTES]
    text = _decode_text(data, p.name)
    all_lines = text.splitlines()
    if start > 0 and all_lines:
        all_lines = all_lines[1:]            # first line is probably cut in the middle
    picked = all_lines[-n:]
    clipped = False
    shown: list[str] = []
    for ln in picked:
        if len(ln) > TAIL_LINE_CHARS:
            ln, clipped = ln[:TAIL_LINE_CHARS] + " ...[line cut]", True
        shown.append(ln)
    body = "\n".join(shown)
    if len(body) > TAIL_OUT_CHARS:
        body, clipped = body[-TAIL_OUT_CHARS:], True
    from hub import logs
    body = logs.redact_output(logs.sanitize(body))
    out = {"ok": True, "path": _rel(p), "size": size, "lines_returned": len(shown), "content": body,
           "truncated": clipped, "from_start": start == 0 and len(all_lines) <= n}
    src = file_system.untrusted_source(p)
    return file_system.mark_untrusted_file(out, src) if src else out


def _read_text_lines(p: Path) -> list[str]:
    with _open_regular(p) as f:
        data = f.read(DIFF_FILE_BYTES + 1)
    if len(data) > DIFF_FILE_BYTES:
        raise fileops.OpError(f"{_safe_name(p.name)} is over {DIFF_FILE_BYTES // 1024} KB; too large to diff here")
    return _decode_text(data, p.name).splitlines()


def file_diff(path_a: object, path_b: object, context: object = 3) -> dict:
    """Unified diff of two text files (each at most 512 KB); output capped by lines and characters."""
    a, b = _text_file(path_a, "path_a"), _text_file(path_b, "path_b")
    ctx = _int(context, 3, 0, 10)
    la, lb = _read_text_lines(a), _read_text_lines(b)
    diff = difflib.unified_diff(la, lb, fromfile=_rel(a), tofile=_rel(b), lineterm="", n=ctx)
    out_lines: list[str] = []
    total_chars = 0
    truncated = False
    for ln in diff:
        if len(out_lines) >= DIFF_OUT_LINES or total_chars >= DIFF_OUT_CHARS:
            truncated = True
            break
        if len(ln) > DIFF_LINE_CHARS:
            ln = ln[:DIFF_LINE_CHARS] + " ...[line cut]"
        out_lines.append(ln)
        total_chars += len(ln) + 1
    from hub import logs
    body = logs.redact_output(logs.sanitize("\n".join(out_lines)))
    out = {"ok": True, "path_a": _rel(a), "path_b": _rel(b), "identical": not out_lines, "diff": body,
           "truncated": truncated,
           "summary": "The files are identical." if not out_lines else
           f"{sum(1 for x in out_lines if x[:1] == '+' and x[:3] != '+++')} line(s) added, "
           f"{sum(1 for x in out_lines if x[:1] == '-' and x[:3] != '---')} removed" + (" (diff output truncated)." if truncated else ".")}
    srcs = [file_system.untrusted_source(a), file_system.untrusted_source(b)]
    return _mark(out, srcs)


# ------------------------------------------------------------------ archive_list
def _zip_directory_ok(f, size: int) -> int:
    """Read only the end-of-central-directory record and return the declared entry count (refuse monster directories)."""
    tail = min(size, 66_000)
    f.seek(size - tail)
    buf = f.read(tail)
    i = buf.rfind(b"PK\x05\x06")
    if i < 0 or len(buf) - i < 22:
        raise fileops.OpError("not a valid zip file (no end-of-central-directory record)")
    _sig, _d, _dcd, _n_disk, n_total, cd_size, _cd_off, _clen = struct.unpack("<4s4H2LH", buf[i:i + 22])
    if n_total == 0xFFFF or cd_size == 0xFFFFFFFF:
        if size > ZIP64_MAX_FILE:
            raise fileops.OpError("zip64 archive too large to list safely here (its entry count is not known up front)")
        return -1
    if cd_size > ZIP_DIR_MAX or n_total > ARCHIVE_SCAN_ENTRIES:
        raise fileops.OpError(f"archive has too many entries ({n_total}) to list; refusing")
    return n_total


def _name_flags(name: str) -> list[str]:
    flags = []
    n = name.replace("\\", "/")
    if "\x00" in name or not name:
        flags.append("invalid_name")
    if n.startswith("/") or (len(n) > 1 and n[1] == ":") or n.startswith("//"):
        flags.append("absolute_path")
    if any(part == ".." for part in n.split("/")):
        flags.append("path_traversal")
    if "\\" in name:
        flags.append("backslash")
    if ":" in name:
        flags.append("colon")
    return flags


def _zip_list(p: Path, cap: int) -> dict:
    with _open_regular(p) as f:
        size = os.fstat(f.fileno()).st_size
        declared = _zip_directory_ok(f, size)
        f.seek(0)
        try:
            zf = zipfile.ZipFile(f)
        except (zipfile.BadZipFile, OSError, ValueError, NotImplementedError, OverflowError) as e:
            raise fileops.OpError(f"not a readable zip file ({type(e).__name__})") from None
        with zf:
            infos = zf.infolist()
    n_all = len(infos)
    if n_all > ARCHIVE_SCAN_ENTRIES:
        raise fileops.OpError(f"archive has too many entries ({n_all}) to list; refusing")
    total_unc = sum(max(0, i.file_size) for i in infos)
    total_cmp = sum(max(0, i.compress_size) for i in infos)
    rows = []
    for i in infos[:cap]:
        row = {"name": _safe_name(i.filename), "type": "dir" if i.is_dir() else "file", "size": i.file_size,
               "compressed": i.compress_size, "modified": datetime(*i.date_time).isoformat(timespec="seconds") if i.date_time[0] >= 1980 and 1 <= i.date_time[1] <= 12 and 1 <= i.date_time[2] <= 31 else ""}
        fl = _name_flags(i.filename)
        if i.flag_bits & 0x1:
            fl.append("encrypted")
        if (i.external_attr >> 16) & 0o170000 == 0o120000:
            fl.append("symlink")
        if i.compress_size and i.file_size / max(i.compress_size, 1) > SUSPICIOUS_RATIO and i.file_size > 1024 * 1024:
            fl.append("high_ratio")
        if fl:
            row["flags"] = fl
        rows.append(row)
    all_flags = sorted({fl for i in infos[:ARCHIVE_SCAN_ENTRIES] for fl in _name_flags(i.filename)})
    return {"format": "zip", "entries": rows, "entry_count": n_all, "total_uncompressed": total_unc,
            "total_compressed": total_cmp, "complete": n_all <= cap, "unsafe_names": all_flags,
            "bomb_suspected": bool(total_cmp and total_unc / max(total_cmp, 1) > SUSPICIOUS_RATIO and total_unc > fileops.MAX_EXTRACT_BYTES // 10)}


class _XzStream:
    """Minimal forward-only xz reader on ``lzma.LZMADecompressor(memlimit=...)``: ``lzma.LZMAFile`` has no memlimit,
    so an xz header declaring a multi-GB dictionary would be honoured. Output is bounded per call."""

    def __init__(self, raw, memlimit: int = XZ_MEMLIMIT) -> None:
        import lzma
        self._lzma, self._raw, self._memlimit = lzma, raw, memlimit
        self._dec = lzma.LZMADecompressor(format=lzma.FORMAT_XZ, memlimit=memlimit)
        self._pos = 0

    def read(self, n: int = -1) -> bytes:
        if n is None or n < 0:
            raise _Stop()
        out = bytearray()
        try:
            while len(out) < n:
                if self._dec.eof:                              # next concatenated stream, if any
                    rest = self._dec.unused_data
                    if not rest:
                        rest = self._raw.read(65536)
                        if not rest:
                            break
                    self._dec = self._lzma.LZMADecompressor(format=self._lzma.FORMAT_XZ, memlimit=self._memlimit)
                    chunk = self._dec.decompress(rest, n - len(out))
                elif self._dec.needs_input:
                    inp = self._raw.read(65536)
                    if not inp:
                        break
                    chunk = self._dec.decompress(inp, n - len(out))
                else:
                    chunk = self._dec.decompress(b"", n - len(out))
                out += chunk
        except self._lzma.LZMAError as e:
            if "memory" in str(e).lower():
                raise _Stop() from None                        # dictionary / memory bomb
            raise
        self._pos += len(out)
        return bytes(out)

    def tell(self) -> int:
        return self._pos

    def seek(self, pos: int, whence: int = 0):
        if whence == 1:
            pos += self._pos
        if whence not in (0, 1) or pos < self._pos:
            raise OSError("backward seek not supported")
        left = pos - self._pos
        while left > 0:
            got = self.read(min(left, 65536))
            if not got:
                break
            left -= len(got)
        return self._pos

    def close(self) -> None:
        pass

    @property
    def closed(self) -> bool:
        return False


class _Capped:
    """File proxy that charges every byte read OR skipped to a decompression budget (tar header walk of a .gz bomb)."""

    def __init__(self, f, budget: int, deadline: float) -> None:
        self._f, self._left, self._deadline = f, budget, deadline

    def _charge(self, n: int) -> None:
        self._left -= n
        if self._left < 0 or time.monotonic() > self._deadline:
            raise _Stop()

    def read(self, n: int = -1):
        # A tar header walk only ever reads 512-byte blocks and GNU/PAX extended-header payloads whose size is
        # DECLARED BY THE ARCHIVE. Refuse oversized/unbounded reads BEFORE touching the stream, so a header that
        # claims 1.2 GB can neither allocate it nor decompress it; then clamp to what is left of the budget.
        if n is None or n < 0 or n > MAX_HEADER_READ or n > self._left:
            raise _Stop()
        data = self._f.read(n)
        self._charge(len(data))
        return data

    def seek(self, pos: int, whence: int = 0):
        cur = self._f.tell()
        target = pos if whence == 0 else cur + pos if whence == 1 else None
        if target is not None and target > cur:
            self._charge(target - cur)       # before the (possibly decompressing) skip happens
        return self._f.seek(pos, whence)

    def tell(self) -> int:
        return self._f.tell()

    def close(self) -> None:
        self._f.close()

    @property
    def closed(self) -> bool:
        return self._f.closed

    def __getattr__(self, name: str):
        return getattr(self._f, name)


_TAR_ERRORS = (tarfile.TarError, OSError, EOFError, ValueError, lzma.LZMAError)
_TAR_KINDS = {tarfile.REGTYPE: "file", tarfile.AREGTYPE: "file", tarfile.DIRTYPE: "dir", tarfile.SYMTYPE: "symlink",
              tarfile.LNKTYPE: "hardlink", tarfile.CHRTYPE: "device", tarfile.BLKTYPE: "device", tarfile.FIFOTYPE: "fifo"}


def _tar_list(p: Path, cap: int) -> dict:
    deadline = time.monotonic() + TAR_SECONDS
    rows: list[dict] = []
    count = total = 0
    stopped = None
    flags_seen: set[str] = set()
    with _open_regular(p) as raw:
        magic = raw.read(6)
        raw.seek(0)
        if magic[:2] == b"\x1f\x8b":
            import gzip
            inner = gzip.GzipFile(fileobj=raw, mode="rb")
        elif magic[:3] == b"BZh":
            import bz2
            inner = bz2.BZ2File(raw, "rb")
        elif magic[:6] == b"\xfd7zXZ\x00":
            inner = _XzStream(raw)
        else:
            inner = raw
        capped = _Capped(inner, TAR_DECOMPRESS_BUDGET, deadline)
        try:
            tf = tarfile.open(fileobj=capped, mode="r:")
        except _Stop:
            raise fileops.OpError("archive expands too much to list safely") from None
        except _TAR_ERRORS as e:
            raise fileops.OpError(f"not a readable zip or tar archive ({type(e).__name__})") from None
        try:
            while True:
                try:
                    m = tf.next()
                except _Stop:
                    stopped = "the decompression or time budget ran out"
                    break
                except _TAR_ERRORS as e:
                    stopped = f"the archive is damaged ({type(e).__name__})"
                    break
                if m is None:
                    break
                count += 1
                total += max(0, m.size) if m.isreg() else 0
                fl = _name_flags(m.name)
                flags_seen.update(fl)
                if m.issym() or m.islnk():
                    ln = m.linkname
                    lf = _name_flags(ln)
                    flags_seen.update("link_" + x for x in lf)
                    if lf:
                        fl.extend("link_" + x for x in lf)
                if m.isdev() or m.isfifo():
                    fl.append("special_file")
                    flags_seen.add("special_file")
                if count <= cap:
                    row = {"name": _safe_name(m.name), "type": _TAR_KINDS.get(m.type, "other"),
                           "size": m.size if m.isreg() else None,
                           "modified": _iso(m.mtime)}
                    if m.issym() or m.islnk():
                        row["link_target"] = _safe_name(m.linkname)
                    if fl:
                        row["flags"] = fl
                    rows.append(row)
                if count >= ARCHIVE_SCAN_ENTRIES:
                    stopped = f"the {ARCHIVE_SCAN_ENTRIES}-entry limit was reached"
                    break
        finally:
            try:
                tf.close()
            except Exception:  # noqa: BLE001 - closing a half-read stream may raise; nothing to recover
                pass
    return {"format": "tar", "entries": rows, "entry_count": count, "total_uncompressed": total,
            "complete": stopped is None and count <= cap, "stopped_because": stopped, "unsafe_names": sorted(flags_seen)}


def archive_list(path: object, max_entries: object = ARCHIVE_ENTRIES_DEFAULT) -> dict:
    """List the entries of a zip or tar archive WITHOUT extracting or decompressing any entry's data."""
    p = fileops._resolve(path)
    if file_system.is_protected(p):
        raise fileops.OpError("path is a protected location; not read")
    cap = _int(max_entries, ARCHIVE_ENTRIES_DEFAULT, 1, ARCHIVE_ENTRIES_MAX)
    with _open_regular(p) as f:
        magic = f.read(4)
    if magic[:2] == b"PK":
        info = _zip_list(p, cap)
    else:
        info = _tar_list(p, cap)
    unsafe = info["unsafe_names"]
    note = ("Nothing was extracted or decompressed. "
            + ("WARNING: some entry names are absolute, contain '..' or other unsafe parts (zip-slip); do not extract this archive. " if unsafe else "")
            + ("WARNING: the declared sizes look like a decompression bomb. " if info.get("bomb_suspected") else ""))
    if not info["complete"]:
        note += f"Showing {len(info['entries'])} of {info['entry_count']}{'+' if info.get('stopped_because') else ''} entries."
    out = {"ok": True, "path": _rel(p), "archive_size": p.stat().st_size, **info, "summary": note.strip()}
    return file_system.mark_untrusted_file(out, file_system.untrusted_source(p) or "file")


# ------------------------------------------------------------------ trash_list
_trash_reader: Callable[[], list[dict]] | None = None


def set_trash_reader(fn: "Callable[[], list[dict]] | None") -> None:
    """Test seam: ``fn() -> [{"name", "original_path", "size", "deleted_at" (epoch), "by_iris" (optional bool)}]``."""
    global _trash_reader
    _trash_reader = fn


def _filetime(v: int) -> float:
    return (v - 116444736000000000) / 10_000_000 if v else 0.0


def _parse_dollar_i(data: bytes) -> dict | None:
    """Recycle Bin '$I' metadata file (Windows 10+ version 2 or older version 1): original path, size, deletion time."""
    if len(data) < 24:
        return None
    version, size, ft = struct.unpack("<qqq", data[:24])
    if version == 2:
        if len(data) < 28:
            return None
        n = struct.unpack("<i", data[24:28])[0]
        if not 0 < n <= 32768 or len(data) < 28 + n * 2:
            return None
        path = data[28:28 + n * 2].decode("utf-16-le", errors="replace")
    elif version == 1:
        path = data[24:24 + 520].decode("utf-16-le", errors="replace")
    else:
        return None
    path = path.split("\x00", 1)[0]
    return {"original_path": path, "size": size, "deleted_at": _filetime(ft)} if path else None


def _default_trash_reader(bin_dir: Path | None = None, max_seconds: float | None = None,
                          max_entries: int | None = None) -> list[dict]:
    """Read $Recycle.Bin\\<sid>\\$I* metadata files of the system drive (read-only; items of other users are not
    accessible and are skipped). Bounded by the same time and entry budgets as the other walks."""
    if bin_dir is None:
        if os.name != "nt":
            return []
        bin_dir = Path(os.environ.get("SystemDrive", "C:") + "\\") / "$Recycle.Bin"
    deadline = time.monotonic() + (MAX_SECONDS if max_seconds is None else max_seconds)
    budget = MAX_ENTRIES if max_entries is None else max_entries
    seen = 0
    out: list[dict] = []
    try:
        sids = [e.path for e in os.scandir(bin_dir) if e.is_dir(follow_symlinks=False)]
    except OSError:
        return []
    for sid in sids:
        try:
            with os.scandir(sid) as it:
                for e in it:
                    seen += 1
                    if seen > budget or time.monotonic() > deadline:
                        return out
                    if not e.name.startswith("$I") or _is_link(e):
                        continue
                    try:
                        if e.stat(follow_symlinks=False).st_size > 33_000:
                            continue
                        with open(e.path, "rb") as fh:
                            meta = _parse_dollar_i(fh.read(33_000))
                    except OSError:
                        continue
                    if meta:
                        meta["name"] = Path(meta["original_path"]).name
                        out.append(meta)
        except OSError:
            continue
    return out


def trash_list(limit: object = TRASH_LIMIT_DEFAULT) -> dict:
    """List Recycle Bin items that were deleted from inside the allowed folder: IRIS-deleted first, newest first."""
    n = _int(limit, TRASH_LIMIT_DEFAULT, 1, LIMIT_MAX)
    try:
        raw = (_trash_reader or _default_trash_reader)() or []
    except Exception as e:  # noqa: BLE001 - the reader is OS glue; report, never crash
        return {"ok": False, "error": f"could not read the Recycle Bin ({type(e).__name__})"}
    root = file_system._ALLOWED_ROOT
    items: list[tuple[bool, float, dict]] = []
    for r in raw:
        try:
            orig = Path(os.path.normpath(str(r["original_path"])))
            orig.relative_to(root)
            if file_system.is_protected(orig):
                continue
        except (KeyError, TypeError, ValueError):
            continue
        try:
            ts = float(r.get("deleted_at") or 0)
            size = r.get("size")
            size = int(size) if size is not None else None
        except (TypeError, ValueError):
            ts, size = 0.0, None
        items.append((bool(r.get("by_iris")), ts, {
            "name": _safe_name(r.get("name") or orig.name), "original_path": _rel(orig), "size": size,
            "deleted_at": _iso(ts) if ts else "", "deleted_by_iris": bool(r.get("by_iris"))}))
    items.sort(key=lambda t: (not t[0], -t[1]))
    rows = [t[2] for t in items[:n]]
    out = {"ok": True, "items": rows, "item_count": len(items),
           "summary": f"{len(items)} Recycle Bin item(s) came from inside the allowed folder"
                      ". Read-only: nothing was restored or deleted."}
    return _mark(out, ["private"] if rows else [])      # names of deleted files: private, never counts of hidden ones


# ------------------------------------------------------------------ schemas / dispatch
_P = ("Path relative to FILE_SYSTEM_ROOT (the user's home folder), e.g. 'Documents/notes.txt'. Absolute paths inside the "
      "home folder also work.")
TOOL_DEFINITIONS = [
    {"type": "function", "function": {
        "name": "file_find",
        "description": "Find files or folders by NAME (substring or glob like '*.pdf'), size and modified time, without "
                       "reading any content ('what did I change today', 'big files in Downloads'). Read-only, time-budgeted; "
                       "says if the search was incomplete. Use file_search to look inside files.",
        "parameters": {"type": "object", "properties": {
            "pattern": {"type": "string", "description": "Name substring or glob (case-insensitive); empty = any name"},
            "path": {"type": "string", "description": _P + " Empty = home folder."},
            "kind": {"type": "string", "enum": ["any", "file", "dir"]},
            "min_size": {"type": "integer", "description": "Minimum size in bytes (files only)"},
            "max_size": {"type": "integer", "description": "Maximum size in bytes (files only)"},
            "modified_within_days": {"type": "number", "description": "Only items modified in the last N days"},
            "modified_after": {"type": "string", "description": "ISO date/time, e.g. 2026-11-01"},
            "modified_before": {"type": "string", "description": "ISO date/time"},
            "limit": {"type": "integer", "description": f"Rows to return (default {LIMIT_DEFAULT}, max {LIMIT_MAX})"},
            "sort": {"type": "string", "enum": ["modified", "name", "size"]}}, "required": []}}},
    {"type": "function", "function": {
        "name": "recent_files",
        "description": "Files changed recently under a folder (newest first) plus names Windows lists as recently opened "
                       "('what was I working on'). Read-only; names, sizes and dates only.",
        "parameters": {"type": "object", "properties": {
            "path": {"type": "string", "description": _P + " Empty = home folder."},
            "days": {"type": "number", "description": "How far back (default 7, max 365)"},
            "limit": {"type": "integer", "description": "Rows (default 30, max 100)"},
            "include_opened": {"type": "boolean", "description": "Also list the Windows Recent-folder names (default true)"}},
            "required": []}}},
    {"type": "function", "function": {
        "name": "file_tail",
        "description": "Show the last N lines of a text or log file (default 50, max 500; reads only the final 256 KB). "
                       "Read-only; secrets are masked and binary files are refused.",
        "parameters": {"type": "object", "properties": {
            "path": {"type": "string", "description": _P},
            "lines": {"type": "integer", "description": "How many lines (default 50, max 500)"}}, "required": ["path"]}}},
    {"type": "function", "function": {
        "name": "file_diff",
        "description": "Unified diff of two text files (each up to 512 KB). Read-only; output is capped and secrets are masked.",
        "parameters": {"type": "object", "properties": {
            "path_a": {"type": "string", "description": _P}, "path_b": {"type": "string", "description": _P},
            "context": {"type": "integer", "description": "Context lines around changes (default 3, max 10)"}},
            "required": ["path_a", "path_b"]}}},
    {"type": "function", "function": {
        "name": "archive_list",
        "description": "List what is inside a .zip or .tar/.tgz archive WITHOUT extracting it (names, sizes, dates; flags "
                       "unsafe names and decompression bombs). Read-only. Use zip_extract to unpack.",
        "parameters": {"type": "object", "properties": {
            "path": {"type": "string", "description": _P},
            "max_entries": {"type": "integer", "description": f"Entries to show (default {ARCHIVE_ENTRIES_DEFAULT}, max {ARCHIVE_ENTRIES_MAX})"}},
            "required": ["path"]}}},
    {"type": "function", "function": {
        "name": "trash_list",
        "description": "List what is in the Recycle Bin that was deleted from your home folder (IRIS-deleted first, newest "
                       "first) so you can say what can be recovered. Read-only: it restores nothing.",
        "parameters": {"type": "object", "properties": {
            "limit": {"type": "integer", "description": f"Rows (default {TRASH_LIMIT_DEFAULT}, max {LIMIT_MAX})"}}, "required": []}}},
]

_ARGS = {
    "file_find": lambda a: (a.get("pattern"), a.get("path"), a.get("kind"), a.get("min_size"), a.get("max_size"),
                            a.get("modified_within_days"), a.get("modified_after"), a.get("modified_before"),
                            a.get("limit", LIMIT_DEFAULT), a.get("sort")),
    "recent_files": lambda a: (a.get("path"), a.get("days", 7), a.get("limit", 30), a.get("include_opened", True)),
    "file_tail": lambda a: (a.get("path"), a.get("lines", TAIL_LINES_DEFAULT)),
    "file_diff": lambda a: (a.get("path_a"), a.get("path_b"), a.get("context", 3)),
    "archive_list": lambda a: (a.get("path"), a.get("max_entries", ARCHIVE_ENTRIES_DEFAULT)),
    "trash_list": lambda a: (a.get("limit", TRASH_LIMIT_DEFAULT),),
}
_FUNCS = {"file_find": file_find, "recent_files": recent_files, "file_tail": file_tail, "file_diff": file_diff,
          "archive_list": archive_list, "trash_list": trash_list}

# One source of truth for what each tool's result is marked as (the code below marks `file`, escalating to
# `private` for downloads/inbox-like places; trash_list names are always `private`).
RESULT_TAINT = {"file_find": "file", "recent_files": "file", "file_tail": "file", "file_diff": "file",
                "archive_list": "file", "trash_list": "private"}

for _name in _FUNCS:
    policy_decl.declare(_name, policy_decl.ToolPolicy(
        policy="read_only", egress="local", domain="observe",
        runs_on="hub machine (inside the file sandbox)" if _name != "trash_list"
        else "hub machine (Recycle Bin metadata, items from inside the file sandbox)",
        result_taint=RESULT_TAINT[_name]))


def run_sync(name: str, args: dict) -> dict:
    a = args if isinstance(args, dict) else {}
    fn = _FUNCS.get(name)
    if fn is None:
        return {"ok": False, "error": f"unknown file tool '{name}'"}
    try:
        return fn(*_ARGS[name](a))
    except Exception as e:  # noqa: BLE001 - expected failures are OpError; anything else is reported, never raised
        return _err(e)


async def run(name: str, args: dict, origin_device_id: str | None = None) -> dict:
    return await asyncio.to_thread(run_sync, name, args)
