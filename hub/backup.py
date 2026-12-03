"""Crash-safe SQLite backups: ``python -m hub backup [--restore FILE] [--list]``.

Uses SQLite's online backup API (consistent even while the hub writes), writes to a
temp file then renames, verifies with ``PRAGMA integrity_check`` and keeps the newest
``RETENTION`` daily backups. Restore refuses to run while the hub port answers and
first snapshots the current db so a restore is itself undoable.
"""
from __future__ import annotations

import argparse
import os
import re
import shutil
import socket
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

from hub import paths

RETENTION = 7
_NAME = re.compile(r"^iris-(\d{8})-(\d{6})\.db$")


def _secure_dir(d: Path) -> None:
    """Backups hold the whole database: create the directory owner-only (0700 / owner ACL)."""
    existed = d.is_dir()
    old = os.umask(0o077)
    try:
        d.mkdir(parents=True, exist_ok=True)
    finally:
        os.umask(old)
    if not existed:
        paths.restrict_to_owner(d)


def _secure_file(f: Path) -> None:
    paths.restrict_to_owner(f)


def _stamp(now: datetime | None = None) -> str:
    return (now or datetime.now()).strftime("%Y%m%d-%H%M%S")


def list_backups(dest: Path | None = None) -> list[Path]:
    dest = dest or paths.backup_dir()
    if not dest.is_dir():
        return []
    return sorted((p for p in dest.iterdir() if _NAME.match(p.name)), key=lambda p: p.name)


def _tables(conn: sqlite3.Connection) -> set[str]:
    return {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}


def _tables_in(db: Path) -> set[str]:
    conn = sqlite3.connect(paths.sqlite_ro_uri(db), uri=True)
    try:
        return _tables(conn)
    finally:
        conn.close()


def verify(db: Path, tables: set[str] | None = None) -> bool:
    """The database passes the integrity check and holds its tables: every one in ``tables``, or at least one."""
    try:
        conn = sqlite3.connect(paths.sqlite_ro_uri(db), uri=True)
        try:
            if conn.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                return False
            present = _tables(conn)
            return bool(present) if tables is None else tables <= present
        finally:
            conn.close()  # `with conn` only commits; an open handle blocks rename/unlink on Windows
    except sqlite3.Error:
        return False


class DiskFullError(OSError):
    """Not enough free space for a safe backup. Raised BEFORE anything is written."""


def check_space(src: Path, dest: Path, factor: float = 1.5) -> None:
    """A backup needs about the database's size (we ask for ``factor`` x). Refuse early with a plain message
    instead of leaving a truncated temp file on a full disk."""
    try:
        free = shutil.disk_usage(dest if dest.exists() else dest.parent).free
        need = int(src.stat().st_size * factor)
    except OSError:
        return  # cannot tell: let the write itself decide
    if free < need:
        raise DiskFullError(28, f"not enough free disk space for a backup (need {need // 1048576} MB, "
                                f"have {free // 1048576} MB)")


def make_backup(src: Path | None = None, dest: Path | None = None, now: datetime | None = None,
                retention: int = RETENTION) -> Path:
    src = src or paths.db_path()
    dest = dest or paths.backup_dir()
    if not src.is_file():
        raise FileNotFoundError(f"database not found: {src}")
    _secure_dir(dest)
    check_space(src, dest)
    final = dest / f"iris-{_stamp(now)}.db"
    tmp = final.with_suffix(".db.tmp")
    tmp.unlink(missing_ok=True)
    try:
        s = sqlite3.connect(paths.sqlite_ro_uri(src), uri=True)
        old = os.umask(0o077)
        try:
            d = sqlite3.connect(str(tmp))
        finally:
            os.umask(old)
        _secure_file(tmp)  # restricted before any data is written
        try:
            wanted = _tables(s)
            s.backup(d)
        finally:
            d.close()
            s.close()
        # sound, and holding every table the database has (one with no tables yet only has to be sound)
        sound = verify(tmp) and wanted <= _tables_in(tmp) if wanted else verify(tmp, tables=wanted)
        if not sound:
            raise sqlite3.DatabaseError("backup failed integrity_check")
        _secure_file(tmp)  # SQLite may have recreated it; re-assert before publishing
        tmp.replace(final)  # atomic: a crash leaves only a .tmp, never a half-written backup
    except Exception:
        tmp.unlink(missing_ok=True)
        raise
    prune(dest, retention)
    return final


def configured_retention() -> int:
    """The owner's ``retention_backups`` setting (0 = keep all), else the default. Never raises."""
    try:
        from hub import settings
        n = int(settings.get("retention_backups"))
        return n if n >= 0 else RETENTION
    except Exception:  # noqa: BLE001 - the settings table may not exist yet; the default is safe
        return RETENTION


def prune(dest: Path | None = None, retention: int = RETENTION) -> list[Path]:
    removed: list[Path] = []
    if retention <= 0:   # "keep every backup"
        return removed
    for p in list_backups(dest)[: max(0, len(list_backups(dest)) - retention)]:
        p.unlink(missing_ok=True)
        removed.append(p)
    return removed


def daily_backup(src: Path | None = None, dest: Path | None = None, now: datetime | None = None) -> Path | None:
    """Make a backup unless one already exists for today. Never raises (hub startup path)."""
    try:
        src = src or paths.db_path()
        if not src.is_file():
            return None
        today = (now or datetime.now()).strftime("%Y%m%d")
        if any(p.name.startswith(f"iris-{today}-") for p in list_backups(dest)):
            return None
        return make_backup(src, dest, now, retention=configured_retention())
    except Exception as exc:  # noqa: BLE001 - a failed backup must not stop the hub
        print(f"[iris] daily backup failed: {exc}", file=sys.stderr, flush=True)
        return None


