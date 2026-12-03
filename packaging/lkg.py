"""NF-21 last-known-good (LKG) config snapshots and rollback. Standard library only.

Snapshots live in ``<data>/backups/lkg/`` and hold ONLY an allow-list: ``models.json``, ``mcp.json`` and
the non-secret ``settings`` / ``connector_config`` rows (as ``tables.json``). Never copied: ``.env``,
anything named ``secret*``/``token*``/``oauth*``/``*.pem``/``*.key``, or the database file itself. Rows
whose key looks secret-ish are dropped from the table export.

Rollback writes the snapshot back and keeps the broken state in ``backups/lkg-pre-restore-<ts>/``.
"""
from __future__ import annotations

import json
import re
import shutil
import sqlite3
import time
from pathlib import Path

ALLOWED_FILES = ("models.json", "mcp.json")
ALLOWED_TABLES = {"settings": ("key", "value"), "connector_config": ("connector", "key", "value")}
SNAPSHOT_EVERY_S = 86400.0
_REFUSED = re.compile(r"(^\.env|secret|token|oauth|credential|password|\.pem$|\.key$|\.db(-wal|-shm)?$|\.sqlite)", re.I)
_SECRETISH_KEY = re.compile(r"secret|token|password|passwd|api[_-]?key|credential|bearer", re.I)


def check_allowed(name: str) -> None:
    if _REFUSED.search(name) or name not in ALLOWED_FILES:
        raise ValueError(f"{name!r} is not allowed in a last-known-good snapshot")


def lkg_dir(data: Path) -> Path:
    return data / "backups" / "lkg"


def default_paths(data: Path) -> tuple[Path, Path]:
    """(database path, mcp.json path) for this install."""
    from hub import paths
    from hub.mcp import config as mcp_config

    env = {"IRIS_HOME": str(data)}
    mcp = data / "mcp.json"
    return paths.db_path(env), (mcp if mcp.is_file() else mcp_config.config_path())


def _read_tables(db_path: Path) -> dict[str, list[list[str]]]:
    out: dict[str, list[list[str]]] = {}
    if not db_path.is_file():
        return out
    from hub import paths

    conn = sqlite3.connect(paths.sqlite_ro_uri(db_path), uri=True)
    try:
        for table, cols in ALLOWED_TABLES.items():
            try:
                rows = conn.execute(f"SELECT {', '.join(cols)} FROM {table}").fetchall()  # noqa: S608 - fixed allow-list
            except sqlite3.Error:
                continue  # table not created yet
            out[table] = [list(map(str, r)) for r in rows
                          if not any(_SECRETISH_KEY.search(str(c)) for c in r[:-1])]
    finally:
        conn.close()
    return out


def snapshot(data: Path, db_path: Path | None = None, mcp_path: Path | None = None,
             now: float | None = None) -> dict:
    """Write a fresh snapshot (replacing the previous one)."""
    now = time.time() if now is None else now
    d_db, d_mcp = default_paths(data) if db_path is None or mcp_path is None else (db_path, mcp_path)
    db_path, mcp_path = db_path or d_db, mcp_path or d_mcp
    sources = {"models.json": data / "models.json", "mcp.json": mcp_path}
    tmp = data / "backups" / "lkg.tmp"
    shutil.rmtree(tmp, ignore_errors=True)
    tmp.mkdir(parents=True)
    copied = []
    for name, src in sources.items():
        check_allowed(name)
        if src.is_file():
            shutil.copyfile(src, tmp / name)
            copied.append(name)
    (tmp / "tables.json").write_text(json.dumps(_read_tables(db_path)), encoding="utf-8")
    info = {"created": now, "files": copied}
    (tmp / "lkg.json").write_text(json.dumps(info), encoding="utf-8")
    final = lkg_dir(data)
    shutil.rmtree(final, ignore_errors=True)
    tmp.rename(final)
    return info


def info(data: Path) -> dict | None:
    try:
        return json.loads((lkg_dir(data) / "lkg.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def maybe_snapshot(data: Path, db_path: Path | None = None, mcp_path: Path | None = None,
                   now: float | None = None) -> dict | None:
    """Snapshot only after a day with no crash, never while in safe mode, at most once a day."""
    now = time.time() if now is None else now
    rt = data / "runtime"
    if (rt / "safe_mode.json").exists():
        return None
    try:
        exits = [float(x) for x in json.loads((rt / "crashloop.json").read_text(encoding="utf-8")).get("exits", [])]
    except (OSError, ValueError, AttributeError):
        exits = []
    if any(now - t < SNAPSHOT_EVERY_S for t in exits):
        return None
    prev = info(data)
    if prev and now - float(prev.get("created", 0)) < SNAPSHOT_EVERY_S:
        return None
    return snapshot(data, db_path, mcp_path, now)


def restore(data: Path, db_path: Path | None = None, mcp_path: Path | None = None) -> dict:
    """Put the snapshot back. The hub must be stopped (the caller checks)."""
    snap = lkg_dir(data)
    meta = info(data)
    if meta is None:
        raise RuntimeError("no last-known-good snapshot yet (one is taken after a day without a crash)")
    d_db, d_mcp = default_paths(data) if db_path is None or mcp_path is None else (db_path, mcp_path)
    db_path, mcp_path = db_path or d_db, mcp_path or d_mcp
    targets = {"models.json": data / "models.json", "mcp.json": mcp_path}
    keep = data / "backups" / f"lkg-pre-restore-{int(time.time())}"
    keep.mkdir(parents=True, exist_ok=True)
    restored = []
    for name, dst in targets.items():
        check_allowed(name)
        src = snap / name
        if not src.is_file():
            continue
        if dst.is_file():
            shutil.copyfile(dst, keep / name)
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(src, dst)
        restored.append(name)
    try:
        tables = json.loads((snap / "tables.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        tables = {}
    if tables and db_path.is_file():
        conn = sqlite3.connect(db_path)
        try:
            with conn:
                for table, cols in ALLOWED_TABLES.items():
                    if table not in tables:
                        continue
                    old = conn.execute(f"SELECT {', '.join(cols)} FROM {table}").fetchall()  # noqa: S608
                    (keep / f"{table}.json").write_text(json.dumps([list(r) for r in old]), encoding="utf-8")
                    # Replace only non-secret rows; secret-ish rows (never snapshotted) are left alone.
                    for row in old:
                        if not any(_SECRETISH_KEY.search(str(c)) for c in row[:-1]):
                            where = " AND ".join(f"{c} = ?" for c in cols[:-1])
                            conn.execute(f"DELETE FROM {table} WHERE {where}", row[:-1])  # noqa: S608
                    ph = ", ".join("?" for _ in cols)
                    conn.executemany(f"INSERT OR REPLACE INTO {table} ({', '.join(cols)}) VALUES ({ph})",  # noqa: S608
                                     tables[table])
                restored.append("settings")
        finally:
            conn.close()
    return {"restored": restored, "snapshot_created": meta.get("created"), "previous_state_kept_in": str(keep)}
