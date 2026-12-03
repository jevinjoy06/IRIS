"""File operations beyond read/write/list: move, copy, rename, delete (Recycle Bin), zip, hash,
disk usage and duplicate finding.

Every path goes through ``file_system._safe_path`` (the same FILE_SYSTEM_ROOT sandbox as file_read/
file_write; the root itself and the well-known top-level folders are never a move/delete target).
Nothing here overwrites: a destination that already exists is an error. Deleting always goes to the
Recycle Bin (never a permanent delete). Zip extraction is guarded against zip-slip, symlinks and
decompression bombs. The risk policy lives in hub/agent/risk.py (moves/copies/deletes/extractions ask
unless entirely inside the scratch folder; hash / disk usage / duplicates are read-only).
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import re
import shutil
import stat
import sys
import time
import zipfile
from pathlib import Path, PurePosixPath

from hub.tools import file_system

log = logging.getLogger("iris.fileops")

MAX_COPY_BYTES = 4 * 1024 ** 3
MAX_COPY_FILES = 50_000
MAX_ZIP_FILES = 20_000
MAX_ZIP_BYTES = 2 * 1024 ** 3
MAX_EXTRACT_BYTES = 1024 ** 3
MAX_EXTRACT_FILES = 10_000
MAX_EXTRACT_RATIO = 200
RATIO_MIN_SIZE = 1024 * 1024
MAX_HASH_BYTES = 8 * 1024 ** 3
SCAN_SECONDS = 20.0
MAX_SCAN_ENTRIES = 300_000
HASH_ALGOS = ("sha256", "sha1", "md5", "sha512")
_PROTECTED_TOP = frozenset({
    "documents", "desktop", "downloads", "pictures", "music", "videos", "appdata", "onedrive", "favorites",
    "contacts", "links", "saved games", "searches", "3d objects", ".ssh", ".claude", ".git",
    "windows", "program files", "program files (x86)", "programdata", "system volume information",
    "$recycle.bin", "users",
})


class OpError(Exception):
    """Expected failure; the message is shown to the model as-is."""


def _resolve(raw: object, what: str = "path", *, must_exist: bool = True) -> Path:
    if not isinstance(raw, str) or not raw.strip():
        raise OpError(f"{what} is required")
    if "\x00" in raw:
        raise OpError(f"{what} contains a NUL byte")
    _check_raw(raw)
    try:
        _check_names(Path(os.path.normpath(file_system._ALLOWED_ROOT / raw.strip())))
        p = file_system._safe_path(raw.strip())
    except PermissionError as e:
        raise OpError(str(e)) from None
    except (OSError, ValueError) as e:
        raise OpError(f"invalid {what} '{raw}': {e}") from None
    if must_exist and not os.path.lexists(p):
        raise OpError(f"{what} not found: {raw}")
    return p


def _is_link(p: Path) -> bool:
    """Symlink or Windows junction (neither is followed by the literal operations)."""
    try:
        return p.is_symlink() or (hasattr(p, "is_junction") and p.is_junction())
    except OSError:
        return False


def literal_path(raw: object, what: str = "path", *, must_exist: bool = True) -> Path:
    """Like _resolve, but only the PARENT is resolved: the final component stays as named, so a symlink or
    junction is acted on as the link itself (never its target). A link whose target leaves the sandbox is
    refused. This is what the confirmation card shows and what the action hits."""
    if not isinstance(raw, str) or not raw.strip():
        raise OpError(f"{what} is required")
    if "\x00" in raw:
        raise OpError(f"{what} contains a NUL byte")
    root = file_system._ALLOWED_ROOT
    _check_raw(raw)
    try:
        cand = Path(os.path.normpath(root / raw.strip()))
        _check_names(cand)
        if cand == root:
            return root
        parent = cand.parent.resolve()
        parent.relative_to(root)
    except ValueError:
        raise OpError(f"Path '{raw}' escapes allowed root '{root}'") from None
    except OSError as e:
        raise OpError(f"invalid {what} '{raw}': {e}") from None
    if not cand.name or cand.name in (".", ".."):
        raise OpError(f"invalid {what} '{raw}'")
    p = parent / cand.name
    if must_exist and not os.path.lexists(p):
        raise OpError(f"{what} not found: {raw}")
    if _is_link(p):
        target = Path(os.path.realpath(p))
        if not _inside(target, root):
            raise OpError(f"{what} '{raw}' is a link pointing outside the allowed folder ({target}); refusing")
    return p


def link_target(p: Path) -> str | None:
    """The resolved target when ``p`` is a link, else None (for confirmation text)."""
    return str(Path(os.path.realpath(p))) if _is_link(p) else None


_RESERVED_NAMES = frozenset({"con", "prn", "aux", "nul", "conin$", "conout$"} | {f"com{i}" for i in range(1, 10)}
                            | {f"lpt{i}" for i in range(1, 10)})
_SHORT_NAME = re.compile(r"~\d")


def _long_name(path: str) -> str | None:
    """The long (non-8.3) spelling of an existing path on Windows, else None. Separate so tests can mock it."""
    if os.name != "nt":
        return None
    try:
        import ctypes
        buf = ctypes.create_unicode_buffer(32768)
        n = ctypes.windll.kernel32.GetLongPathNameW(path, buf, 32768)  # type: ignore[attr-defined]
        return buf.value if 0 < n < 32768 else None
    except Exception:  # noqa: BLE001 - best effort; the other checks still apply
        return None


def _check_raw(raw: str) -> None:
    """Refuse Windows path spellings that alias another name: device/extended prefixes, alternate data
    streams, trailing dots/spaces, reserved device names and 8.3 short names."""
    text = raw.strip()
    if text.startswith(("\\\\?\\", "\\\\.\\", "//?/", "//./")):
        raise OpError("extended-length and device paths (\\\\?\\, \\\\.\\) are not accepted; use a normal path")


def _check_names(cand: Path) -> None:
    """Component-level alias checks for a candidate path (already lexically normalized) under the root."""
    root = file_system._ALLOWED_ROOT
    try:
        rel = cand.relative_to(root)
    except ValueError:
        return                      # escape handling is done by the sandbox check
    walk = root
    for part in rel.parts:
        walk = walk / part
        if part.endswith((".", " ")):
            raise OpError(f"'{part}' ends in a dot or space, which Windows silently strips; use the exact name")
        if ":" in part:
            raise OpError(f"'{part}' contains ':' (alternate data stream / drive syntax); not accepted")
        if part.split(".")[0].lower() in _RESERVED_NAMES:
            raise OpError(f"'{part}' is a reserved device name; not accepted")
        if _SHORT_NAME.search(part):
            longn = _long_name(str(walk))
            if longn and Path(longn).name.casefold() != part.casefold():
                raise OpError(f"'{part}' is an 8.3 short name for '{Path(longn).name}'; use the full name")


def _canon_forms(p: Path) -> list[Path]:
    """Every spelling of ``p`` worth guarding: as given, long-name form, and (for non-links) fully resolved."""
    forms = [p]
    longn = _long_name(str(p))
    if longn:
        forms.append(Path(longn))
    if not _is_link(p):
        forms.append(Path(os.path.realpath(p)))
    return forms


def _norm(p: Path) -> str:
    return os.path.normcase(os.path.normpath(str(p))).casefold()


_PROTECTED_FOLDED = frozenset(x.casefold() for x in _PROTECTED_TOP)
_PROTECTED_SECOND = {"windows": frozenset({"system32", "syswow64", "winsxs"})}


def _protected_rel(parts: list[str]) -> bool:
    """True for a top-level protected folder, or a core system folder inside Windows (any letter case)."""
    folded = [x.casefold() for x in parts]
    if len(folded) == 1 and folded[0] in _PROTECTED_FOLDED:
        return True
    return len(folded) == 2 and folded[1] in _PROTECTED_SECOND.get(folded[0], frozenset())


def _guard_protected(p: Path, verb: str) -> None:
    root = file_system._ALLOWED_ROOT
    roots = {_norm(root), _norm(Path(os.path.realpath(root)))}
    lr = _long_name(str(root))
    if lr:
        roots.add(_norm(Path(lr)))
    for form in _canon_forms(p):
        if _norm(form) in roots:
            raise OpError(f"refusing to {verb} the root folder itself")
        for r in roots:
            n = _norm(form)
            if n.startswith(r + os.sep):
                rel = n[len(r) + 1:].split(os.sep)
                if _protected_rel(rel):
                    raise OpError(f"refusing to {verb} the '{'/'.join(rel)}' folder itself; "
                                  "name something inside it instead")
    try:
        p.relative_to(root)
    except ValueError:
        raise OpError(f"path escapes allowed root '{root}'") from None


def _tree_stats(p: Path, limit_files: int, limit_bytes: int) -> tuple[int, int]:
    files = total = 0
    if p.is_file() or p.is_symlink():
        return 1, p.lstat().st_size
    for dirpath, dirnames, filenames in os.walk(p, followlinks=False):
        for fn in filenames:
            files += 1
            try:
                total += os.lstat(os.path.join(dirpath, fn)).st_size
            except OSError:
                pass
            if files > limit_files or total > limit_bytes:
                raise OpError(f"too large to copy in one go (over {limit_files} files or "
                              f"{limit_bytes // 1024 ** 3} GB)")
    return files, total


def _dest_for(src: Path, raw_dest: object) -> Path:
    dest = _resolve(raw_dest, "destination", must_exist=False)
    if dest.is_dir():
        dest = dest / src.name
    if os.path.lexists(dest):
        raise OpError(f"destination already exists: {dest}; nothing was changed (choose another name)")
    if not dest.parent.is_dir():
        raise OpError(f"destination folder does not exist: {dest.parent}")
    return dest


def _inside(child: Path, parent: Path) -> bool:
    try:
        child.relative_to(parent)
        return True
    except ValueError:
        return False


def file_move(source: object, destination: object) -> dict:
    src = literal_path(source, "source")
    _guard_protected(src, "move")
    dest = _dest_for(src, destination)
    if src.is_dir() and not _is_link(src) and (dest == src or _inside(dest, src)):
        raise OpError("cannot move a folder into itself")
    shutil.move(str(src), str(dest))
    return {"ok": True, "moved": str(src), "to": str(dest)}


def file_copy(source: object, destination: object) -> dict:
    src = _resolve(source, "source")
    dest = _dest_for(src, destination)
    if src.is_dir():
        if dest == src or _inside(dest, src):
            raise OpError("cannot copy a folder into itself")
        files, total = _tree_stats(src, MAX_COPY_FILES, MAX_COPY_BYTES)
        shutil.copytree(src, dest, symlinks=True)
    else:
        files, total = 1, src.stat().st_size
        if total > MAX_COPY_BYTES:
            raise OpError("file is too large to copy")
        shutil.copy2(src, dest)
    return {"ok": True, "copied": str(src), "to": str(dest), "files": files, "bytes": total}


def file_rename(path: object, new_name: object) -> dict:
    src = literal_path(path)
    _guard_protected(src, "rename")
    if not isinstance(new_name, str) or not new_name.strip():
        raise OpError("new_name is required")
    name = new_name.strip()
    if any(c in name for c in '/\\:*?"<>|\x00') or name in (".", "..") or name != name.strip(". "):
        raise OpError("new_name must be a plain file or folder name (no slashes, drive letters, "
                      "wildcards, or trailing dots/spaces)")
    dest = src.with_name(name)
    if os.path.lexists(dest) and dest.name.lower() != src.name.lower():
        raise OpError(f"'{name}' already exists in that folder; nothing was changed")
    src.rename(dest)
    return {"ok": True, "renamed": str(src), "to": str(dest)}


# ------------------------------------------------------------------ delete (Recycle Bin only)
def _trash_windows(path: str) -> None:
    import ctypes
    from ctypes import wintypes

    class SHFILEOPSTRUCTW(ctypes.Structure):
        _fields_ = [("hwnd", wintypes.HWND), ("wFunc", wintypes.UINT), ("pFrom", wintypes.LPCWSTR),
                    ("pTo", wintypes.LPCWSTR), ("fFlags", ctypes.c_ushort),
                    ("fAnyOperationsAborted", wintypes.BOOL), ("hNameMappings", ctypes.c_void_p),
                    ("lpszProgressTitle", wintypes.LPCWSTR)]
    FO_DELETE, FOF_ALLOWUNDO, FOF_NOCONFIRMATION, FOF_NOERRORUI, FOF_SILENT = 3, 0x40, 0x10, 0x400, 0x4
    op = SHFILEOPSTRUCTW()
    op.wFunc = FO_DELETE
    op.pFrom = path + "\0"          # double-NUL terminated list (ctypes adds the second NUL)
    op.fFlags = FOF_ALLOWUNDO | FOF_NOCONFIRMATION | FOF_NOERRORUI | FOF_SILENT
    rc = ctypes.windll.shell32.SHFileOperationW(ctypes.byref(op))  # type: ignore[attr-defined]
    if rc != 0 or op.fAnyOperationsAborted:
        raise OSError(f"the Recycle Bin refused it (code {rc})")


def _trash(path: Path) -> None:
    """Send to the Recycle Bin. NEVER a permanent delete: if no trash mechanism works, fail."""
    try:
        from send2trash import send2trash  # type: ignore
    except ImportError:
        send2trash = None
    if send2trash is not None:
        send2trash(str(path))
    elif sys.platform == "win32":
        _trash_windows(str(path))
    else:
        raise OpError("no Recycle Bin support here; run: pip install send2trash")


def file_delete(path: object) -> dict:
    p = literal_path(path)
    _guard_protected(p, "delete")
    if _is_link(p):
        # a link is removed as a link: its target is never touched, and nothing is recursed into
        target = link_target(p)
        try:
            if os.name == "nt" and p.is_dir():
                os.rmdir(p)           # Windows directory symlink / junction: removes only the link
            else:
                os.unlink(p)          # POSIX symlinks (to files or directories) are unlinked; rmdir would fail
        except OSError as e:
            raise OpError(f"could not remove the link ({e}); nothing was deleted") from None
        return {"ok": True, "deleted": str(p), "kind": "link", "link_target": target,
                "note": "removed the link only; its target was not touched"}
    kind = "folder" if p.is_dir() and not p.is_symlink() else "file"
    try:
        size = _tree_stats(p, 10 ** 9, 1 << 62)[1] if kind == "folder" else p.lstat().st_size
    except OpError:
        size = None
    try:
        _trash(p)
    except OpError:
        raise
    except Exception as e:  # noqa: BLE001 - trash backends raise assorted errors; never fall back to a hard delete
        raise OpError(f"could not move it to the Recycle Bin ({e}); nothing was deleted") from None
    if os.path.lexists(p):
        raise OpError("the Recycle Bin did not remove it; nothing was deleted")
    return {"ok": True, "deleted": str(p), "kind": kind, "bytes": size,
            "note": "moved to the Recycle Bin (restorable from there)"}


# ------------------------------------------------------------------ zip
def _skip_protected(fp: Path) -> bool:
    """W3: a protected file (.env, iris.db, config.json, secrets, local_owner.key, ~/.iris ...) is never packed into an
    archive, whatever folder it sits in. Defence in depth: the gate already asks before zipping a parent folder."""
    try:
        from hub.autonomy import gate
        return gate.is_protected_path(fp.as_posix()) or gate.is_protected_path(fp.name)
    except Exception:  # noqa: BLE001 - cannot tell: leave it out
        return True


def zip_create(source: object, destination: object = None) -> dict:
    src = _resolve(source, "source")
    if destination in (None, ""):
        dest = src.with_name(src.name + ".zip") if src.is_dir() else src.with_suffix(".zip")
    else:
        dest = _resolve(destination, "destination", must_exist=False)
        if dest.is_dir():
            dest = dest / (src.name + ".zip")
    if dest.suffix.lower() != ".zip":
        raise OpError("destination must end in .zip")
    if os.path.lexists(dest):
        raise OpError(f"{dest} already exists; nothing was changed (choose another name)")
    if not dest.parent.is_dir():
        raise OpError(f"destination folder does not exist: {dest.parent}")
    if src.is_dir() and _inside(dest, src):
        raise OpError("the zip cannot be created inside the folder being zipped; pick a destination outside it")
    files: list[tuple[Path, str]] = []
    total = 0
    skipped_protected = 0
    if src.is_file():
        if _skip_protected(src):
            raise OpError("that file is protected (secrets or the hub's own state) and is never zipped")
        files.append((src, src.name))
        total = src.stat().st_size
    else:
        for dirpath, dirnames, filenames in os.walk(src, followlinks=False):
            dirnames[:] = [d for d in dirnames if not os.path.islink(os.path.join(dirpath, d))]
            for fn in filenames:
                fp = Path(dirpath) / fn
                if fp.is_symlink():
                    continue
                if _skip_protected(fp):
                    skipped_protected += 1
                    continue
                files.append((fp, (Path(src.name) / fp.relative_to(src)).as_posix()))
                try:
                    total += fp.stat().st_size
                except OSError:
                    pass
                if len(files) > MAX_ZIP_FILES or total > MAX_ZIP_BYTES:
                    raise OpError(f"too big to zip in one go (limit {MAX_ZIP_FILES} files / "
                                  f"{MAX_ZIP_BYTES // 1024 ** 3} GB)")
    if not files:
        raise OpError("nothing to zip: the folder has no files")
    tmp = dest.with_name(dest.name + ".part")
    try:
        with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as z:
            for fp, arc in files:
                try:
                    z.write(fp, arc)
                except OSError as e:
                    log.debug("zip skipped %s: %s", fp, e)
        os.replace(tmp, dest)
    finally:
        if tmp.exists():
            tmp.unlink(missing_ok=True)
    out = {"ok": True, "zip": str(dest), "files": len(files), "bytes_in": total, "bytes_zip": dest.stat().st_size}
    if skipped_protected:
        out["skipped_protected"] = skipped_protected
    return out


def _safe_member(name: str) -> PurePosixPath:
    """Validate a zip entry name (zip-slip): relative, no '..', no drive, no backslash tricks."""
    if not name or "\x00" in name:
        raise OpError("archive contains an invalid entry name; refusing to extract")
    if name.startswith(("/", "\\")) or ":" in name.split("/")[0] or "\\" in name:
        raise OpError(f"archive entry '{name[:80]}' has an absolute or unsafe path; refusing to extract (zip-slip)")
    parts = PurePosixPath(name).parts
    if any(part == ".." for part in parts):
        raise OpError(f"archive entry '{name[:80]}' tries to escape the folder; refusing to extract (zip-slip)")
    return PurePosixPath(*parts) if parts else PurePosixPath(".")


def zip_extract(path: object, destination: object = None) -> dict:
    src = _resolve(path)
    if not src.is_file() or src.suffix.lower() != ".zip":
        raise OpError("path must be an existing .zip file")
    dest = (src.with_suffix("") if destination in (None, "")
            else _resolve(destination, "destination", must_exist=False))
    if dest.exists() and (not dest.is_dir() or any(dest.iterdir())):
        raise OpError(f"{dest} already exists and is not empty; choose a new destination folder")
    try:
        zf = zipfile.ZipFile(src)
    except (zipfile.BadZipFile, OSError) as e:
        raise OpError(f"not a readable zip file: {e}") from None
    created = not dest.exists()
    written_total = 0
    count = 0
    with zf:
        infos = zf.infolist()
        if len(infos) > MAX_EXTRACT_FILES:
            raise OpError(f"archive has {len(infos)} entries (limit {MAX_EXTRACT_FILES}); refusing (zip bomb?)")
        declared = sum(i.file_size for i in infos)
        if declared > MAX_EXTRACT_BYTES:
            raise OpError(f"archive would expand to {declared // 1024 ** 2} MB "
                          f"(limit {MAX_EXTRACT_BYTES // 1024 ** 2} MB); refusing (zip bomb?)")
        plan = []
        for info in infos:
            rel = _safe_member(info.filename)
            mode = info.external_attr >> 16
            if mode and stat.S_ISLNK(mode):
                raise OpError(f"archive entry '{info.filename[:80]}' is a symlink; refusing to extract")
            if info.flag_bits & 0x1:
                raise OpError("archive is password-protected; cannot extract it")
            if info.file_size > RATIO_MIN_SIZE and info.compress_size and \
                    info.file_size / info.compress_size > MAX_EXTRACT_RATIO:
                raise OpError(f"entry '{info.filename[:80]}' has an absurd compression ratio; refusing (zip bomb)")
            target = (dest / rel).resolve()
            if not _inside(target, dest.resolve()):
                raise OpError(f"archive entry '{info.filename[:80]}' escapes the destination; refusing (zip-slip)")
            plan.append((info, target))
        dest.mkdir(parents=True, exist_ok=True)
        try:
            for info, target in plan:
                if info.is_dir():
                    target.mkdir(parents=True, exist_ok=True)
                    continue
                target.parent.mkdir(parents=True, exist_ok=True)
                with zf.open(info) as fin, open(target, "wb") as fout:
                    while True:
                        chunk = fin.read(1024 * 256)     # count real bytes: headers can lie
                        if not chunk:
                            break
                        written_total += len(chunk)
                        if written_total > MAX_EXTRACT_BYTES:
                            raise OpError("archive expanded past the safety limit while extracting; stopped (zip bomb)")
                        fout.write(chunk)
                count += 1
        except BaseException:
            if created:
                shutil.rmtree(dest, ignore_errors=True)
            raise
    return {"ok": True, "extracted_to": str(dest), "files": count, "bytes": written_total}


# ------------------------------------------------------------------ read-only inspection
def file_hash(path: object, algorithm: object = None) -> dict:
    p = _resolve(path)
    if not p.is_file():
        raise OpError("path must be a file (folders cannot be hashed)")
    algo = str(algorithm or "sha256").strip().lower().replace("-", "")
    if algo not in HASH_ALGOS:
        raise OpError("algorithm must be one of: " + ", ".join(HASH_ALGOS))
    size = p.stat().st_size
    if size > MAX_HASH_BYTES:
        raise OpError("file is too large to hash here")
    h = hashlib.new(algo)
    with open(p, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return {"ok": True, "path": str(p), "algorithm": algo, "hash": h.hexdigest(), "bytes": size}


def _fmt_size(n: int) -> str:
    v = float(n)
    for unit in ("bytes", "KB", "MB", "GB", "TB"):
        if v < 1024 or unit == "TB":
            return f"{int(v)} bytes" if unit == "bytes" else f"{v:.1f} {unit}"
        v /= 1024
    return f"{n} bytes"


def disk_usage(path: object = "", top: object = 10) -> dict:
    p = file_system._ALLOWED_ROOT if path in (None, "") else _resolve(path)
    if not p.exists():
        raise OpError(f"path not found: {path}")
    try:
        n = max(1, min(int(top or 10), 50))
    except (TypeError, ValueError):
        n = 10
    deadline = time.monotonic() + SCAN_SECONDS
    seen = 0
    partial = None
    sizes: dict[str, int] = {}
    total = 0
    if p.is_file():
        total = p.stat().st_size
        sizes[p.name] = total
    else:
        try:
            top_entries = list(os.scandir(p))
        except OSError as e:
            raise OpError(f"cannot read {p}: {e}") from None
        for entry in top_entries:
            sub = 0
            try:
                if entry.is_symlink():
                    continue
                if entry.is_file(follow_symlinks=False):
                    sub = entry.stat(follow_symlinks=False).st_size
                    seen += 1
                else:
                    stack = [entry.path]
                    while stack:
                        if time.monotonic() > deadline or seen > MAX_SCAN_ENTRIES:
                            partial = "stopped early (time or size limit): sizes are lower bounds"
                            break
                        cur = stack.pop()
                        try:
                            with os.scandir(cur) as it:
                                for e in it:
                                    seen += 1
                                    if e.is_symlink():
                                        continue
                                    if e.is_dir(follow_symlinks=False):
                                        stack.append(e.path)
                                    else:
                                        try:
                                            sub += e.stat(follow_symlinks=False).st_size
                                        except OSError:
                                            pass
                        except OSError:
                            continue
            except OSError:
                continue
            sizes[entry.name + ("/" if entry.is_dir(follow_symlinks=False) else "")] = sub
            total += sub
            if partial:
                break
    ranked = sorted(sizes.items(), key=lambda kv: kv[1], reverse=True)[:n]
    try:
        free = shutil.disk_usage(p if p.is_dir() else p.parent)
        drive = {"drive_total": _fmt_size(free.total), "drive_free": _fmt_size(free.free)}
    except OSError:
        drive = {}
    out = {"ok": True, "path": str(p), "total_bytes": total, "total": _fmt_size(total),
           "largest": [{"name": k, "bytes": v, "size": _fmt_size(v)} for k, v in ranked],
           "entries_scanned": seen, **drive}
    if partial:
        out["partial"] = partial
    return out


def _partial_hash(path: str, size: int) -> str:
    h = hashlib.sha1()
    with open(path, "rb") as f:
        h.update(f.read(65536))
        if size > 131072:
            f.seek(size // 2)
            h.update(f.read(65536))
    return h.hexdigest()


def find_duplicates(path: object = "", min_size: object = 1024) -> dict:
    p = file_system._ALLOWED_ROOT if path in (None, "") else _resolve(path)
    if not p.is_dir():
        raise OpError("path must be a folder")
    try:
        floor = max(1, int(min_size if min_size not in (None, "") else 1024))
    except (TypeError, ValueError):
        floor = 1024
    deadline = time.monotonic() + SCAN_SECONDS
    by_size: dict[int, list[str]] = {}
    seen = 0
    partial = None
    for dirpath, dirnames, filenames in os.walk(p, followlinks=False):
        dirnames[:] = [d for d in dirnames if d.lower() not in (".git", "node_modules", "__pycache__")]
        for fn in filenames:
            seen += 1
            if seen > MAX_SCAN_ENTRIES or time.monotonic() > deadline:
                partial = "stopped early (time or size limit): there may be more duplicates"
                break
            fp = os.path.join(dirpath, fn)
            try:
                st = os.lstat(fp)
            except OSError:
                continue
            if stat.S_ISREG(st.st_mode) and st.st_size >= floor:
                by_size.setdefault(st.st_size, []).append(fp)
        if partial:
            break
    groups: list[dict] = []
    for size, paths in by_size.items():
        if len(paths) < 2:
            continue
        by_part: dict[str, list[str]] = {}
        for fp in paths:
            try:
                by_part.setdefault(_partial_hash(fp, size), []).append(fp)
            except OSError:
                continue
        for cand in by_part.values():
            if len(cand) < 2:
                continue
            full: dict[str, list[str]] = {}
            for fp in cand:
                if time.monotonic() > deadline + 15:
                    partial = partial or "stopped early (time limit)"
                    break
                try:
                    h = hashlib.sha256()
                    with open(fp, "rb") as f:
                        for chunk in iter(lambda: f.read(1024 * 1024), b""):
                            h.update(chunk)
                    full.setdefault(h.hexdigest(), []).append(fp)
                except OSError:
                    continue
            for same in full.values():
                if len(same) > 1:
                    groups.append({"size": _fmt_size(size), "bytes_each": size, "copies": len(same),
                                   "wasted_bytes": size * (len(same) - 1), "files": sorted(same)[:10]})
    groups.sort(key=lambda g: g["wasted_bytes"], reverse=True)
    wasted = sum(g["wasted_bytes"] for g in groups)
    out = {"ok": True, "path": str(p), "files_scanned": seen, "duplicate_groups": len(groups),
           "wasted": _fmt_size(wasted), "wasted_bytes": wasted, "groups": groups[:20],
           "note": "read-only: nothing was changed; deleting a copy is a separate (confirmed) step"}
    if partial:
        out["partial"] = partial
    return out


# ------------------------------------------------------------------ tool schemas / dispatch
_P = ("Path relative to FILE_SYSTEM_ROOT (the user's home folder), e.g. 'Documents/notes.txt' or "
      "'Desktop/docs'. Absolute paths inside the home folder also work.")
TOOL_DEFINITIONS = [
    {"type": "function", "function": {
        "name": "file_move",
        "description": "Move a file or folder to a new location (never overwrites; asks the user first unless it stays "
                       "in the scratch folder). If destination is an existing folder the item goes inside it.",
        "parameters": {"type": "object", "properties": {
            "source": {"type": "string", "description": _P}, "destination": {"type": "string", "description": _P}},
            "required": ["source", "destination"]}}},
    {"type": "function", "function": {
        "name": "file_copy",
        "description": "Copy a file or folder (never overwrites; asks the user first unless inside the scratch folder).",
        "parameters": {"type": "object", "properties": {
            "source": {"type": "string", "description": _P}, "destination": {"type": "string", "description": _P}},
            "required": ["source", "destination"]}}},
    {"type": "function", "function": {
        "name": "file_rename",
        "description": "Rename a file or folder in place (new_name is just the name, not a path). Asks the user first.",
        "parameters": {"type": "object", "properties": {
            "path": {"type": "string", "description": _P},
            "new_name": {"type": "string", "description": "New name only, e.g. 'report-final.docx'"}},
            "required": ["path", "new_name"]}}},
    {"type": "function", "function": {
        "name": "file_delete",
        "description": "Delete a file or folder by sending it to the Recycle Bin (restorable). ALWAYS asks the user first. "
                       "Use for 'delete X' / 'get rid of X' / 'trash X'.",
        "parameters": {"type": "object", "properties": {"path": {"type": "string", "description": _P}},
                       "required": ["path"]}}},
    {"type": "function", "function": {
        "name": "zip_create",
        "description": "Zip up a file or folder into a .zip ('zip up the docs folder on the desktop'). Default output is "
                       "<name>.zip next to the source. Never overwrites.",
        "parameters": {"type": "object", "properties": {
            "source": {"type": "string", "description": _P},
            "destination": {"type": "string", "description": "Optional output .zip path (or a folder to put it in)"}},
            "required": ["source"]}}},
    {"type": "function", "function": {
        "name": "zip_extract",
        "description": "Unzip a .zip archive into a new folder (safe against zip-slip/bombs; never overwrites). Asks the user "
                       "first unless extracting inside the scratch folder. Default folder is the zip's name without .zip.",
        "parameters": {"type": "object", "properties": {
            "path": {"type": "string", "description": _P},
            "destination": {"type": "string", "description": "Optional folder to extract into"}},
            "required": ["path"]}}},
    {"type": "function", "function": {
        "name": "file_hash",
        "description": "Compute a file's checksum (sha256 by default; also md5, sha1, sha512). Read-only.",
        "parameters": {"type": "object", "properties": {
            "path": {"type": "string", "description": _P},
            "algorithm": {"type": "string", "enum": list(HASH_ALGOS)}}, "required": ["path"]}}},
    {"type": "function", "function": {
        "name": "disk_usage",
        "description": "How big a folder is and what is taking the space: total size plus the largest items inside it "
                       "('how big is my Downloads folder', 'what's eating my disk space'). Read-only. Empty path = home folder.",
        "parameters": {"type": "object", "properties": {
            "path": {"type": "string", "description": _P},
            "top": {"type": "integer", "description": "How many largest items to list (default 10, max 50)"}},
            "required": []}}},
    {"type": "function", "function": {
        "name": "find_duplicates",
        "description": "Find duplicate files (identical content) under a folder and report how much space they waste. "
                       "Read-only: it never deletes anything. Use for 'do I have duplicate photos in Pictures'.",
        "parameters": {"type": "object", "properties": {
            "path": {"type": "string", "description": _P},
            "min_size": {"type": "integer", "description": "Ignore files smaller than this many bytes (default 1024)"}},
            "required": []}}},
]

_ARGS = {
    "file_move": lambda a: (a.get("source"), a.get("destination")),
    "file_copy": lambda a: (a.get("source"), a.get("destination")),
    "file_rename": lambda a: (a.get("path"), a.get("new_name")),
    "file_delete": lambda a: (a.get("path"),),
    "zip_create": lambda a: (a.get("source"), a.get("destination")),
    "zip_extract": lambda a: (a.get("path"), a.get("destination")),
    "file_hash": lambda a: (a.get("path"), a.get("algorithm")),
    "disk_usage": lambda a: (a.get("path"), a.get("top")),
    "find_duplicates": lambda a: (a.get("path"), a.get("min_size")),
}
_FUNCS = {"file_move": file_move, "file_copy": file_copy, "file_rename": file_rename, "file_delete": file_delete,
          "zip_create": zip_create, "zip_extract": zip_extract, "file_hash": file_hash,
          "disk_usage": disk_usage, "find_duplicates": find_duplicates}
READ_ONLY_FILE_TOOLS = frozenset({"file_hash", "disk_usage", "find_duplicates"})
_CHECKPOINTED = frozenset({"file_move", "file_rename", "file_delete"})


def run_sync(name: str, args: dict) -> dict:
    a = args if isinstance(args, dict) else {}
    fn = _FUNCS.get(name)
    if fn is None:
        return {"ok": False, "error": f"unknown file tool '{name}'"}
    try:
        if name in _CHECKPOINTED:
            from hub.autonomy import checkpoints
            checkpoints.before_op(name, a)          # P05b: no-op outside a task; never raises, never blocks the op
        out = fn(*_ARGS[name](a))
    except OpError as e:
        return {"ok": False, "error": str(e)}
    except PermissionError as e:
        return {"ok": False, "error": f"permission denied: {e}"}
    except OSError as e:
        return {"ok": False, "error": f"{name} failed: {e}"}
    if name in READ_ONLY_FILE_TOOLS and isinstance(out, dict):
        for g in out.get("groups", []) or []:
            g["files"] = [str(x) for x in g.get("files", [])]
    if isinstance(out, dict) and out.get("link_target"):
        return file_system.mark_untrusted_file(out, "file")      # a link's target was chosen by whoever made it
    return out


async def run(name: str, args: dict, origin_device_id: str | None = None) -> dict:
    return await asyncio.to_thread(run_sync, name, args)
