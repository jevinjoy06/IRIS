"""files_tidy (W4-d): ``trash_restore`` (one gated write) and two PLAN-ONLY tools, ``folder_tidy_plan`` and
``disk_cleanup_plan``.

* ``trash_restore`` puts ONE named Recycle Bin item back (to its original place, or to a new path inside the file
  sandbox). Always asks (static risk ``destructive``, like file_move / file_delete: never silently grantable). It NEVER
  overwrites: an existing destination is refused (pick another ``destination``). Items whose original path was outside
  FILE_SYSTEM_ROOT, or protected / secret-looking, are refused. The Recycle Bin is reached only through an adapter
  (``set_trash_adapter``); the real one reads ``$Recycle.Bin\\<sid>\\$I*`` metadata and moves the matching ``$R*`` data
  file, with no shell and no text from the model interpolated anywhere. The undo inverse (registered with
  ``undo.register_inverse``) is an ordinary ``file_delete`` of the restored path (back into the Recycle Bin), which goes
  through the gate and its confirmation like any other call. (Like file_move outside scratch, a call whose static risk is
  ``destructive`` is always-confirm, so the journal does not capture an inverse for it at run time (T15); the inverse
  is registered and tested so the day that policy changes it is correct.)
* ``folder_tidy_plan`` / ``disk_cleanup_plan`` are READ-ONLY analyses. They never move or delete anything. They PROPOSE a
  numbered plan with the exact ``source -> destination`` or ``trash`` per item, size totals and a stable plan id, and
  keep it (bounded, in memory: ``get_plan``) so a later explicit approval step can run it item by item through the
  normal gated ``file_move`` / ``file_delete`` tools (``proposed_calls`` holds those exact calls). Executing a mass action
  is deliberately NOT implemented here. Everything the plans touch is under the same sandbox as the other file tools:
  links and junctions are never followed, dot-directories, protected / secret-looking files, system / program /
  user-profile roots and files whose names are not safe to act on (control or bidi characters, reserved device names,
  trailing dot/space, over-long) are left out, and every walk has an entry, time and hashing budget and says so when it
  stopped early. Names are third-party text, so results are marked untrusted.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import shutil
import stat as _stat
import threading
import time
from collections import OrderedDict, defaultdict
from datetime import datetime
from pathlib import Path
from typing import Protocol

from hub.tools import file_search, file_system, fileops, files_meta, policy_decl

FILE_WINDOW_MIN = 1440
MAX_SECONDS = 15.0
MAX_ENTRIES = 50_000
HASH_SECONDS = 10.0
HASH_TOTAL_BYTES = 1 << 30
HASH_FILE_MAX = 512 * 1024 * 1024
DUP_MIN_BYTES_DEFAULT = 1024
ITEMS_DEFAULT = 100
ITEMS_MAX = 200
CACHE_TREE_ENTRIES = 20_000
PLAN_STORE_MAX = 20
PATH_MAX_CHARS = 240
TRASH_SCAN_MAX = 5_000

# Top-level folders (below FILE_SYSTEM_ROOT) that restores and plans never touch: system, program, user-profile roots.
EXCLUDED_TOP = frozenset({
    "appdata", "application data", "local settings", "windows", "program files", "program files (x86)",
    "programdata", "system volume information", "$recycle.bin", "users", "onedrivetemp"})
CACHE_DIRS = frozenset({"__pycache__", "cache", "caches", "code cache", "temp", "tmp"})
TEMP_SUFFIXES = (".tmp", ".temp", ".crdownload", ".part", ".partial", ".dmp")
TEMP_NAMES = frozenset({"thumbs.db"})
TYPE_GROUPS = {
    "Images": {".jpg", ".jpeg", ".png", ".gif", ".bmp", ".webp", ".heic", ".tif", ".tiff", ".svg", ".raw"},
    "Documents": {".pdf", ".doc", ".docx", ".txt", ".rtf", ".odt", ".md", ".ppt", ".pptx", ".xls", ".xlsx", ".csv"},
    "Archives": {".zip", ".7z", ".rar", ".tar", ".gz", ".tgz", ".bz2", ".xz"},
    "Audio": {".mp3", ".wav", ".flac", ".m4a", ".ogg", ".aac"},
    "Video": {".mp4", ".mkv", ".mov", ".avi", ".webm", ".wmv"},
    "Installers": {".exe", ".msi", ".dmg", ".iso", ".msix"},
    "Code": {".py", ".js", ".ts", ".json", ".html", ".css", ".java", ".c", ".cpp", ".h", ".rs", ".go", ".sh", ".ps1"},
}
_EXT_GROUP = {ext: g for g, exts in TYPE_GROUPS.items() for ext in exts}


# ============================================================ trash_restore
class TrashAdapter(Protocol):
    def list(self) -> "list[dict]":
        """``[{"id", "name", "original_path", "size", "deleted_at"}]`` (``id`` is opaque and adapter-specific)."""

    def restore(self, item_id: str, dest: Path) -> None:
        """Move the item's data to ``dest`` (which does not exist) and forget the Recycle Bin entry."""


