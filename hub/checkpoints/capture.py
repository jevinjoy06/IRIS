"""Per-tool capture adapters: snapshot a path the first time a task touches it (``before``), record what it looks
like afterwards (``after``). Sandbox rules stay in ``hub.tools.fileops`` / ``file_system``; this module only calls
their resolvers read-only. Blocking IO: call from a worker thread (``asyncio.to_thread``).

Hook contract (see the C4 integration notes): ``token = before(tool, args, task_id, device)`` right before the
dispatch branch, ``after(token, result)`` right after. Both never raise: a capture failure is recorded as an
``uncovered`` entry, never allowed to break (or silently skip) the tool call.
"""
from __future__ import annotations

import logging
import os
import stat as _stat
from dataclasses import dataclass, field
from pathlib import Path

from hub.checkpoints import store
from hub.tools import file_system, fileops

log = logging.getLogger("iris.checkpoints")

TREE_MAX_ENTRIES = 2000           # a folder with more nodes than this is not captured (uncovered: too_large)
RUN_PYTHON_MAX_BYTES = 50 * 1024 * 1024
RUN_PYTHON_MAX_FILES = 2000
MANIFEST_MAX = 10_000

_DEVICE_NAMES = frozenset({"CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$", *(f"COM{i}" for i in range(0, 10)),
                          *(f"LPT{i}" for i in range(0, 10))})
FILE_TOOLS = {"file_write", "docs_write", "zip_create", "file_move", "file_rename", "file_copy", "file_delete",
              "zip_extract", "run_python"}
_ALWAYS_UNCOVERED = {"execute_command"}


@dataclass
class Token:
    cp: str
    tool: str
    touched: list = field(default_factory=list)        # Paths whose after-state to record
    manifests: list = field(default_factory=list)      # (dir Path, set of path_keys that existed before)
    moves: list = field(default_factory=list)          # (src Path, dest Path)


# ------------------------------------------------------------------ path hygiene
def _bad_text(p: Path) -> bool:
    """ADS (':' after the drive), 8.3 short names and NULs are never captured or restored."""
    s = str(p)
    if "\x00" in s:
        return True
    tail = os.path.splitdrive(s)[1]
    if ":" in tail:
        return True
    for part in Path(tail).parts:
        if fileops._SHORT_NAME.search(part):
            return True
        if os.name == "nt":
            # Win32 drops trailing dots/spaces (``.env.`` is ``.env``) and treats CON/NUL/COM1... as devices
            if part not in ("\\", "/") and part != part.rstrip(". ") :
                return True
            if part.split(".")[0].rstrip(" ").upper() in _DEVICE_NAMES:
                return True
    return False


def sandbox_ok(p: Path) -> bool:
    """True when ``p`` is inside the file sandbox, not a protected location, not a snapshot-store path and
    free of ADS / 8.3 names. The parent is resolved (so a junction in the middle cannot escape)."""
    try:
        if _bad_text(p):
            return False
        root = file_system._ALLOWED_ROOT
        parent = Path(os.path.realpath(p.parent))
        parent.relative_to(root)
        full = parent / p.name
        if file_system.is_protected(full):
            return False
        from hub.autonomy import gate
        if gate.is_protected_path(str(full)):
            return False
        if os.path.normcase(str(full)).startswith(os.path.normcase(str(store.root())) + os.sep):
            return False
        return True
    except (ValueError, OSError, store.StoreError):
        return False


def _lstat(p: Path):
    try:
        return os.lstat(store.lp(p))
    except FileNotFoundError:
        return None


def _is_link_st(p: Path, st) -> bool:
    return _stat.S_ISLNK(st.st_mode) or fileops._is_link(p)


def _readonly(st) -> bool:
    return not (st.st_mode & _stat.S_IWRITE)


