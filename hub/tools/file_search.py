"""file_search - read-only text search across the user's files, inside FILE_SYSTEM_ROOT.

Built so "look through my files for X" never needs an improvised shell scan: it
shares file_read/file_list's sandbox, skips binaries/huge files/caches, reads
.docx/.pptx/.xlsx (and .pdf when pypdf is installed), has a hard wall-clock
budget and file cap, and always says honestly how much it covered and why it
stopped, so a "nothing found" is never claimed beyond what was searched.
"""
from __future__ import annotations

import fnmatch
import os
import time
from collections import deque
from pathlib import Path

from hub.tools import doc_text, file_system

MAX_SECONDS = 20.0
MAX_FILES = 25_000
MAX_TEXT_BYTES = 2 * 1024 * 1024
MAX_OFFICE_BYTES = 25 * 1024 * 1024
MAX_RESULTS_CAP = 200
MAX_LINE_CHARS = 2000
SNIPPET_CHARS = 160
MAX_LINES_PER_FILE = 200_000

SKIP_DIRS = frozenset({
    "node_modules", "venv", "env", "__pycache__", "site-packages",
    "appdata", "application data", "local settings", "$recycle.bin", "system volume information",
    "anaconda3", "miniconda3", "dist", "build", "target", "cache", "caches", "temp", "tmp",
    "onedrivetemp",
})  # dot-directories (.git, .cache, .npm, .cargo, .ollama, .vscode, ...) are skipped separately
PRIORITY_DIRS = ("documents", "desktop", "downloads", "onedrive")
BINARY_EXTS = frozenset({
    ".exe", ".dll", ".so", ".dylib", ".bin", ".obj", ".o", ".class", ".pyc", ".pyd", ".iso", ".img",
    ".zip", ".7z", ".rar", ".gz", ".tar", ".bz2", ".xz", ".jar", ".msi", ".cab",
    ".png", ".jpg", ".jpeg", ".gif", ".bmp", ".ico", ".webp", ".tif", ".tiff", ".heic", ".raw", ".psd",
    ".mp3", ".mp4", ".wav", ".flac", ".ogg", ".m4a", ".mkv", ".avi", ".mov", ".webm",
    ".ttf", ".otf", ".woff", ".woff2", ".db", ".sqlite", ".sqlite3", ".pkl", ".npy", ".npz", ".onnx",
    ".pt", ".pth", ".safetensors", ".gguf", ".lock", ".doc", ".ppt", ".xls",
})


def _is_link_or_junction(entry: os.DirEntry) -> bool:
    try:
        if entry.is_symlink():
            return True
        return bool(getattr(entry, "is_junction", lambda: False)())
    except OSError:
        return True