class _RealAdapter:
    """Windows Recycle Bin of the system drive, current user only (other users' bins are not readable and skipped)."""

    def __init__(self, bin_dir: "Path | None" = None) -> None:
        self._bin = bin_dir

    def _bin_dir(self) -> "Path | None":
        if self._bin is not None:
            return self._bin
        if os.name != "nt":
            return None
        return Path(os.environ.get("SystemDrive", "C:") + "\\") / "$Recycle.Bin"

    def list(self) -> "list[dict]":
        bd = self._bin_dir()
        if bd is None:
            return []
        out: list[dict] = []
        seen = 0
        try:
            sids = [e.path for e in os.scandir(bd) if e.is_dir(follow_symlinks=False)]
        except OSError:
            return []
        for sid in sids:
            try:
                with os.scandir(sid) as it:
                    for e in it:
                        seen += 1
                        if seen > TRASH_SCAN_MAX:
                            return out
                        if not e.name.startswith("$I") or files_meta._is_link(e):
                            continue
                        try:
                            if e.stat(follow_symlinks=False).st_size > 33_000:
                                continue
                            with open(e.path, "rb") as fh:
                                meta = files_meta._parse_dollar_i(fh.read(33_000))
                        except OSError:
                            continue
                        if meta:
                            meta["name"] = Path(meta["original_path"]).name
                            meta["id"] = f"{os.path.basename(sid)}/{e.name}"
                            out.append(meta)
            except OSError:
                continue
        return out

    def restore(self, item_id: str, dest: Path) -> None:
        bd = self._bin_dir()
        sid, _, ifile = str(item_id).partition("/")
        if (bd is None or not sid or not ifile.startswith("$I") or "/" in ifile or "\\" in ifile
                or sid in (".", "..") or "\\" in sid or ":" in sid):
            raise OSError("bad Recycle Bin item id")
        meta = bd / sid / ifile
        data = bd / sid / ("$R" + ifile[2:])
        if not os.path.lexists(data) or fileops._is_link(data):
            raise OSError("the Recycle Bin data for this item is missing")
        if os.path.lexists(dest):
            raise OSError("destination exists")
        shutil.move(str(data), str(dest))
        try:
            os.unlink(meta)
        except OSError:
            pass


_adapter: "TrashAdapter | None" = None


def set_trash_adapter(a: "TrashAdapter | None") -> None:
    """Test seam: replace the Recycle Bin adapter (``None`` = the real one)."""
    global _adapter
    _adapter = a


def _get_adapter() -> TrashAdapter:
    return _adapter or _RealAdapter()


def _norm_key(p: "str | Path") -> str:
    return os.path.normcase(os.path.normpath(str(p)))


def _unsafe_component(name: str) -> bool:
    """True when ``name`` cannot be acted on exactly as shown (escaped, alias-prone or over-long)."""
    return (not name or name != files_meta._safe_name(name, 10 ** 6) or len(name) > files_meta.NAME_CHARS
            or any(c in name for c in '<>"|?*'))