# ------------------------------------------------------------------ snapshotting
def snapshot_path(cp: str, tool: str, p: Path, token: "Token | None" = None, *, moved_to: "Path | None" = None,
                  recurse: bool = True) -> None:
    """First-touch snapshot of ``p`` (a file, a folder tree within caps, or a path that does not exist)."""
    if store.has_entry(cp, p):
        return
    if not sandbox_ok(p):
        store.add_entry(cp, tool, p, node="none", existed=False, uncovered="outside_sandbox")
        return
    st = _lstat(p)
    mv = str(moved_to) if moved_to else None
    if st is None:
        store.add_entry(cp, tool, p, node="none", existed=False)
    elif _is_link_st(p, st):
        store.add_entry(cp, tool, p, node="link", existed=True, uncovered="link", moved_to=mv)
    elif _stat.S_ISDIR(st.st_mode):
        nodes = _tree_nodes(p) if recurse else []
        if nodes is None:
            store.add_entry(cp, tool, p, node="dir", existed=True, uncovered="too_large", moved_to=mv)
        else:
            store.add_entry(cp, tool, p, node="dir", existed=True, mtime_ns=st.st_mtime_ns, moved_to=mv)
            for child, cst in nodes:
                _snapshot_node(cp, tool, child, cst)
                if token is not None:
                    token.touched.append(child)
    elif _stat.S_ISREG(st.st_mode):
        _snapshot_node(cp, tool, p, st, moved_to=mv)
    else:
        store.add_entry(cp, tool, p, node="none", existed=True, uncovered="special_file")
    if token is not None:
        token.touched.append(p)


def _tree_nodes(root: Path):
    """Every node below ``root`` (links are not followed) or None when there are more than the cap."""
    out: list = []
    stack = [root]
    while stack:
        d = stack.pop()
        try:
            with os.scandir(store.lp(d)) as it:
                for e in it:
                    cp = Path(d) / e.name
                    st = e.stat(follow_symlinks=False)
                    out.append((cp, st))
                    if len(out) > TREE_MAX_ENTRIES:
                        return None
                    if _stat.S_ISDIR(st.st_mode) and not _is_link_st(cp, st):
                        stack.append(cp)
        except OSError:
            return None
    return out


def _snapshot_node(cp: str, tool: str, p: Path, st, moved_to: "str | None" = None) -> None:
    if not sandbox_ok(p):
        # a child of a captured folder (.env, secrets/, *.pem, .git/config ...): never copy it into the store
        store.add_entry(cp, tool, p, node="file" if _stat.S_ISREG(st.st_mode) else "none", existed=True,
                        uncovered="protected")
        return
    if _is_link_st(p, st):
        store.add_entry(cp, tool, p, node="link", existed=True, uncovered="link")
    elif _stat.S_ISDIR(st.st_mode):
        store.add_entry(cp, tool, p, node="dir", existed=True, mtime_ns=st.st_mtime_ns)
    elif not _stat.S_ISREG(st.st_mode):
        store.add_entry(cp, tool, p, node="none", existed=True, uncovered="special_file")
    elif st.st_size > store.MAX_FILE_BYTES:
        store.add_entry(cp, tool, p, node="file", existed=True, size=st.st_size, mtime_ns=st.st_mtime_ns,
                        readonly=_readonly(st), uncovered="too_large", moved_to=moved_to)
    else:
        try:
            sha, size, _new = store.put_blob(p)
        except store.StoreError as e:
            reason = "too_large" if str(e) == "too_large" else "store_error"
            store.add_entry(cp, tool, p, node="file", existed=True, size=st.st_size, mtime_ns=st.st_mtime_ns,
                            readonly=_readonly(st), uncovered=reason, moved_to=moved_to)
            return
        except OSError:
            store.add_entry(cp, tool, p, node="file", existed=True, size=st.st_size, mtime_ns=st.st_mtime_ns,
                            readonly=_readonly(st), uncovered="unreadable", moved_to=moved_to)
            return
        store.add_entry(cp, tool, p, node="file", existed=True, size=size, mtime_ns=st.st_mtime_ns, sha=sha,
                        readonly=_readonly(st), blob=sha, blob_bytes=size, moved_to=moved_to)


def _manifest_keys(d: Path) -> "set[str] | None":
    nodes = _walk_all(d)
    return None if nodes is None else {store.path_key(p) for p, _ in nodes}


