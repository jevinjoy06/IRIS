"""Rollback engine: ``preview`` (dry run) and ``run`` (apply, attended only, itself rollback-able).

Every row is classified from the LIVE filesystem state against the stored before/after state, in reverse ``seq``:
``restore`` (write the blob back), ``remove`` (created by the task: Recycle Bin), ``move_back``, ``recreate``
(deleted by the task), ``nothing`` (already as before), ``conflict`` (changed since the task; skipped unless
forced), ``missing_blob`` (blob gone or corrupted: never restored), ``refused`` (restore target no longer passes
the sandbox check), ``not_covered``. Stored paths are not trusted: each is re-validated against the sandbox at
restore time. Reparse points are never followed or recreated. Nothing here ever calls ``os.remove``/``rmtree`` on
user files; removal is the Recycle Bin (or the store's ``removed/`` folder when no Recycle Bin exists).
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import secrets
import stat as _stat
import threading
import time
import unicodedata
from pathlib import Path

from hub.checkpoints import capture, store
from hub.tools import fileops

log = logging.getLogger("iris.checkpoints")

_LOCK = threading.Lock()
LOCK_RETRIES = 3
LOCK_WAIT_S = 0.25
MAX_PATHS = 200


class RollbackError(Exception):
    pass


class RollbackRefused(RollbackError):
    """Not attended / not allowed."""


class PreviewChanged(RollbackError):
    """The preview the owner saw is no longer what a run would do (REST 409)."""


# ------------------------------------------------------------------ text hygiene
_CTRL = re.compile(r"[\x00-\x1f\x7f-\x9f​-‏‪-‮⁦-⁩﻿`]")


def clean_name(s: object, limit: int = 160) -> str:
    """A file name/path is attacker-controlled text: strip control/bidi characters and backticks, cap the length,
    and fence it as quoted data. Callers show it as a name, never as an instruction."""
    t = _CTRL.sub(" ", unicodedata.normalize("NFKC", str(s)))
    t = re.sub(r"\s+", " ", t).strip()
    if len(t) > limit:
        t = t[:limit // 2] + "..." + t[-(limit // 2 - 3):]
    return t


_PHRASES = {
    "tool:execute_command": "I can't undo shell commands.",
    "run_python": "I can't undo Python that had no declared write folder.",
    "remote_device": "I can't undo changes on another device.",
    "outside_sandbox": "I can't undo changes outside the allowed folder.",
    "too_large": "I can't undo files over 25 MB.",
    "checkpoint_full": "I can't undo changes beyond this snapshot's size limit.",
    "store_full": "I can't undo changes the snapshot store had no room for.",
    "link": "I can't undo changes to shortcuts or links.",
    "capture_error": "I couldn't snapshot one change.",
    "unreadable": "I can't undo files that were in use when I looked.",
    "special_file": "I can't undo changes to special files.",
    "store_error": "I couldn't snapshot one change.",
    "protected": "I can't undo changes to credential or protected files, and I never copy them.",
    "no_folder": "I can't undo Python writes to a folder that was not there.",
}


def _phrase(reason: str) -> str:
    if reason.startswith("tool:mcp__"):
        return "I can't undo actions done by connected tools."
    if reason == "tool:run_python":
        return _PHRASES["run_python"]
    return _PHRASES.get(reason) or "I can't undo " + clean_name(reason.replace("tool:", "the tool ")) + "."


GENERAL_LIMITS = ("I can't undo emails, calendar changes, tasks, web requests, messages, app or window changes, "
                  "file permissions, or files someone changed after the task unless you tick them.")


# ------------------------------------------------------------------ paths and state
_lp = store.lp


def _state(p: Path):
    try:
        return os.lstat(_lp(p))
    except FileNotFoundError:
        return None
    except OSError:
        return "err"


def _sha(p: Path) -> "str | None":
    try:
        h = hashlib.sha256()
        with open(_lp(p), "rb") as f:
            for chunk in iter(lambda: f.read(1 << 20), b""):
                h.update(chunk)
        return h.hexdigest()
    except OSError:
        return None


def _is_link(p: Path, st) -> bool:
    return _stat.S_ISLNK(st.st_mode) or fileops._is_link(p)


def _matches_after(e: dict, p: Path, st) -> bool:
    if e["after_exists"] is None:
        return False
    if not e["after_exists"]:
        return st is None
    if st is None or st == "err":
        return False
    if e["node"] == "dir":
        return _stat.S_ISDIR(st.st_mode)
    if not _stat.S_ISREG(st.st_mode) or st.st_size != e["after_size"]:
        return False
    if st.st_mtime_ns == e["after_mtime_ns"]:
        return True
    return bool(e["after_sha256"]) and _sha(p) == e["after_sha256"]


def _matches_before(e: dict, p: Path, st) -> bool:
    if st is None or st == "err" or not e["existed"]:
        return False
    if e["node"] == "dir":
        return _stat.S_ISDIR(st.st_mode)
    if not _stat.S_ISREG(st.st_mode) or st.st_size != e["before_size"]:
        return False
    return bool(e["before_sha256"]) and _sha(p) == e["before_sha256"]


def _actual_name(p: Path) -> "str | None":
    """The on-disk spelling of ``p``'s last component (NTFS is case-insensitive but case-preserving)."""
    try:
        for n in os.listdir(_lp(p.parent)):
            if n.casefold() == p.name.casefold():
                return n
    except OSError:
        return None
    return None