def _top_excluded(p: Path) -> bool:
    try:
        parts = p.relative_to(file_system._ALLOWED_ROOT).parts
    except ValueError:
        return True
    return bool(parts) and parts[0].casefold() in EXCLUDED_TOP


def _check_dest(dest: Path) -> None:
    root = file_system._ALLOWED_ROOT
    try:
        dest.relative_to(root)
    except ValueError:
        raise fileops.OpError("the destination is outside the allowed folder") from None
    fileops._guard_protected(dest, "restore into")
    if file_system.is_protected(dest):
        raise fileops.OpError("the destination is a protected / secret-looking location")
    if _top_excluded(dest):
        raise fileops.OpError("the destination is inside a system / program / profile folder")
    if os.path.lexists(dest):
        raise fileops.OpError("the destination already exists; nothing was overwritten (choose another 'destination')")
    if not dest.parent.is_dir():
        raise fileops.OpError("the destination folder does not exist (choose another 'destination')")


def _find_item(name: object, original_path: object, deleted_at: object) -> dict:
    has_name = isinstance(name, str) and bool(name.strip())
    has_path = isinstance(original_path, str) and bool(original_path.strip())
    if not has_name and not has_path:
        raise fileops.OpError("give the item's 'name' (and 'original_path' if several share it); see trash_list")
    try:
        raw = _get_adapter().list() or []
    except Exception as e:  # noqa: BLE001 - adapter is OS glue
        raise fileops.OpError(f"could not read the Recycle Bin ({type(e).__name__})") from None
    want_path = None
    if has_path:
        if "\x00" in original_path:  # type: ignore[operator]
            raise fileops.OpError("original_path contains a NUL byte")
        want_path = _norm_key(file_system._ALLOWED_ROOT / original_path.strip())  # type: ignore[union-attr]
    want_name = name.strip().casefold() if has_name else None  # type: ignore[union-attr]
    hits = []
    for r in raw:
        try:
            orig = str(r["original_path"])
            nm = str(r.get("name") or Path(orig).name)
            iid = str(r["id"])
            ts = float(r.get("deleted_at") or 0)
        except (KeyError, TypeError, ValueError):
            continue
        if want_path is not None and _norm_key(orig) != want_path:
            continue
        if want_name is not None and want_name not in (nm.casefold(), Path(orig).name.casefold()):
            continue
        hits.append({"id": iid, "name": nm, "original_path": orig, "size": r.get("size"), "deleted_at": ts})
    if hits and isinstance(deleted_at, str) and deleted_at.strip():
        ts = files_meta._when(deleted_at, "deleted_at")
        hits = [h for h in hits if ts is not None and abs(h["deleted_at"] - ts) <= 2.0]
    if not hits:
        raise fileops.OpError("no such item in the Recycle Bin (see trash_list)")
    if len(hits) > 1:
        shown = "; ".join(f"{files_meta._safe_name(h['original_path'], 80)} deleted "
                          f"{files_meta._iso(h['deleted_at']) or '?'}" for h in hits[:5])
        raise fileops.OpError(f"{len(hits)} items match; narrow it with 'original_path' and 'deleted_at' ({shown})")
    return hits[0]


def _plan_restore(args: dict) -> "tuple[dict, Path]":
    item = _find_item(args.get("name"), args.get("original_path"), args.get("deleted_at"))
    root = file_system._ALLOWED_ROOT
    orig = Path(os.path.normpath(item["original_path"]))
    try:
        orig.relative_to(root)
    except ValueError:
        raise fileops.OpError("that item was deleted from outside the allowed folder; refusing to restore it") from None
    if file_system.is_protected(orig) or _top_excluded(orig):
        raise fileops.OpError("that item came from a protected / system location; refusing to restore it")
    target_raw = args.get("destination")
    if isinstance(target_raw, str) and target_raw.strip():
        dest = fileops._resolve(target_raw, "destination", must_exist=False)
    else:
        dest = fileops._resolve(str(orig), "original path", must_exist=False)
    if _unsafe_component(dest.name):
        raise fileops.OpError("that name is not safe to restore (control / reserved characters or too long); "
                              "choose a plain 'destination'")
    _check_dest(dest)
    return item, dest