def _walk_all(d: Path, limit: int = MANIFEST_MAX):
    out = []
    stack = [d]
    while stack:
        cur = stack.pop()
        try:
            with os.scandir(store.lp(cur)) as it:
                for e in it:
                    cp = Path(cur) / e.name
                    st = e.stat(follow_symlinks=False)
                    out.append((cp, st))
                    if len(out) > limit:
                        return None
                    if _stat.S_ISDIR(st.st_mode) and not _is_link_st(cp, st):
                        stack.append(cp)
        except OSError:
            return None
    return out


# ------------------------------------------------------------------ before / after
def _resolve_write(raw) -> Path:
    return file_system._safe_path(str(raw).strip())


def before(tool: str, args: dict, task_id: "str | None", device: "str | None" = None, *,
           journal_id: "int | None" = None, session_id: "str | None" = None, goal_id: "str | None" = None,
           plan_id: "str | None" = None) -> "Token | None":
    """Snapshot what ``tool(args)`` is about to change. Returns a token for ``after`` (None: nothing to do)."""
    if not task_id or not store.enabled():
        return None
    remote = isinstance(args, dict) and args.get("target_device") not in (None, "", "local", "hub")
    is_uncovered = (tool in _ALWAYS_UNCOVERED or tool.startswith("mcp__") or remote
                    or (tool == "run_python" and not (isinstance(args, dict) and args.get("allow_writes_to"))))
    if not (tool in FILE_TOOLS or is_uncovered):
        return None
    try:
        cp = store.open_checkpoint(task_id, origin_device=device, session_id=session_id, goal_id=goal_id,
                                   plan_id=plan_id)
        if is_uncovered:
            reason = "remote_device" if remote else f"tool:{tool.split('(')[0][:60]}"
            store.add_uncovered(cp, tool, reason)
            return None
        tok = Token(cp, tool)
        a = args if isinstance(args, dict) else {}
        _dispatch(tok, tool, a)
        return tok
    except fileops.OpError:
        return None            # path refused by the sandbox: the tool refuses it too, nothing to snapshot
    except PermissionError:
        return None
    except Exception:  # noqa: BLE001 - capture must never break the tool call; say so in the checkpoint
        log.exception("checkpoint capture failed for %s", tool)
        try:
            cp = store.open_checkpoint(task_id)
            store.add_uncovered(cp, tool, "capture_error")
        except Exception:  # noqa: BLE001
            log.exception("could not record the capture failure")
        return None


def _dispatch(tok: Token, tool: str, a: dict) -> None:
    cp = tok.cp
    if tool in ("file_write", "docs_write"):
        p = (fileops.literal_path(a.get("path"), "path", must_exist=False) if tool == "docs_write"
             else _resolve_write(a.get("path")))
        snapshot_path(cp, tool, p, tok)
    elif tool in ("file_move", "file_rename"):
        src = fileops.literal_path(a.get("source" if tool == "file_move" else "path"), "source")
        if tool == "file_move":
            dest = fileops._dest_for(src, a.get("destination"))
        else:
            name = str(a.get("new_name") or "").strip()
            dest = src.with_name(name)
        snapshot_path(cp, tool, src, tok, moved_to=dest)
        snapshot_path(cp, tool, dest, tok)
        store.set_moved_to(cp, src, dest)
        tok.moves.append((src, dest))
    elif tool == "file_copy":
        src = fileops._resolve(a.get("source"), "source")
        dest = fileops._dest_for(src, a.get("destination"))
        snapshot_path(cp, tool, dest, tok)
        if src.is_dir():
            tok.manifests.append((dest, set()))
    elif tool == "file_delete":
        snapshot_path(cp, tool, fileops.literal_path(a.get("path")), tok)
    elif tool == "zip_create":
        src = fileops._resolve(a.get("source"), "source")
        if a.get("destination") in (None, ""):
            dest = src.with_name(src.name + ".zip") if src.is_dir() else src.with_suffix(".zip")
        else:
            dest = fileops._resolve(a.get("destination"), "destination", must_exist=False)
            if dest.is_dir():
                dest = dest / (src.name + ".zip")
        snapshot_path(cp, tool, dest, tok)
    elif tool == "zip_extract":
        src = fileops._resolve(a.get("path"))
        dest = (src.with_suffix("") if a.get("destination") in (None, "")
                else fileops._resolve(a.get("destination"), "destination", must_exist=False))
        snapshot_path(cp, tool, dest, tok, recurse=False)
        keys = _manifest_keys(dest) if dest.is_dir() else set()
        if keys is None:
            store.add_entry(cp, tool, dest, node="dir", existed=True, uncovered="too_large")
        else:
            tok.manifests.append((dest, keys))
    elif tool == "run_python":
        d = _resolve_write(a.get("allow_writes_to"))
        _dispatch_run_python(tok, d)


