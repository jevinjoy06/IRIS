"""Checkpoint store: SQLite tables, a content-addressed blob store, caps, TTL / LRU eviction, orphan-blob GC.

Layout: ``paths.data_dir()/iris-checkpoints/blobs/<sha[:2]>/<sha>``. Every filesystem path below the store root is
built from a validated id (``c_`` + 10 hex) or a validated sha256 (64 hex), never from caller text, so a crafted id
cannot traverse out of the root. The root itself must not be a link/junction. ``iris-checkpoints`` is a protected
name for every tool (``gate._PROTECTED_RES``/``file_system._PROTECTED_DIRS``).
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import re
import secrets
import sqlite3
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from hub import memory, paths

log = logging.getLogger("iris.checkpoints")

STORE_DIR_NAME = "iris-checkpoints"
MAX_FILE_BYTES = 25 * 1024 * 1024
MAX_CHECKPOINT_BYTES = 200 * 1024 * 1024
MAX_ENTRIES = 2000
MAX_STORE_BYTES = 2 * 1024 * 1024 * 1024
MAX_CHECKPOINTS = 30
TTL_DAYS = 7
PIN_MAX_DAYS = 30
NO_EVICT_S = 3600
SWEEP_EVERY_S = 6 * 3600
BLOB_GRACE_S = 600

_ID_RE = re.compile(r"^c_[0-9a-f]{10}$")
_SHA_RE = re.compile(r"^[0-9a-f]{64}$")

SCHEMA = """
CREATE TABLE IF NOT EXISTS checkpoints (id TEXT PRIMARY KEY,
  task_id TEXT NOT NULL UNIQUE, session_id TEXT, goal_id TEXT, plan_id TEXT, origin_device TEXT,
  created_at TEXT NOT NULL, closed_at TEXT, expires_at TEXT NOT NULL, pinned INTEGER NOT NULL DEFAULT 0,
  status TEXT NOT NULL CHECK (status IN ('open','closed','rolled_back','partially_rolled_back','expired','discarded')),
  kind TEXT NOT NULL DEFAULT 'task' CHECK (kind IN ('task','pre_rollback')), parent_id TEXT,
  bytes INTEGER NOT NULL DEFAULT 0, entries INTEGER NOT NULL DEFAULT 0, uncovered INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS checkpoint_entries (id INTEGER PRIMARY KEY AUTOINCREMENT, checkpoint_id TEXT NOT NULL,
  seq INTEGER NOT NULL, tool TEXT NOT NULL, journal_id INTEGER, path TEXT NOT NULL, path_key TEXT NOT NULL,
  node TEXT NOT NULL CHECK (node IN ('file','dir','link','none')), existed INTEGER NOT NULL,
  before_size INTEGER, before_mtime_ns INTEGER, before_sha256 TEXT, before_readonly INTEGER, blob TEXT,
  moved_to TEXT, after_exists INTEGER, after_size INTEGER, after_mtime_ns INTEGER, after_sha256 TEXT,
  uncovered TEXT,
  UNIQUE (checkpoint_id, path_key));
CREATE INDEX IF NOT EXISTS idx_ckpt_entries_cp ON checkpoint_entries(checkpoint_id, seq);
"""


class StoreError(Exception):
    pass


def init_tables(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)
    conn.commit()


def _conn() -> sqlite3.Connection:
    conn = memory._connect()
    conn.executescript(SCHEMA)          # idempotent; makes the store usable without a started runtime
    return conn


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def enabled() -> bool:
    if os.environ.get("IRIS_CHECKPOINTS", "1").strip().lower() in ("0", "false", "off", "no"):
        return False
    try:
        from hub import settings
        if "checkpoints_enabled" in settings.SCHEMA:
            return bool(settings.get("checkpoints_enabled"))
    except Exception:  # noqa: BLE001 - settings unavailable: default on
        pass
    return True


def path_key(p: "str | os.PathLike") -> str:
    """Case-insensitive, separator-normalised key (Windows paths are case-insensitive)."""
    return os.path.normcase(os.path.normpath(str(p))).casefold()


# ---------------------------------------------------------------- root and blobs
def _is_link(p: Path) -> bool:
    try:
        return p.is_symlink() or (hasattr(p, "is_junction") and p.is_junction())
    except OSError:
        return True


def root() -> Path:
    """The store root, created owner-only. Refuses when the root (or its blobs dir) is a link/junction."""
    r = paths.data_dir() / STORE_DIR_NAME
    if os.path.lexists(r) and _is_link(r):
        raise StoreError("snapshot folder is a link; refusing to use it")
    if not r.exists():
        r.mkdir(parents=True, exist_ok=True)
        try:
            paths.restrict_to_owner(r)
        except Exception:  # noqa: BLE001 - best effort permissions
            log.debug("could not restrict %s", r)
    b = r / "blobs"
    if os.path.lexists(b) and _is_link(b):
        raise StoreError("snapshot blob folder is a link; refusing to use it")
    b.mkdir(exist_ok=True)
    return r


def valid_id(cp_id: object) -> str:
    if not isinstance(cp_id, str) or not _ID_RE.match(cp_id):
        raise StoreError("invalid checkpoint id")
    return cp_id


def blob_path(sha: object) -> Path:
    if not isinstance(sha, str) or not _SHA_RE.match(sha):
        raise StoreError("invalid blob id")
    return root() / "blobs" / sha[:2] / sha


def removed_dir() -> Path:
    d = root() / "removed"
    d.mkdir(exist_ok=True)
    return d


def put_blob(src: Path, limit: "int | None" = None) -> tuple[str, int, bool]:
    """Stream-copy ``src`` into the blob store (tmp file then ``os.replace``). Returns (sha256, size, is_new).
    Raises ``StoreError('too_large')`` when the file exceeds the per-file cap (also if it grows while copying)."""
    limit = MAX_FILE_BYTES if limit is None else limit
    rt = root()
    tmp = rt / "blobs" / f".tmp-{secrets.token_hex(6)}"
    h = hashlib.sha256()
    size = 0
    try:
        with open(lp(src), "rb") as f, open(tmp, "wb") as out:
            while True:
                chunk = f.read(1 << 20)
                if not chunk:
                    break
                size += len(chunk)
                if size > limit:
                    raise StoreError("too_large")
                h.update(chunk)
                out.write(chunk)
        sha = h.hexdigest()
        dest = blob_path(sha)
        if dest.exists():
            try:
                os.utime(dest)                # re-used: keep the GC grace period fresh
            except OSError:
                log.debug("could not touch %s", dest.name)
            return sha, size, False
        dest.parent.mkdir(exist_ok=True)
        os.replace(tmp, dest)
        return sha, size, True
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                log.debug("could not remove %s", tmp)


def verify_blob(sha: str) -> "Path | None":
    """The blob path when it exists and its sha256 matches, else None (corrupted: never restored)."""
    p = blob_path(sha)
    if not p.is_file() or _is_link(p):
        return None
    try:
        return p if sha256_file(p) == sha else None
    except OSError:
        return None


def lp(p: "Path | str") -> str:
    """Windows extended-length form for paths over 240 characters (identity elsewhere)."""
    s = str(p)
    prefix = "\\\\?\\"
    if os.name == "nt" and len(s) > 240 and not s.startswith(prefix):
        s = prefix + os.path.abspath(s)
    return s


def sha256_file(p: Path) -> str:
    h = hashlib.sha256()
    with open(lp(p), "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


# ---------------------------------------------------------------- checkpoints
def open_checkpoint(task_id: str, *, session_id: "str | None" = None, goal_id: "str | None" = None,
                    plan_id: "str | None" = None, origin_device: "str | None" = None, kind: str = "task",
                    parent_id: "str | None" = None) -> str:
    """Get-or-create the checkpoint of a task (one per task)."""
    if not isinstance(task_id, str) or not task_id:
        raise StoreError("task_id is required")
    conn = _conn()
    try:
        with conn:
            row = conn.execute("SELECT id FROM checkpoints WHERE task_id=?", (task_id,)).fetchone()
            if row:
                return row["id"]
            now = _now()
            cid = "c_" + secrets.token_hex(5)
            conn.execute(
                "INSERT INTO checkpoints (id, task_id, session_id, goal_id, plan_id, origin_device, created_at,"
                " expires_at, status, kind, parent_id) VALUES (?,?,?,?,?,?,?,?, 'open', ?, ?)",
                (cid, task_id, session_id, goal_id, plan_id, origin_device, _iso(now),
                 _iso(now + timedelta(days=TTL_DAYS)), kind, parent_id))
            return cid
    finally:
        conn.close()


def _q(sql: str, args: tuple = (), *, one: bool = False, write: bool = False):
    conn = _conn()
    try:
        with conn:
            cur = conn.execute(sql, args)
            if write:
                return cur.rowcount
            return cur.fetchone() if one else cur.fetchall()
    finally:
        conn.close()


def store_bytes() -> int:
    return int(_q("SELECT COALESCE(SUM(bytes),0) FROM checkpoints WHERE status NOT IN ('expired','discarded')",
                  one=True)[0])


def add_entry(cp_id: str, tool: str, path: "str | os.PathLike", *, node: str, existed: bool,
              size: "int | None" = None, mtime_ns: "int | None" = None, sha: "str | None" = None,
              readonly: "bool | None" = None, blob: "str | None" = None, blob_bytes: int = 0,
              uncovered: "str | None" = None, moved_to: "str | None" = None, journal_id: "int | None" = None) -> bool:
    """Insert one first-touch entry. Returns False when the path was already recorded (first touch only).
    Enforces the per-checkpoint and store caps: past them the entry is recorded ``uncovered``."""
    valid_id(cp_id)
    key = path_key(path)
    conn = _conn()
    try:
        with conn:
            if conn.execute("SELECT 1 FROM checkpoint_entries WHERE checkpoint_id=? AND path_key=?",
                            (cp_id, key)).fetchone():
                return False
            cp = conn.execute("SELECT bytes, entries FROM checkpoints WHERE id=?", (cp_id,)).fetchone()
            if cp is None:
                raise StoreError("no such checkpoint")
            if cp["entries"] >= MAX_ENTRIES * 2:
                # row flood (many tiny files over many calls): keep counting, stop storing rows
                conn.execute("UPDATE checkpoints SET uncovered=uncovered+1 WHERE id=?", (cp_id,))
                orphan = blob
                blob = None
                return _drop_orphan(conn, orphan) or False
            if cp["entries"] >= MAX_ENTRIES and not uncovered:
                blob, uncovered = None, "checkpoint_full"
            orphan = blob
            if blob and not uncovered:
                if cp["bytes"] + blob_bytes > MAX_CHECKPOINT_BYTES:
                    blob, uncovered = None, "checkpoint_full"
                elif store_bytes() + blob_bytes > MAX_STORE_BYTES:
                    evict(need=blob_bytes)
                    if store_bytes() + blob_bytes > MAX_STORE_BYTES:
                        blob, uncovered = None, "store_full"
            if uncovered:
                blob_bytes = 0
                blob = None
                _drop_orphan(conn, orphan)
            seq = conn.execute("SELECT COALESCE(MAX(seq),0)+1 FROM checkpoint_entries WHERE checkpoint_id=?",
                               (cp_id,)).fetchone()[0]
            conn.execute(
                "INSERT INTO checkpoint_entries (checkpoint_id, seq, tool, journal_id, path, path_key, node, existed,"
                " before_size, before_mtime_ns, before_sha256, before_readonly, blob, moved_to, uncovered)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (cp_id, seq, tool, journal_id, str(path), key, node, 1 if existed else 0, size, mtime_ns, sha,
                 None if readonly is None else int(readonly), blob, moved_to, uncovered))
            conn.execute("UPDATE checkpoints SET bytes=bytes+?, entries=entries+1, uncovered=uncovered+? WHERE id=?",
                         (blob_bytes, 1 if uncovered else 0, cp_id))
    finally:
        conn.close()
    return True


def _drop_orphan(conn: sqlite3.Connection, sha: "str | None") -> None:
    """A blob was copied but its entry was recorded uncovered (a cap): remove it now unless something references it."""
    if not sha or not _SHA_RE.match(sha):
        return
    if conn.execute("SELECT 1 FROM checkpoint_entries WHERE blob=? LIMIT 1", (sha,)).fetchone():
        return
    try:
        blob_path(sha).unlink(missing_ok=True)
    except (OSError, StoreError):
        log.debug("could not remove orphan blob")


def has_entry(cp_id: str, path: "str | os.PathLike") -> bool:
    return _q("SELECT 1 FROM checkpoint_entries WHERE checkpoint_id=? AND path_key=?",
              (valid_id(cp_id), path_key(path)), one=True) is not None


def add_uncovered(cp_id: str, tool: str, reason: str) -> None:
    """A tool we cannot snapshot (shell, mcp, remote device ...): one marker per reason per checkpoint."""
    add_entry(cp_id, tool, f"<{reason}>", node="none", existed=False, uncovered=reason)


def set_after(cp_id: str, path: "str | os.PathLike", *, exists: bool, size: "int | None" = None,
              mtime_ns: "int | None" = None, sha: "str | None" = None, node: "str | None" = None) -> None:
    """Record the post-state. ``node`` fills in the kind of a path that did not exist before (created file/dir)."""
    _q("UPDATE checkpoint_entries SET after_exists=?, after_size=?, after_mtime_ns=?, after_sha256=?,"
       " node=CASE WHEN ? IS NOT NULL AND existed=0 AND node='none' THEN ? ELSE node END"
       " WHERE checkpoint_id=? AND path_key=?",
       (int(exists), size, mtime_ns, sha, node, node, valid_id(cp_id), path_key(path)), write=True)


def set_moved_to(cp_id: str, path: "str | os.PathLike", dest: "str | os.PathLike") -> None:
    _q("UPDATE checkpoint_entries SET moved_to=? WHERE checkpoint_id=? AND path_key=?",
       (str(dest), valid_id(cp_id), path_key(path)), write=True)


def get(cp_id: str) -> "dict | None":
    row = _q("SELECT * FROM checkpoints WHERE id=?", (valid_id(cp_id),), one=True)
    return dict(row) if row else None


def by_task(task_id: str) -> "dict | None":
    row = _q("SELECT * FROM checkpoints WHERE task_id=?", (task_id,), one=True)
    return dict(row) if row else None


def entries(cp_id: str) -> list[dict]:
    return [dict(r) for r in _q("SELECT * FROM checkpoint_entries WHERE checkpoint_id=? ORDER BY seq",
                                (valid_id(cp_id),))]


def list_checkpoints(limit: int = 20, *, include_inactive: bool = False) -> list[dict]:
    limit = max(1, min(int(limit or 20), 100))
    sql = "SELECT * FROM checkpoints"
    if not include_inactive:
        sql += " WHERE status NOT IN ('expired','discarded')"
    return [dict(r) for r in _q(sql + " ORDER BY created_at DESC, rowid DESC LIMIT ?", (limit,))]


def set_status(cp_id: str, status: str) -> None:
    _q("UPDATE checkpoints SET status=? WHERE id=?", (status, valid_id(cp_id)), write=True)


def close(task_id: str) -> "dict | None":
    """Task end: stamp ``closed_at``; an empty checkpoint (0 entries, 0 uncovered) is deleted. Returns the footer
    block ``{id, files, uncovered}`` or None when nothing was captured."""
    cp = by_task(task_id)
    if cp is None:
        return None
    if cp["entries"] == 0 and cp["uncovered"] == 0:
        _q("DELETE FROM checkpoints WHERE id=?", (cp["id"],), write=True)
        return None
    _q("UPDATE checkpoints SET closed_at=?, status=CASE WHEN status='open' THEN 'closed' ELSE status END WHERE id=?",
       (_iso(_now()), cp["id"]), write=True)
    files = _q("SELECT COUNT(*) FROM checkpoint_entries WHERE checkpoint_id=? AND uncovered IS NULL"
               " AND node IN ('file','dir')", (cp["id"],), one=True)[0]
    return {"id": cp["id"], "files": int(files), "uncovered": int(cp["uncovered"])}


def pin(cp_id: str, days: int) -> None:
    days = max(1, min(int(days), PIN_MAX_DAYS))
    _q("UPDATE checkpoints SET pinned=1, expires_at=? WHERE id=?",
       (_iso(_now() + timedelta(days=days)), valid_id(cp_id)), write=True)


def _expire(cp_id: str, status: str) -> None:
    _q("DELETE FROM checkpoint_entries WHERE checkpoint_id=?", (cp_id,), write=True)
    _q("UPDATE checkpoints SET status=?, bytes=0, entries=0 WHERE id=?", (status, cp_id), write=True)


def discard(cp_id: str) -> bool:
    cp = get(cp_id)
    if cp is None:
        return False
    _expire(cp["id"], "discarded")
    gc_blobs()
    return True


def clear_all() -> int:
    n = 0
    for cp in list_checkpoints(100):
        n += int(discard(cp["id"]))
    return n


# ---------------------------------------------------------------- TTL / eviction / GC
def evict(need: int = 0) -> int:
    """Drop the oldest unpinned checkpoints (never younger than 1 h) until ``need`` bytes fit under the store cap."""
    cutoff = _iso(_now() - timedelta(seconds=NO_EVICT_S))
    rows = _q("SELECT id FROM checkpoints WHERE pinned=0 AND created_at<=? "
              "AND status NOT IN ('expired','discarded','open') ORDER BY created_at ASC", (cutoff,))
    n = 0
    for r in rows:
        if store_bytes() + need <= MAX_STORE_BYTES:
            break
        _expire(r["id"], "expired")
        n += 1
    if n:
        gc_blobs()
    return n


def sweep() -> dict:
    """TTL expiry, count cap (last 30), orphan-blob GC. Safe to call any time."""
    now = _iso(_now())
    expired = trimmed = 0
    for r in _q("SELECT id FROM checkpoints WHERE expires_at<=? AND status NOT IN ('expired','discarded','open')",
                (now,)):
        _expire(r["id"], "expired")
        expired += 1
    live = _q("SELECT id, pinned, created_at FROM checkpoints WHERE status NOT IN ('expired','discarded','open')"
              " ORDER BY created_at DESC, rowid DESC")
    cutoff = _iso(_now() - timedelta(seconds=NO_EVICT_S))
    for r in live[MAX_CHECKPOINTS:]:
        if not r["pinned"] and r["created_at"] <= cutoff:
            _expire(r["id"], "expired")
            trimmed += 1
    return {"expired": expired, "trimmed": trimmed, "blobs_removed": gc_blobs()}


def gc_blobs() -> int:
    """Delete blobs no live entry references (refcount) and stale temp files. Never follows links."""
    try:
        bdir = root() / "blobs"
    except StoreError:
        return 0
    live = {r[0] for r in _q("SELECT DISTINCT blob FROM checkpoint_entries WHERE blob IS NOT NULL")}
    n = 0
    for sub in bdir.iterdir():
        if _is_link(sub):
            continue                      # never descend into (or delete through) a link
        if sub.is_file():
            if sub.name.startswith(".tmp-") and time.time() - sub.stat().st_mtime > 3600:
                sub.unlink(missing_ok=True)
            continue
        for f in sub.iterdir():
            if f.name not in live and not _is_link(f) and f.is_file():
                try:
                    if time.time() - f.stat().st_mtime < BLOB_GRACE_S:
                        continue              # fresh or just re-used: its entry may not be recorded yet

                    f.unlink()
                    n += 1
                except OSError:
                    log.debug("could not remove blob %s", f.name)
        try:
            sub.rmdir()
        except OSError:
            pass                          # still holds blobs
    return n


# ---------------------------------------------------------------- component
_task: "asyncio.Task | None" = None


async def _loop() -> None:
    while True:
        try:
            await asyncio.to_thread(sweep)
        except Exception:  # noqa: BLE001 - a sweep failure must never stop the loop
            log.exception("checkpoint sweep failed")
        await asyncio.sleep(SWEEP_EVERY_S)


async def _start(rt: Any) -> None:
    global _task
    _task = asyncio.get_running_loop().create_task(_loop())


async def _stop(rt: Any) -> None:
    global _task
    if _task is not None:
        _task.cancel()
        try:
            await _task
        except (asyncio.CancelledError, Exception):  # noqa: BLE001
            pass
        _task = None


COMPONENT = {"name": "checkpoints", "init_tables": init_tables, "start": _start, "stop": _stop}