def trash_restore(name: object = "", original_path: object = "", deleted_at: object = "",
                  destination: object = "") -> dict:
    item, dest = _plan_restore({"name": name, "original_path": original_path, "deleted_at": deleted_at,
                                "destination": destination})
    try:
        _get_adapter().restore(item["id"], dest)
    except fileops.OpError:
        raise
    except Exception as e:  # noqa: BLE001 - adapter is OS glue; nothing was overwritten (dest did not exist)
        raise fileops.OpError(f"could not restore it ({type(e).__name__}); nothing was changed") from None
    if not os.path.lexists(dest):
        raise fileops.OpError("the Recycle Bin did not restore it; nothing was changed")
    out = {"ok": True, "restored": files_meta._rel(dest), "size": item.get("size"),
           "note": "restored from the Recycle Bin; nothing was overwritten. This is not covered by the undo window (restores always ask, and asked actions have no journaled undo); to put it back, delete the restored file yourself."}
    return file_system.mark_untrusted_file(out, "file")


def _static_restore(args: dict) -> "tuple[str, str] | None":
    nm = files_meta._safe_name(args.get("original_path") or args.get("name") or "?", 80)
    to = args.get("destination")
    where = f" to {files_meta._safe_name(to, 80)}" if isinstance(to, str) and to.strip() else " to where it was"
    return "destructive", f"restores {nm} from the Recycle Bin{where} (never overwrites)"


def _inv_trash_restore(args: dict, device: "str | None") -> "dict | None":
    """Pre-dispatch: the path that will be restored (same checks as the tool; any refusal means 'not undoable')."""
    if args.get("target_device"):
        return None
    _item, dest = _plan_restore(args)
    return {"pre_state": {"restore_to": str(dest)},
            "inverse": {"tool": "file_delete", "args": {"path": str(dest)}, "window_min": FILE_WINDOW_MIN}}


# ============================================================ plans
_PLANS: "OrderedDict[str, dict]" = OrderedDict()
_PLAN_LOCK = threading.Lock()


def get_plan(plan_id: object) -> "dict | None":
    """A stored plan (a copy) for the later approval step; ``None`` when unknown or evicted."""
    with _PLAN_LOCK:
        p = _PLANS.get(plan_id) if isinstance(plan_id, str) else None
        return json.loads(json.dumps(p)) if p else None


def _store(plan_id: str, plan: dict) -> None:
    with _PLAN_LOCK:
        _PLANS[plan_id] = plan
        _PLANS.move_to_end(plan_id)
        while len(_PLANS) > PLAN_STORE_MAX:
            _PLANS.popitem(last=False)


def _fmt(n: "int | float") -> str:
    return fileops._fmt_size(int(n))


def _plan_base(path: object) -> Path:
    base = files_meta._resolve_base(path)
    if not base.is_dir():
        raise fileops.OpError("path must be a folder")
    if fileops._is_link(base):
        raise fileops.OpError("that folder is a link; not followed")
    if _top_excluded(base):
        raise fileops.OpError("system / program / profile folders are never tidied")
    rel = base.relative_to(file_system._ALLOWED_ROOT).parts
    if any(x.startswith(".") for x in rel) or file_system.is_protected(base):
        raise fileops.OpError("hidden (dot) and protected folders are never tidied")
    return base


def _rel_ok(p: Path) -> "str | None":
    """The sandbox-relative path, or None when a name is not safe to act on exactly as written."""
    try:
        parts = p.relative_to(file_system._ALLOWED_ROOT).parts
    except ValueError:
        return None
    if any(_unsafe_component(x) for x in parts):
        return None
    try:
        fileops._check_names(p)
    except fileops.OpError:
        return None
    s = "/".join(parts)
    return s if len(s) <= PATH_MAX_CHARS else None