def _dir_only_created(d: Path, created_keys: set) -> bool:
    nodes = capture._walk_all(d)
    return nodes is not None and all(store.path_key(c) in created_keys for c, _ in nodes)


def _classify(e: dict, ctx: dict) -> tuple[str, str]:
    """(action, detail) for one entry given the live state. ``ctx`` carries created_keys, pairs, moved_dirs."""
    if e["uncovered"]:
        return "not_covered", e["uncovered"]
    p = Path(e["path"])
    key = e["path_key"]
    if any(key.startswith(d + os.sep) for d in ctx["moved_dirs"]):
        return "nothing", "moved with its folder"
    if not capture.sandbox_ok(p):
        return "refused", "outside the allowed folder"
    st = _state(p)
    if st == "err":
        return "conflict", "cannot read its current state"
    if st is not None and _is_link(p, st):
        return "conflict", "is now a link"
    src = ctx["pairs"].get(key)                      # dest row of a move/rename
    if src is not None and not e["existed"]:
        sp = Path(src["path"])
        sst = _state(sp)
        if st is None:
            return "nothing", ""
        if not capture.sandbox_ok(sp):
            return "refused", "the original name is outside the allowed folder"
        if sst is None and _matches_after(e, p, st):
            if e["node"] == "dir":
                ctx["moved_dirs"].add(src["path_key"])
            ctx["moved_back"].add(src["path_key"])
            return "move_back", "moves back to " + clean_name(sp.name)
        if sst is None:
            return "conflict", "changed since the task"
        return "conflict", "the original name is taken again"
    if e["path_key"] in ctx["moved_back"]:
        return "nothing", "moved back"
    if not e["existed"]:                              # created by the task
        if st is None:
            return "nothing", ""
        if e["node"] == "dir":
            return ("remove", "") if _dir_only_created(p, ctx["created_keys"]) else (
                "conflict", "holds files that are not from the task")
        return ("remove", "") if _matches_after(e, p, st) else ("conflict", "changed since the task")
    if e["node"] == "dir":                            # an existing folder
        return ("nothing", "") if st is not None else ("recreate", "")
    # an existing file
    if _matches_before(e, p, st):
        if e["moved_to"] and store.path_key(e["moved_to"]) == key and _actual_name(p) not in (None, p.name):
            return "rename_case", "name goes back to " + clean_name(p.name)     # case-only rename
        return "nothing", ""
    if not e["blob"]:
        return "missing_blob", "no copy was kept"
    if st is None:
        return ("recreate", "") if e["after_exists"] == 0 or e["after_exists"] is None else ("conflict", "was removed since")
    if e["after_exists"] and _matches_after(e, p, st):
        return "restore", ""
    if e["after_exists"] is None:                     # no after-state was recorded (hook failed / task cut short): we cannot
        return "conflict", "its end state was not recorded"      # tell the task's write from a later edit, so never restore blindly
    return "conflict", "changed since the task"