def pre_migration_snapshot(src: Path, dest: Path | None = None, now: datetime | None = None) -> Path:
    """Copy ``src`` (online backup API) to ``iris-pre-migration-<stamp>.db`` beside it. Not subject to
    the daily-backup retention, so a rollback point survives an upgrade. Raises on failure."""
    dest = dest or src.parent / "backups"
    _secure_dir(dest)
    final = dest / f"iris-pre-migration-{_stamp(now)}.db"
    tmp = final.with_suffix(".db.tmp")
    tmp.unlink(missing_ok=True)
    s = sqlite3.connect(paths.sqlite_ro_uri(src), uri=True)
    d = sqlite3.connect(str(tmp))
    try:
        s.backup(d)
    finally:
        d.close()
        s.close()
    _secure_file(tmp)
    tmp.replace(final)
    return final


def _configured_port() -> int:
    """The port the hub is configured for: the process env, else HUB_PORT in the hub's env file (read, never loaded
    into os.environ: this CLI dispatches before the hub loads its env file), else the default for this runtime."""
    raw = (os.environ.get("HUB_PORT") or "").strip()
    if not raw:
        try:
            from dotenv import dotenv_values
            raw = str((dotenv_values(paths.env_file()) or {}).get("HUB_PORT") or "").strip()
        except Exception:  # noqa: BLE001 - an unreadable env file just means "use the default"
            raw = ""
    try:
        return int(raw) if raw else paths.default_port()
    except ValueError:
        return paths.default_port()


def _hub_running(host: str = "127.0.0.1", port: int | None = None) -> bool:
    port = port or _configured_port()
    try:
        with socket.create_connection((host, port), timeout=0.5):
            return True
    except OSError:
        return False


def _snapshot(src: Path, dest: Path) -> None:
    """Consistent copy of a (possibly WAL-mode) database via the online backup API; plain copy if it is not SQLite."""
    dest.unlink(missing_ok=True)
    try:
        s = sqlite3.connect(paths.sqlite_ro_uri(src), uri=True, timeout=2)
        d = sqlite3.connect(str(dest))
        try:
            s.backup(d)
        finally:
            d.close()
            s.close()
    except sqlite3.Error:
        dest.unlink(missing_ok=True)
        shutil.copyfile(src, dest)


def restore(backup: Path, target: Path | None = None, force: bool = False,
            running: bool | None = None) -> Path:
    target = target or paths.db_path()
    if not backup.is_file():
        raise FileNotFoundError(f"backup not found: {backup}")
    if not verify(backup):
        raise sqlite3.DatabaseError("refusing to restore: backup failed integrity_check")
    if running is None:
        running = _hub_running()
    if running and not force:
        raise RuntimeError("the hub appears to be running; stop it first (or use --force)")
    wal_files = [target.with_name(target.name + sfx) for sfx in ("-wal", "-shm")]
    if running and target.is_file() and any(w.exists() for w in wal_files):
        # --force over a LIVE WAL database: flush the WAL into the main file first; if that cannot be done cleanly
        # (the hub holds it busy) refuse rather than snapshot/replace an inconsistent pair.
        try:
            c = sqlite3.connect(str(target), timeout=2)
            try:
                busy = c.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0]
            finally:
                c.close()
        except sqlite3.Error as exc:
            raise RuntimeError(f"refusing --force: cannot checkpoint the live database ({exc}); stop the hub first") from exc
        wal = target.with_name(target.name + "-wal")
        if busy or (wal.exists() and wal.stat().st_size > 0):
            raise RuntimeError("refusing --force: the live database has uncheckpointed WAL data in use; stop the hub first")
    if target.is_file():
        pre = target.with_name(target.name + ".pre-restore")
        _snapshot(target, pre)
        _secure_file(pre)
    for suffix in ("-wal", "-shm"):
        target.with_name(target.name + suffix).unlink(missing_ok=True)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(target.name + ".restore.tmp")
    shutil.copyfile(backup, tmp)
    _secure_file(tmp)  # owner-only before it becomes iris.db (memory, facts)
    tmp.replace(target)
    return target


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m hub backup", description="Back up or restore iris.db.")
    ap.add_argument("--restore", metavar="NAME|FILE", help="restore this backup: a name in the backup dir, a file path, or 'latest'")
    ap.add_argument("--list", action="store_true", help="list backups")
    ap.add_argument("--force", action="store_true", help="restore even if the hub port is open")
    args = ap.parse_args(argv)
    try:
        if args.list:
            for p in list_backups():
                print(f"{p}  {p.stat().st_size} bytes")
            return 0
        if args.restore:
            if args.restore == "latest":
                items = list_backups()
                if not items:
                    print("no backups found", file=sys.stderr)
                    return 1
                src = items[-1]
            elif Path(args.restore).name == args.restore and not Path(args.restore).exists() and args.restore.startswith("iris-"):
                # a bare backup NAME: same allow-list/anti-traversal rules as the REST restore (hub.restore.resolve)
                from hub import restore as _restore_mod
                try:
                    src = _restore_mod.resolve(args.restore)
                except _restore_mod.RestoreError as exc:
                    print(f"backup error: {exc}", file=sys.stderr)
                    return 1
            else:
                src = Path(args.restore)
            print(f"restored {src} -> {restore(src, force=args.force)}")
            return 0
        print(f"backup written: {make_backup()}")
        return 0
    except (OSError, RuntimeError, sqlite3.Error) as exc:
        print(f"backup error: {exc}", file=sys.stderr)
        return 1