def _finish(kind: str, base: Path, items: "list[dict]", omitted: int, skipped: dict, stats: dict,
            extra_note: str = "") -> dict:
    items = items[:ITEMS_MAX]
    for i, it in enumerate(items, 1):
        it["n"] = i
    canon = json.dumps([kind, str(base), [(i["action"], i["source"], i.get("destination")) for i in items]])
    plan_id = "plan-" + hashlib.sha256(canon.encode("utf-8")).hexdigest()[:12]
    lines = []
    for it in items:
        if it["action"] == "move":
            lines.append(f"{it['n']}. move {it['source']} -> {it['destination']} ({_fmt(it['bytes'])}; {it['reason']})")
        else:
            lines.append(f"{it['n']}. trash {it['source']} ({_fmt(it['bytes'])}; {it['reason']})")
    calls = [({"tool": "file_move", "args": {"source": i["source"], "destination": i["destination"]}}
              if i["action"] == "move" else {"tool": "file_delete", "args": {"path": i["source"]}}) for i in items]
    trash_bytes = sum(i["bytes"] for i in items if i["action"] == "trash")
    totals = {"items": len(items), "moves": sum(1 for i in items if i["action"] == "move"),
              "trash": sum(1 for i in items if i["action"] == "trash"), "bytes_to_trash": trash_bytes,
              "bytes_to_trash_text": _fmt(trash_bytes),
              "bytes_moved": sum(i["bytes"] for i in items if i["action"] == "move")}
    _store(plan_id, {"plan_id": plan_id, "kind": kind, "base": files_meta._rel(base), "items": items,
                     "totals": totals, "proposed_calls": calls})
    summ = files_meta._scope_summary(stats, len(items), "plan item(s)")
    out = {"ok": True, "plan_id": plan_id, "kind": kind, "base": files_meta._rel(base), "items": items,
           "totals": totals, "plan_text": "\n".join(lines) if lines else "(nothing to propose)",
           "omitted": omitted, "skipped": {k: v for k, v in skipped.items() if v},
           "summary": summ + f" Totals: {totals['moves']} move(s), {totals['trash']} to the Recycle Bin "
                             f"({totals['bytes_to_trash_text']}).{extra_note}",
           "next_step": "PLAN ONLY: nothing was moved or deleted. Show it to the user; only after they approve does "
                        "each item run, one at a time, through file_move / file_delete (each asks and is checkpointed)."
                        f" Plan {plan_id}.",
           "proposed_calls": calls}
    src = file_system.untrusted_source(base)
    return files_meta._mark(out, ["private" if src == "private" else "file"])


def _hash_dups(files: "list[tuple[Path, os.stat_result]]", min_bytes: int, stats: dict) -> list:
    """Groups of byte-identical files (sha256), under a time, per-file and total-bytes budget."""
    deadline = time.monotonic() + HASH_SECONDS
    spent = 0
    by_size: dict[int, list] = defaultdict(list)
    for p, st in files:
        if st.st_size >= max(1, min_bytes):
            by_size[st.st_size].append((p, st))
    groups: list = []
    for size in sorted(by_size, reverse=True):
        cand = by_size[size]
        if len(cand) < 2:
            continue
        if size > HASH_FILE_MAX:
            stats["hash_skipped_big"] = stats.get("hash_skipped_big", 0) + len(cand)
            continue
        by_hash: dict[str, list] = defaultdict(list)
        for p, st in sorted(cand, key=lambda t: str(t[0])):
            if time.monotonic() > deadline or spent + size > HASH_TOTAL_BYTES:
                stats["hash_stopped"] = "the hashing budget ran out"
                break
            h = hashlib.sha256()
            try:
                with files_meta._open_regular(p) as f:
                    for chunk in iter(lambda: f.read(1 << 20), b""):
                        h.update(chunk)
            except (OSError, fileops.OpError):
                continue
            spent += size
            by_hash[h.hexdigest()].append((p, st))
        groups.extend(g for g in by_hash.values() if len(g) > 1)
        if stats.get("hash_stopped"):
            break
    return groups


