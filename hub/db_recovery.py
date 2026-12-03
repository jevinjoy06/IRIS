"""Corrupted-database recovery at startup. Never raises into the caller, never deletes owner data.

``recover_if_corrupt(db, backups)``:

* healthy (or absent) database: nothing happens;
* otherwise the broken files are MOVED aside as ``<db>.corrupt-<stamp>`` (plus -wal/-shm, kept for forensics), then
  the newest backup that passes ``integrity_check`` is copied into place (``restored``); with no usable backup the
  readable rows are salvaged table by table into a fresh database (``salvaged``); if even that yields nothing the hub
  starts with an empty database (``reset``). The quarantined original is never overwritten.
* the outcome is written to ``runtime/recovery.json`` so the app can say so honestly ("IRIS restored the backup from
  2 days ago; the last 2 days of memory were lost").

Standard library only.
"""
from __future__ import annotations

import json
import shutil
import sqlite3
import sys
import time
from pathlib import Path

from hub import backup, paths


def _healthy(db: Path) -> bool:
    return backup.verify(db)


def _is_damaged(db: Path) -> bool:
    """True only when SQLite says the FILE is damaged. A locked/busy database (another process is writing it), a
    permission error or a transient open failure is NOT damage: quarantining a live database would be data loss
    (SEC-L2-05)."""
    try:
        conn = sqlite3.connect(paths.sqlite_ro_uri(db), uri=True, timeout=5)
        try:
            return conn.execute("PRAGMA integrity_check").fetchone()[0] != "ok"
        finally:
            conn.close()
    except sqlite3.OperationalError as exc:
        msg = str(exc).lower()
        return not any(w in msg for w in ("locked", "busy", "unable to open", "readonly", "permission", "disk i/o"))
    except sqlite3.DatabaseError:
        return True   # "file is not a database", "database disk image is malformed"


def _quarantine(db: Path, now: float) -> Path:
    stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime(now))
    target = db.with_name(f"{db.name}.corrupt-{stamp}")
    n = 1
    while target.exists():
        n += 1
        target = db.with_name(f"{db.name}.corrupt-{stamp}-{n}")
    db.replace(target)
    for suffix in ("-wal", "-shm"):
        side = Path(str(db) + suffix)
        if side.exists():
            side.replace(Path(str(target) + suffix))
    return target


def _salvage(src: Path, dest: Path) -> int:
    """Copy every readable row of every readable table. Returns the number of rows copied."""
    copied = 0
    try:
        s = sqlite3.connect(paths.sqlite_ro_uri(src), uri=True)
    except sqlite3.Error:
        return 0
    d = sqlite3.connect(str(dest))
    try:
        try:
            tables = s.execute("SELECT name, sql FROM sqlite_master WHERE type='table' AND sql IS NOT NULL "
                               "AND name NOT LIKE 'sqlite_%'").fetchall()
        except sqlite3.Error:
            return 0
        for name, ddl in tables:
            try:
                d.execute(ddl)
                cur = s.execute(f'SELECT * FROM "{name}"')  # noqa: S608 - name comes from sqlite_master
                while True:
                    try:
                        row = cur.fetchone()
                    except sqlite3.Error:
                        break   # the rest of this table is unreadable
                    if row is None:
                        break
                    d.execute(f'INSERT INTO "{name}" VALUES ({",".join("?" * len(row))})', row)
                    copied += 1
            except sqlite3.Error:
                continue
        try:
            uv = s.execute("PRAGMA user_version").fetchone()[0]
            d.execute(f"PRAGMA user_version = {int(uv)}")
        except sqlite3.Error:
            pass
        d.commit()
    finally:
        d.close()
        s.close()
    return copied


def recover_if_corrupt(db: Path | None = None, backups: Path | None = None, now: float | None = None) -> dict:
    db = db or paths.db_path()
    backups = backups or db.parent / "backups"
    now = time.time() if now is None else now
    if not db.is_file() or not _is_damaged(db):
        return {"status": "ok"}
    out: dict = {"status": "failed", "at": now}
    try:
        quarantined = _quarantine(db, now)
        out["quarantined"] = quarantined.name
        cands = backup.list_backups(backups) + sorted(backups.glob("iris-pre-migration-*.db"))
        for cand in sorted(cands, key=lambda c: c.stat().st_mtime, reverse=True):
            if _healthy(cand):
                tmp = db.with_name(db.name + ".recover.tmp")
                shutil.copyfile(cand, tmp)
                paths.restrict_to_owner(tmp)
                tmp.replace(db)
                out.update(status="restored", backup=cand.name, backup_age_s=max(0.0, now - cand.stat().st_mtime))
                break
        else:
            tmp = db.with_name(db.name + ".recover.tmp")
            tmp.unlink(missing_ok=True)
            rows = _salvage(quarantined, tmp)
            if rows and _healthy(tmp):
                paths.restrict_to_owner(tmp)
                tmp.replace(db)
                out.update(status="salvaged", rows=rows)
            else:
                tmp.unlink(missing_ok=True)
                out.update(status="reset")   # init_db creates a fresh empty database
    except OSError as exc:
        out.update(status="failed", error=f"{type(exc).__name__}: {exc.strerror or exc}")
    _record(db, out)
    print(f"[iris] database was damaged: {out['status']} ({out.get('quarantined', '')})", file=sys.stderr, flush=True)
    return out


def _record(db: Path, info: dict) -> None:
    try:
        p = db.parent / "runtime" / "recovery.json"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(info), encoding="utf-8")
    except OSError:
        pass


def honest_message(info: dict) -> str:
    """One owner-language sentence for the app (no paths, no jargon)."""
    st = info.get("status")
    if st == "restored":
        days = int(info.get("backup_age_s", 0) // 86400)
        ago = "today" if days < 1 else f"{days} day{'s' if days != 1 else ''} ago"
        return f"IRIS found damage in its memory file and restored the backup from {ago}. Anything newer was lost."
    if st == "salvaged":
        return "IRIS found damage in its memory file and recovered what it could read. Some memory may be missing."
    if st == "reset":
        return "IRIS's memory file was damaged and no backup was usable, so it started fresh. The damaged file was kept."
    if st == "failed":
        return "IRIS found damage in its memory file and could not repair it. Your data was not deleted."
    return ""