def _snippet(line: str, start: int) -> str:
    line = line.strip("\r\n")
    if len(line) <= SNIPPET_CHARS:
        return line.strip()
    lo = max(0, start - SNIPPET_CHARS // 2)
    hi = min(len(line), lo + SNIPPET_CHARS)
    return ("..." if lo else "") + line[lo:hi].strip() + ("..." if hi < len(line) else "")


def _decode(data: bytes) -> str:
    if data[:2] in (b"\xff\xfe", b"\xfe\xff"):
        return data.decode("utf-16", errors="replace")
    return data.decode("utf-8", errors="replace")


def _flag(value, default: bool) -> bool:
    if isinstance(value, str):
        low = value.strip().lower()
        if low in ("true", "1", "yes"):
            return True
        if low in ("false", "0", "no"):
            return False
        return default
    return default if value is None else bool(value)


def search(query: str, path: str = "", glob: str = "", max_results: int = 50,
           include_content: bool = True, *,
           max_seconds: float | None = None, max_files: int | None = None) -> dict:
    """Case-insensitive search for ``query`` in file names and (optionally) contents."""
    if not isinstance(query, str) or not query.strip():
        return {"ok": False, "error": "query is required (the text to look for)"}
    query = query.strip()
    try:
        max_results = max(1, min(int(max_results or 50), MAX_RESULTS_CAP))
    except (TypeError, ValueError):
        max_results = 50
    budget_s = MAX_SECONDS if max_seconds is None else max_seconds
    file_cap = MAX_FILES if max_files is None else max_files
    include_content = _flag(include_content, True)
    needle = query.casefold()  # literal, case-insensitive substring: no regex (ReDoS-proof)
    globs = [g.strip().lower() for g in str(glob or "").split(",") if g.strip()]

    try:
        base = file_system._safe_path(path or "")
    except PermissionError as e:
        return {"ok": False, "error": str(e)}
    root = file_system._ALLOWED_ROOT
    if not base.exists():
        return {"ok": False, "error": f"Path not found: {path or '(root)'}"}

    def rel(p: Path) -> str:
        try:
            return p.relative_to(root).as_posix() or "."
        except ValueError:
            return str(p)

    t0 = time.monotonic()
    deadline = t0 + budget_s
    results: list[dict] = []
    files = dirs = 0
    skipped = {"binary_or_unsupported": 0, "too_large": 0, "unreadable": 0, "pdf_needs_pypdf": 0}
    unreadable_examples: list[str] = []
    stopped: str | None = None

    def glob_ok(name: str) -> bool:
        return not globs or any(fnmatch.fnmatch(name.lower(), g) for g in globs)

    taint: str | None = None  # strictest source among hits: "private" > "file"

    def add(p: Path, line: int, snip: str) -> bool:
        nonlocal taint
        src = file_system.untrusted_source(p)
        if src:                  # a hit on a NAME quotes it too: whoever made the file chose those words
            taint = "private" if "private" in (src, taint) else "file"
        results.append({"path": rel(p), "line": line, "snippet": snip})
        return len(results) >= max_results

    def note_unreadable(name: str, why: str) -> None:
        skipped["unreadable"] += 1
        if len(unreadable_examples) < 3:
            unreadable_examples.append(f"{name}: {why}")

    def search_file(p: Path) -> bool:
        """Search one file; True once max_results is reached."""
        nonlocal files
        name = p.name
        if file_system.is_protected(p):
            return False  # secret stores are never searched or echoed back
        if not glob_ok(name):
            return False
        ext = p.suffix.lower()
        if needle in name.casefold() and add(p, 0, f"(file name matches) {name}"):
            return True
        if not include_content:
            return False
        if ext in BINARY_EXTS:
            skipped["binary_or_unsupported"] += 1
            return False
        try:
            size = p.stat().st_size
        except OSError as e:
            note_unreadable(name, type(e).__name__)
            return False
        files += 1
        try:
            if ext in doc_text.DOC_EXTS:
                if size > MAX_OFFICE_BYTES:
                    skipped["too_large"] += 1
                    return False
                try:
                    text = doc_text.extract_text(str(p))
                except doc_text.Unreadable as e:
                    if "pypdf" in str(e):
                        skipped["pdf_needs_pypdf"] += 1
                    else:
                        note_unreadable(name, str(e))
                    return False
            else:
                if size > MAX_TEXT_BYTES:
                    skipped["too_large"] += 1
                    return False
                data = p.read_bytes()
                if b"\x00" in data[:4096] and data[:2] not in (b"\xff\xfe", b"\xfe\xff"):
                    skipped["binary_or_unsupported"] += 1
                    return False
                text = _decode(data)
        except OSError as e:
            note_unreadable(name, type(e).__name__)
            return False
        for n, line in enumerate(text.splitlines(), 1):
            if n > MAX_LINES_PER_FILE:
                break
            if n % 2000 == 0 and time.monotonic() > deadline:
                break  # the directory loop notices the expired deadline and reports it
            i = line[:MAX_LINE_CHARS].casefold().find(needle)
            if i >= 0 and add(p, n, _snippet(line, i)):
                return True
        return False

    queue: deque[Path] = deque()
    if base.is_file():
        if search_file(base):
            stopped = f"reached max_results={max_results}"
    else:
        queue.append(base)
    while queue and stopped is None:
        d = queue.popleft()
        dirs += 1
        try:
            entries = sorted(os.scandir(d), key=lambda e: (
                0 if (d == root and e.name.lower() in PRIORITY_DIRS) else 1, e.name.lower()))
        except OSError as e:
            note_unreadable(d.name, type(e).__name__)
            continue
        for e in entries:
            if time.monotonic() > deadline:
                stopped = f"the {budget_s:g}s time limit ran out"
                break
            if files >= file_cap:
                stopped = f"the {file_cap}-file limit was reached"
                break
            try:
                if _is_link_or_junction(e):
                    continue
                if e.is_dir(follow_symlinks=False):
                    low = e.name.lower()
                    if low not in SKIP_DIRS and not low.startswith("."):
                        queue.append(Path(e.path))
                elif e.is_file(follow_symlinks=False) and search_file(Path(e.path)):
                    stopped = f"reached max_results={max_results} (there may be more matches)"
                    break
            except OSError as exc:
                note_unreadable(e.name, type(exc).__name__)
        else:
            continue
        break  # inner loop broke: a stop reason is set
    if stopped is None and time.monotonic() > deadline:
        stopped = f"the {budget_s:g}s time limit ran out"
    if stopped is None and queue:
        stopped = "the search ended early"

    elapsed = time.monotonic() - t0
    complete = stopped is None
    where = rel(base) if path else "your home folder"
    mode = "names and contents" if include_content else "file names only"
    summary = f"Searched {files} files ({mode}) in {dirs} folders under {where} in {elapsed:.1f}s; "
    summary += "covered everything in scope" if complete else f"INCOMPLETE: stopped because {stopped}"
    skip_bits = [f"{v} {k.replace('_', ' ')}" for k, v in skipped.items() if v]
    if skip_bits:
        summary += "; skipped " + ", ".join(skip_bits)
    if skipped["pdf_needs_pypdf"]:
        summary += " (PDF contents could not be read: pypdf not installed)"
    summary += f". {len(results)} match(es)."
    if not include_content:
        summary += " File CONTENTS were not searched (names only): to find what files SAY, call file_search again with include_content=true."
    if not results and (not complete or skipped["pdf_needs_pypdf"] or not include_content):
        summary += " Absence of matches is NOT confirmed: part of the scope was not searched."
    out = {"ok": True, "query": query, "scope": where, "matches": results, "match_count": len(results),
            "files_searched": files, "folders_searched": dirs, "complete": complete,
           "content_searched": include_content,
            "stopped_because": stopped, "skipped": {k: v for k, v in skipped.items() if v},
            "unreadable_examples": unreadable_examples, "summary": summary}
    if unreadable_examples and not taint:
        taint = "file"          # the summary quotes the names of files that could not be read
    return file_system.mark_untrusted_file(out, taint) if taint else out
