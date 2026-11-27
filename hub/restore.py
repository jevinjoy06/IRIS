"""V1-15: restore a backup from the app, safely. Standard library plus hub.backup / hub.move.

The hub can not replace its own database while it is serving, so the route (hub/api_backups.py) only validates
and writes runtime/restore.request.json; the supervisor (iris-hub watch) stops the hub, calls apply_request and
restarts it, then the result is in runtime/restore.result.json.

Safety rules (each pinned by tests/test_restore_backup.py):

* a backup is chosen by NAME only: an allow-list pattern, no separators, resolved inside the backup directory, a plain
  file (no symlink); anything else is refused before any file is touched;
* the request carries the backup's SHA-256 taken when the owner confirmed; a file changed since then (tampered or
  swapped) is refused, and the file must pass PRAGMA integrity_check and not be newer than this IRIS understands;
* the swap is move._swap_in (all-or-nothing, the current database and its -wal/-shm are kept as .pre-import,
  never deleted); the new database is verified after the swap and the swap is undone if that fails;
* settings that widen unattended authority are reset to safe defaults in the restored copy (move._neutralize), the
  same as a move import;
* it refuses to run while the hub port answers (the supervisor has stopped it first) and never deletes a backup.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import sqlite3
import tempfile
import time
from datetime import datetime
from pathlib import Path

from hub import backup, move, paths

REQUEST = "restore.request.json"
RESULT = "restore.result.json"
REQUEST_MAX_AGE_S = 600.0
PHRASE = "restore"                       # the owner types this word; the app never fills it in
_NAME = re.compile(r"^iris-(?:(pre-migration)-)?(\d{8})-(\d{6})\.db$")


class RestoreError(Exception):
    """A refusal with a message that is safe to show the owner (no paths, no key material)."""


def runtime(data: Path) -> Path:
    return data / "runtime"


def resolve(name: object, dest: Path | None = None) -> Path:
    """Backup file for name or RestoreError. name is a bare file name from the allow-list pattern."""
    if not isinstance(name, str) or not _NAME.fullmatch(name):
        raise RestoreError("that is not a backup name IRIS knows")
    dest = dest or paths.backup_dir()
    p = dest / name
    try:
        if p.is_symlink() or not p.is_file():
            raise RestoreError("that backup is not there any more")
        if p.resolve().parent != dest.resolve():
            raise RestoreError("that is not a backup name IRIS knows")
    except OSError as exc:
        raise RestoreError("that backup can not be read") from exc
    return p


def sha256(p: Path) -> str:
    h = hashlib.sha256()
    with p.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _when(name: str, p: Path) -> float:
    m = _NAME.fullmatch(name)
    try:
        return datetime.strptime(m.group(2) + m.group(3), "%Y%m%d%H%M%S").timestamp()
    except (AttributeError, ValueError):
        return p.stat().st_mtime


def list_for_app(dest: Path | None = None) -> list[dict]:
    """What the Restore screen shows: name, kind, date, size, whether it holds keys. Newest first. No paths."""
    dest = dest or paths.backup_dir()
    out: list[dict] = []
    if not dest.is_dir():
        return out
    for p in dest.iterdir():
        m = _NAME.fullmatch(p.name)
        if not m or p.is_symlink() or not p.is_file():
            continue
        try:
            size = p.stat().st_size
        except OSError:
            continue
        out.append({"name": p.name, "kind": "before an update" if m.group(1) else "daily",
                    "created": _when(p.name, p), "size": size,
                    # plain backups are a copy of the database only: no signing key, OAuth secret or hub id
                    "contains_keys": False})
    return sorted(out, key=lambda d: d["created"], reverse=True)


def make_request(name: str, dest: Path | None = None) -> dict:
    """Validate NOW (name, integrity, schema) and return the request body to persist."""
    p = resolve(name, dest)
    if not backup.verify(p):
        raise RestoreError("that backup failed its integrity check, so it was not used")
    _check_schema(p)
    return {"requested": time.time(), "backup": p.name, "sha256": sha256(p)}


def _check_schema(p: Path) -> None:
    from hub import memory
    if move._user_version(p) > memory.SCHEMA_VERSION:
        raise RestoreError("that backup is from a newer IRIS than this one; update first")


def apply_request(data: Path | None = None, db: Path | None = None, running: bool | None = None,
                  now: float | None = None) -> dict:
    """Consume runtime/restore.request.json and restore. The request is deleted first (never retried in a loop).
    Returns the result dict, also written to runtime/restore.result.json. Never raises."""
    data = data or paths.data_dir()
    db = db or paths.db_path()
    req_path = runtime(data) / REQUEST
    t = time.time() if now is None else now
    result: dict = {"ok": False, "at": t}
    try:
        try:
            req = json.loads(req_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise RestoreError("there is no restore request") from exc
        finally:
            req_path.unlink(missing_ok=True)
        if not isinstance(req, dict):
            raise RestoreError("the restore request is unreadable")
        if t - float(req.get("requested", 0) or 0) > REQUEST_MAX_AGE_S:
            raise RestoreError("the restore request is too old; ask again")
        if backup._hub_running() if running is None else running:
            raise RestoreError("the hub is still running; the restore was not done")
        src = resolve(req.get("backup"), data / "backups")
        _restore(src, str(req.get("sha256", "")), data, db, result)
    except RestoreError as exc:
        result["error"] = str(exc)
    except (OSError, sqlite3.Error, ValueError, TypeError) as exc:
        result["error"] = f"the restore failed and your data was left as it was ({type(exc).__name__})"
    try:
        runtime(data).mkdir(parents=True, exist_ok=True)
        (runtime(data) / RESULT).write_text(json.dumps(result), encoding="utf-8")
    except OSError:
        pass
    return result


def _restore(src: Path, want_sha: str, data: Path, db: Path, result: dict) -> None:
    if not want_sha or sha256(src) != want_sha:
        raise RestoreError("that backup changed after you confirmed, so it was not used")
    stage = Path(tempfile.mkdtemp(prefix=".iris-restore-", dir=str(data)))
    try:
        staged = stage / "iris.db"
        shutil.copyfile(src, staged)
        paths.restrict_to_owner(staged)
        if sha256(staged) != want_sha:      # the copy is what gets installed: check THAT, not the original
            raise RestoreError("that backup changed after you confirmed, so it was not used")
        if not backup.verify(staged):
            raise RestoreError("that backup failed its integrity check, so it was not used")
        _check_schema(staged)
        reset = move._neutralize(staged)
        sidecars = [Path(str(db) + s) for s in ("-wal", "-shm")]
        db.parent.mkdir(parents=True, exist_ok=True)
        move._swap_in([(staged, db)], sidecars)
        if not backup.verify(db):           # roll back: put the previous database back
            for target in [db, *sidecars]:
                keep = target.with_name(target.name + ".pre-import")
                if keep.is_file():
                    target.unlink(missing_ok=True)
                    os.replace(keep, target)
            raise RestoreError("the restored database did not pass its check; your previous data was put back")
        result.update(ok=True, backup=src.name, reset_settings=reset)
    finally:
        shutil.rmtree(stage, ignore_errors=True)


def last_result(data: Path | None = None) -> dict | None:
    try:
        d = json.loads(((data or paths.data_dir()) / "runtime" / RESULT).read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else None
    except (OSError, ValueError):
        return None