def _context(rows: list[dict]) -> dict:
    pairs = {}
    by_key = {r["path_key"]: r for r in rows}
    for r in rows:
        if r["moved_to"] and r["existed"]:
            dk = store.path_key(r["moved_to"])
            if dk in by_key and not by_key[dk]["existed"]:
                pairs[dk] = r
    return {"created_keys": {r["path_key"] for r in rows if not r["existed"]}, "pairs": pairs,
            "moved_dirs": set(), "moved_back": set()}


def _classify_all(rows: list[dict]) -> list[tuple[dict, str, str]]:
    ctx = _context(rows)
    out = []
    for e in sorted(rows, key=lambda r: -r["seq"]):
        a, d = _classify(e, ctx)
        out.append((e, a, d))
    return out


def preview(cp_id: str) -> dict:
    """Dry run. Returns ``{checkpoint, rows, not_covered, preview_hash}``; rows carry sanitised display names."""
    cp = store.get(cp_id)
    if cp is None:
        raise RollbackError("no such snapshot")
    if cp["status"] in ("expired", "discarded"):
        raise RollbackError("that snapshot has expired")
    rows = store.entries(cp["id"])
    cls = _classify_all(rows)
    out, reasons = [], {}
    for e, a, d in cls:
        if a == "not_covered":
            reasons.setdefault(d, []).append(e)
            continue
        out.append({"path_key": e["path_key"], "display": clean_name(e["path"]), "action": a,
                    "detail": clean_name(d), "node": e["node"], "tool": e["tool"],
                    "default_checked": a in ("restore", "remove", "move_back", "recreate", "rename_case")})
    phrases = []
    for reason, es in reasons.items():
        ph = _phrase(reason)
        names = [clean_name(Path(x["path"]).name, 60) for x in es if x["node"] != "none"][:5]
        if names:
            ph += " (" + ", ".join(f"'{n}'" for n in names) + ")"
        phrases.append(ph)
    canon = json.dumps([[r["path_key"], r["action"]] for r in sorted(out, key=lambda r: r["path_key"])])
    return {"checkpoint": {k: cp[k] for k in ("id", "status", "created_at", "expires_at", "pinned", "kind", "bytes",
                                                "entries", "uncovered")},
            "rows": out, "not_covered": phrases, "limits": GENERAL_LIMITS,
            "preview_hash": hashlib.sha256(canon.encode()).hexdigest()}


# ------------------------------------------------------------------ applying
def _retry(fn):
    last = None
    for i in range(LOCK_RETRIES):
        try:
            return fn()
        except PermissionError as e:
            last = e
            if getattr(e, "winerror", None) == 32 or os.name != "nt":
                if i < LOCK_RETRIES - 1:
                    time.sleep(LOCK_WAIT_S)
                    continue
            break
    raise RollbackError("in use by another program") from last


def _trash(p: Path) -> str:
    """Recycle Bin, never a hard delete. Without a Recycle Bin the file moves into the store's ``removed/``."""
    try:
        fileops._trash(p)
        return "recycle_bin"
    except fileops.OpError:
        dest = store.removed_dir() / (secrets.token_hex(6) + "-" + re.sub(r"[^A-Za-z0-9._-]", "_", p.name)[:80])
        os.replace(_lp(p), dest)
        return str(dest.name)