def _top_file(e: os.DirEntry) -> "os.stat_result | None":
    try:
        if files_meta._is_link(e) or not e.is_file(follow_symlinks=False):
            return None
        return e.stat(follow_symlinks=False)
    except OSError:
        return None


def folder_tidy_plan(path: object = "", mode: object = "type", include_duplicates: object = True,
                     min_duplicate_bytes: object = DUP_MIN_BYTES_DEFAULT, max_items: object = ITEMS_DEFAULT) -> dict:
    base = _plan_base(path)
    m = str(mode or "type").strip().lower()
    if m not in ("type", "date"):
        raise fileops.OpError("mode must be 'type' or 'date'")
    n_max = files_meta._int(max_items, ITEMS_DEFAULT, 1, ITEMS_MAX)
    want_dups = include_duplicates not in (False, "false", "0", 0)
    stats = files_meta._new_stats()
    skipped: dict[str, int] = defaultdict(int)
    deadline = time.monotonic() + MAX_SECONDS
    walked: list = []
    for p, is_dir, st in files_meta._scan(base, deadline, MAX_ENTRIES, stats):
        if not is_dir and _stat.S_ISREG(st.st_mode):
            walked.append((p, st))
    dup_items: list[dict] = []
    trashed: set[str] = set()
    if want_dups:
        mind = files_meta._int(min_duplicate_bytes, DUP_MIN_BYTES_DEFAULT, 1, 1 << 40)
        groups = _hash_dups(walked, mind, stats)
        groups.sort(key=lambda g: (-g[0][1].st_size * (len(g) - 1), str(g[0][0])))
        for g in groups:
            g.sort(key=lambda t: (t[1].st_mtime, len(str(t[0])), str(t[0])))
            keep = g[0][0]
            for p, st in g[1:]:
                rel = _rel_ok(p)
                if rel is None:
                    skipped["unsafe_name"] += 1
                    continue
                dup_items.append({"action": "trash", "source": rel, "bytes": st.st_size,
                                  "reason": f"identical copy of {files_meta._rel(keep)}"})
                trashed.add(str(p))
    moves: list[dict] = []
    taken: set[str] = set()
    try:
        entries = sorted(os.scandir(base), key=lambda e: e.name.lower())
    except OSError as e:
        raise fileops.OpError(f"cannot read the folder ({type(e).__name__})") from None
    for e in entries:
        st = _top_file(e)
        if st is None:
            continue
        p = Path(e.path)
        if e.name.startswith(".") or file_system.is_protected(p):
            skipped["hidden_or_protected"] += 1
            continue
        if str(p) in trashed:
            continue
        if m == "type":
            group = _EXT_GROUP.get(p.suffix.lower(), "Other")
        else:
            try:
                group = datetime.fromtimestamp(st.st_mtime).strftime("%Y-%m")
            except (OverflowError, OSError, ValueError):
                skipped["bad_date"] += 1
                continue
        dst_p = base / group / e.name
        src, dst = _rel_ok(p), _rel_ok(dst_p)
        if src is None or dst is None:
            skipped["unsafe_name"] += 1
            continue
        key = _norm_key(dst_p)
        if os.path.lexists(dst_p) or key in taken or (os.path.lexists(base / group) and not (base / group).is_dir()):
            skipped["destination_exists"] += 1
            continue
        taken.add(key)
        moves.append({"action": "move", "source": src, "destination": dst, "bytes": st.st_size,
                      "reason": f"group '{group}'"})
    items_all = dup_items + moves
    items = items_all[:n_max]
    note = (f" Hashing: {stats['hash_stopped']}." if stats.get("hash_stopped") else "") + \
           (f" {stats['hash_skipped_big']} file(s) too big to hash." if stats.get("hash_skipped_big") else "")
    return _finish("folder_tidy", base, items, len(items_all) - len(items), skipped, stats, note)