def _dispatch_run_python(tok: Token, d: Path) -> None:
    """Snapshot every file of the allowed folder when it is small enough (<= 50 MB, <= 2000 files), else say so."""
    if not sandbox_ok(d) or not d.is_dir():
        store.add_uncovered(tok.cp, "run_python", "outside_sandbox" if not sandbox_ok(d) else "no_folder")
        return
    nodes = _walk_all(d, RUN_PYTHON_MAX_FILES)
    total = sum(st.st_size for _, st in nodes) if nodes is not None else 0
    if nodes is None or total > RUN_PYTHON_MAX_BYTES:
        store.add_entry(tok.cp, "run_python", d, node="dir", existed=True, uncovered="too_large")
        return
    for child, st in nodes:
        if not store.has_entry(tok.cp, child):
            _snapshot_node(tok.cp, "run_python", child, st)
        tok.touched.append(child)
    tok.manifests.append((d, {store.path_key(c) for c, _ in nodes}))


def after(tok: "Token | None", result: object = None) -> None:
    """Record the post-state of everything ``before`` touched. A failed tool leaves the entries as they are
    (``nothing`` at rollback, since the state still matches the before-state)."""
    if tok is None:
        return
    try:
        ok = not (isinstance(result, dict) and result.get("ok") is False)
        for p in tok.touched:
            _record_after(tok.cp, p)
        for d, pre in tok.manifests:
            if ok and d.is_dir():
                _record_new(tok, d, pre)
    except Exception:  # noqa: BLE001
        log.exception("checkpoint after-hook failed for %s", tok.tool)
        try:
            store.add_uncovered(tok.cp, tok.tool, "capture_error")
        except Exception:  # noqa: BLE001
            log.exception("could not record the capture failure")


def _record_after(cp: str, p: Path) -> None:
    st = _lstat(p)
    if st is None:
        store.set_after(cp, p, exists=False)
        return
    sha = None
    if _stat.S_ISREG(st.st_mode) and st.st_size <= store.MAX_FILE_BYTES:
        try:
            sha = store.sha256_file(p)
        except OSError:
            sha = None
    node = "dir" if _stat.S_ISDIR(st.st_mode) else ("file" if _stat.S_ISREG(st.st_mode) else None)
    store.set_after(cp, p, exists=True, size=st.st_size, mtime_ns=st.st_mtime_ns, sha=sha, node=node)


def _record_new(tok: Token, d: Path, pre_keys: set) -> None:
    """Files that did not exist before (extract / copy tree / run_python): recorded ``existed=false`` so a
    rollback sends them to the Recycle Bin; existing ones just get their after-state."""
    nodes = _walk_all(d)
    if nodes is None:
        store.add_entry(tok.cp, tok.tool, d, node="dir", existed=True, uncovered="too_large")
        return
    for child, st in sorted(nodes, key=lambda n: len(n[0].parts)):
        key = store.path_key(child)
        if key in pre_keys:
            _record_after(tok.cp, child)
            continue
        if _is_link_st(child, st):
            store.add_entry(tok.cp, tok.tool, child, node="link", existed=False, uncovered="link")
            continue
        node = "dir" if _stat.S_ISDIR(st.st_mode) else "file"
        store.add_entry(tok.cp, tok.tool, child, node=node, existed=False)
        _record_after(tok.cp, child)
    # entries recorded earlier whose file the code deleted
    for e in store.entries(tok.cp):
        if e["after_exists"] is None and store.path_key(e["path"]).startswith(store.path_key(d) + os.sep):
            _record_after(tok.cp, Path(e["path"]))