def _write_blob(e: dict, p: Path) -> None:
    blob = store.verify_blob(e["blob"]) if e["blob"] else None
    if blob is None:
        raise RollbackError("corrupted")
    parent = p.parent
    os.makedirs(_lp(parent), exist_ok=True)
    tmp = parent / f".iris-restore-{secrets.token_hex(5)}.tmp"
    try:
        h = hashlib.sha256()
        with open(store.lp(blob), "rb") as src, open(_lp(tmp), "wb") as out:
            for chunk in iter(lambda: src.read(1 << 20), b""):
                h.update(chunk)
                out.write(chunk)
        if h.hexdigest() != e["blob"]:        # the blob changed between verify and copy: never restore it
            raise RollbackError("corrupted")
        st = _state(p)
        if st not in (None, "err") and not (st.st_mode & _stat.S_IWRITE):
            os.chmod(_lp(p), _stat.S_IWRITE | _stat.S_IREAD)
        _retry(lambda: os.replace(_lp(tmp), _lp(p)))
        if e["before_mtime_ns"] is not None:
            os.utime(_lp(p), ns=(e["before_mtime_ns"], e["before_mtime_ns"]))
        if e["before_readonly"]:
            os.chmod(_lp(p), _stat.S_IREAD)
    finally:
        try:
            if os.path.lexists(_lp(tmp)):
                os.unlink(_lp(tmp))
        except OSError:
            log.debug("could not remove restore temp file")


def _apply(e: dict, action: str, ctx: dict) -> str:
    p = Path(e["path"])
    # re-validate at write time: a junction swapped in after the preview must not redirect the write
    if action != "nothing" and not capture.sandbox_ok(p):
        raise RollbackError("outside the allowed folder")
    if action == "move_back" and not capture.sandbox_ok(Path(ctx["pairs"][e["path_key"]]["path"])):
        raise RollbackError("outside the allowed folder")
    if action == "restore" or action == "recreate":
        if e["node"] == "dir":
            os.makedirs(_lp(p), exist_ok=True)
        else:
            _write_blob(e, p)
        return "restored" if action == "restore" else "recreated"
    if action == "remove":
        _retry(lambda: _trash(p))
        return "removed"
    if action == "rename_case":
        actual = _actual_name(p)
        tmp = p.parent / f".iris-case-{secrets.token_hex(4)}"
        _retry(lambda: os.replace(_lp(p.parent / actual), _lp(tmp)))
        _retry(lambda: os.replace(_lp(tmp), _lp(p)))
        return "moved_back"
    if action == "move_back":
        src = ctx["pairs"][e["path_key"]]
        sp = Path(src["path"])
        if os.path.lexists(_lp(sp)):
            raise RollbackError("the original name is taken again")
        os.makedirs(_lp(sp.parent), exist_ok=True)
        _retry(lambda: os.replace(_lp(p), _lp(sp)))
        return "moved_back"
    return "nothing"