def _tree_bytes(d: Path) -> "tuple[int, bool]":
    total, seen = 0, 0
    for dp, dns, fns in os.walk(d, followlinks=False):
        dns[:] = [x for x in dns if not fileops._is_link(Path(dp) / x)]
        for fn in fns:
            seen += 1
            if seen > CACHE_TREE_ENTRIES:
                return total, True
            try:
                total += os.lstat(os.path.join(dp, fn)).st_size
            except OSError:
                pass
    return total, False


def disk_cleanup_plan(path: object = "", min_size_mb: object = 100, older_than_days: object = 180,
                      include_caches: object = True, max_items: object = 50) -> dict:
    base = _plan_base(path)
    min_b = files_meta._int(min_size_mb, 100, 1, 1 << 20) * 1024 * 1024
    days = files_meta._int(older_than_days, 180, 0, 36500)
    n_max = files_meta._int(max_items, 50, 1, ITEMS_MAX)
    want_caches = include_caches not in (False, "false", "0", 0)
    cutoff = time.time() - days * 86400
    stats = files_meta._new_stats()
    skipped: dict[str, int] = defaultdict(int)
    deadline = time.monotonic() + MAX_SECONDS
    cands: list[dict] = []
    queue = [base]
    qi = 0
    while qi < len(queue) and not stats["stopped"]:
        d = queue[qi]
        qi += 1
        stats["dirs"] += 1
        try:
            entries = sorted(os.scandir(d), key=lambda e: e.name.lower())
        except OSError:
            stats["unreadable"] += 1
            continue
        for e in entries:
            if time.monotonic() > deadline:
                stats["stopped"] = "the time limit ran out"
                break
            if stats["entries"] >= MAX_ENTRIES:
                stats["stopped"] = f"the {MAX_ENTRIES}-entry limit was reached"
                break
            stats["entries"] += 1
            try:
                if files_meta._is_link(e):
                    continue
                p = Path(e.path)
                low = e.name.lower()
                if low.startswith(".") or file_system.is_protected(p) or _top_excluded(p):
                    continue
                st = e.stat(follow_symlinks=False)
                if e.is_dir(follow_symlinks=False):
                    if low in CACHE_DIRS:
                        if want_caches:
                            rel = _rel_ok(p)
                            if rel is None:
                                skipped["unsafe_name"] += 1
                                continue
                            size, partial = _tree_bytes(p)
                            cands.append({"action": "trash", "source": rel, "bytes": size,
                                          "reason": "cache / temp folder" + (" (size is a lower bound)" if partial else "")})
                    elif low not in file_search.SKIP_DIRS:
                        queue.append(p)
                elif e.is_file(follow_symlinks=False):
                    why = None
                    if low.endswith(TEMP_SUFFIXES) or low in TEMP_NAMES:
                        why = "temporary file"
                    elif st.st_size >= min_b and st.st_mtime <= cutoff:
                        why = f"big ({_fmt(st.st_size)}) and not changed for over {days} day(s)"
                    if why:
                        rel = _rel_ok(p)
                        if rel is None:
                            skipped["unsafe_name"] += 1
                            continue
                        cands.append({"action": "trash", "source": rel, "bytes": st.st_size, "reason": why})
            except OSError:
                stats["unreadable"] += 1
    cands.sort(key=lambda c: (-c["bytes"], c["source"]))
    items = cands[:n_max]
    return _finish("disk_cleanup", base, items, len(cands) - len(items), skipped, stats)


# ------------------------------------------------------------------ schemas / dispatch
_P = ("Path relative to FILE_SYSTEM_ROOT (the user's home folder), e.g. 'Downloads'. Absolute paths inside the home "
      "folder also work. Empty = the home folder.")