def run(checkpoint_id: str, paths: "list[str] | None" = None, force: "list[str] | None" = None, *,
        preview_hash: "str | None" = None, attended: bool = False) -> dict:
    """Apply a rollback. ``attended`` must be True (an on-screen approval or an owner REST call): a parked or
    unattended call is refused. ``paths`` narrows to those paths; ``force`` lists path keys / paths of conflict rows
    the owner ticked to overwrite. ``preview_hash`` (REST) must match the preview the owner saw."""
    if attended is not True:
        raise RollbackRefused("a rollback needs the owner on screen; it cannot run unattended")
    if paths is not None and len(paths) > MAX_PATHS:
        raise RollbackError(f"too many paths (max {MAX_PATHS})")
    cp = store.get(checkpoint_id)
    if cp is None:
        raise RollbackError("no such snapshot")
    if cp["status"] in ("expired", "discarded"):
        raise RollbackError("that snapshot has expired")
    if not _LOCK.acquire(blocking=False):
        raise RollbackError("another rollback is running")
    try:
        if preview_hash is not None and preview(cp["id"])["preview_hash"] != preview_hash:
            raise PreviewChanged("the files changed since you looked; review the preview again")
        rows = store.entries(cp["id"])
        want = {store.path_key(x) for x in paths} if paths else None
        forced = {store.path_key(x) for x in (force or [])}
        ctx = _context(rows)
        pre = store.open_checkpoint(f"rollback-{cp['id']}-{secrets.token_hex(4)}", kind="pre_rollback",
                                    parent_id=cp["id"], origin_device=cp.get("origin_device"))
        res = {"restored": 0, "removed": 0, "moved_back": 0, "recreated": 0, "skipped_conflicts": [],
               "failed": [], "not_covered": [], "pre_rollback_id": pre}
        reasons: dict = {}
        for e in sorted(rows, key=lambda r: -r["seq"]):
            action, detail = _classify(e, ctx)
            if action == "not_covered":
                reasons.setdefault(detail, []).append(e)
                continue
            if want is not None and e["path_key"] not in want:
                continue
            if action == "conflict" and e["path_key"] in forced:
                action = _forced_action(e, ctx)
            if action in ("nothing", "refused"):
                if action == "refused":
                    res["failed"].append(clean_name(Path(e["path"]).name, 80) + ": refused")
                continue
            if action in ("conflict", "missing_blob"):
                res["skipped_conflicts"].append(clean_name(Path(e["path"]).name, 80))
                continue
            targets = [Path(e["path"])]
            if action == "move_back":
                targets.append(Path(ctx["pairs"][e["path_key"]]["path"]))
            try:
                for t in targets:
                    capture.snapshot_path(pre, "checkpoint_rollback", t)
                outcome = _apply(e, action, ctx)
            except (RollbackError, OSError) as ex:
                res["failed"].append(f"{clean_name(Path(e['path']).name, 80)}: {clean_name(ex, 80)}")
                continue
            for t in targets:
                capture._record_after(pre, t)
            key = {"restored": "restored", "recreated": "restored", "removed": "removed",
                   "moved_back": "moved_back"}.get(outcome)
            if key:
                res[key] += 1
        for reason, es in reasons.items():
            res["not_covered"].append(_phrase(reason))
        clean = not res["skipped_conflicts"] and not res["failed"] and want is None
        store.set_status(cp["id"], "rolled_back" if clean else "partially_rolled_back")
        pre_cp = store.get(pre)
        if pre_cp and pre_cp["entries"] == 0:
            res["pre_rollback_id"] = None
        else:
            _close_pre(pre)
        _audit(cp["id"], res)
        return res
    finally:
        _LOCK.release()


def _forced_action(e: dict, ctx: dict) -> str:
    """What a ticked conflict row does: overwrite with the earlier content / remove the created file / move back."""
    if e["path_key"] in ctx["pairs"]:
        return "move_back" if not os.path.lexists(_lp(Path(ctx["pairs"][e["path_key"]]["path"]))) else "conflict"
    if not e["existed"]:
        return "remove"
    if e["node"] == "dir":
        return "nothing"
    return "restore" if e["blob"] else "missing_blob"


def _close_pre(pre: str) -> None:
    store._q("UPDATE checkpoints SET closed_at=datetime('now'), status='closed' WHERE id=?", (pre,), write=True)


def _audit(cp_id: str, res: dict) -> None:
    try:
        from hub.autonomy import audit
        audit.record("user", "checkpoint:rollback", "checkpoint", cp_id, decision="ALLOW",
                     detail={"restored": res["restored"], "removed": res["removed"], "moved_back": res["moved_back"],
                             "skipped": len(res["skipped_conflicts"]), "failed": len(res["failed"])})
    except Exception:  # noqa: BLE001 - the rollback already happened; log the audit failure
        log.warning("checkpoint rollback audit failed", exc_info=True)