TOOL_DEFINITIONS = [
    {"type": "function", "function": {
        "name": "trash_restore",
        "description": "Restore ONE item from the Recycle Bin (see trash_list) to where it was, or to a new path inside "
                       "your home folder. ALWAYS asks the user first. Never overwrites an existing file. Refuses items "
                       "that came from outside the home folder or from protected places.",
        "parameters": {"type": "object", "properties": {
            "name": {"type": "string", "description": "The item's name as shown by trash_list"},
            "original_path": {"type": "string", "description": "Its original path (to tell same-named items apart)"},
            "deleted_at": {"type": "string", "description": "ISO deletion time, if still ambiguous"},
            "destination": {"type": "string", "description": "Optional new path (inside the home folder, must not exist)"}},
            "required": []}}},
    {"type": "function", "function": {
        "name": "folder_tidy_plan",
        "description": "PROPOSE how to tidy a folder: group its files by type or month and trash identical duplicates. "
                       "Read-only: it never moves or deletes anything; it returns a numbered plan with exact "
                       "source -> destination (or trash) per item, size totals and a plan id for the user to review.",
        "parameters": {"type": "object", "properties": {
            "path": {"type": "string", "description": _P},
            "mode": {"type": "string", "enum": ["type", "date"]},
            "include_duplicates": {"type": "boolean", "description": "Also find identical copies (default true)"},
            "min_duplicate_bytes": {"type": "integer", "description": "Ignore files smaller than this when hashing"},
            "max_items": {"type": "integer", "description": f"Plan size (default {ITEMS_DEFAULT}, max {ITEMS_MAX})"}},
            "required": []}}},
    {"type": "function", "function": {
        "name": "disk_cleanup_plan",
        "description": "PROPOSE what could be cleaned up to free space: big old files, temp files and cache folders. "
                       "Read-only: nothing is deleted; it returns a numbered 'trash' plan with sizes and a plan id.",
        "parameters": {"type": "object", "properties": {
            "path": {"type": "string", "description": _P},
            "min_size_mb": {"type": "integer", "description": "Big-file threshold in MB (default 100)"},
            "older_than_days": {"type": "integer", "description": "Only files unchanged this long (default 180)"},
            "include_caches": {"type": "boolean", "description": "Include cache / temp folders (default true)"},
            "max_items": {"type": "integer", "description": "Plan size (default 50, max 200)"}}, "required": []}}},
]
_ARGS = {
    "trash_restore": lambda a: (a.get("name"), a.get("original_path"), a.get("deleted_at"), a.get("destination")),
    "folder_tidy_plan": lambda a: (a.get("path"), a.get("mode", "type"), a.get("include_duplicates", True),
                                   a.get("min_duplicate_bytes", DUP_MIN_BYTES_DEFAULT), a.get("max_items", ITEMS_DEFAULT)),
    "disk_cleanup_plan": lambda a: (a.get("path"), a.get("min_size_mb", 100), a.get("older_than_days", 180),
                                    a.get("include_caches", True), a.get("max_items", 50)),
}
_FUNCS = {"trash_restore": trash_restore, "folder_tidy_plan": folder_tidy_plan, "disk_cleanup_plan": disk_cleanup_plan}

for _n in ("folder_tidy_plan", "disk_cleanup_plan"):
    policy_decl.declare(_n, policy_decl.ToolPolicy(
        policy="read_only", egress="local", domain="observe",
        runs_on="hub machine (inside the file sandbox; read-only plan, stored in memory)", result_taint="file"))
policy_decl.declare("trash_restore", policy_decl.ToolPolicy(
    policy="gated", egress="local", domain="files_user", static_assess=_static_restore,
    runs_on="hub machine (Recycle Bin of the system drive; restores into the file sandbox, never overwrites)",
    result_taint="file"))

from hub.autonomy import undo as _undo  # noqa: E402  (after the functions it registers)
_undo.register_inverse("trash_restore", _inv_trash_restore)


def run_sync(name: str, args: dict) -> dict:
    a = args if isinstance(args, dict) else {}
    fn = _FUNCS.get(name)
    if fn is None:
        return {"ok": False, "error": f"unknown file tool '{name}'"}
    try:
        return fn(*_ARGS[name](a))
    except Exception as e:  # noqa: BLE001 - expected failures are OpError; anything else is reported, never raised
        return files_meta._err(e)


async def run(name: str, args: dict, origin_device_id: "str | None" = None) -> dict:
    return await asyncio.to_thread(run_sync, name, args)
