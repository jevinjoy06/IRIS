"""QW-07: init_db snapshots an existing, older-schema database before migrating it."""
import sqlite3

from hub import memory


def _old_db(path, version=0):
    c = sqlite3.connect(str(path))
    c.execute("CREATE TABLE facts (id INTEGER PRIMARY KEY, tier TEXT, content TEXT, importance REAL,"
              " tags TEXT, access_count INTEGER, last_accessed TEXT, created_at TEXT)")
    c.execute("INSERT INTO facts (tier, content, importance, tags, access_count, created_at)"
              " VALUES ('core','x',0.5,'[]',0,'t')")
    c.execute(f"PRAGMA user_version = {version}")
    c.commit()
    c.close()


def _snaps(path):
    d = path.parent / "backups"
    return sorted(d.glob("iris-pre-migration-*.db")) if d.is_dir() else []


def test_old_schema_is_snapshotted_once(tmp_path, monkeypatch):
    db = tmp_path / "iris.db"
    _old_db(db)
    monkeypatch.setattr(memory, "_DB_PATH", db)
    memory.init_db()
    snaps = _snaps(db)
    assert len(snaps) == 1
    c = sqlite3.connect(str(snaps[0]))
    assert c.execute("SELECT content FROM facts").fetchone()[0] == "x"
    assert c.execute("PRAGMA user_version").fetchone()[0] == 0  # pre-migration state
    c.close()
    memory.init_db()  # already current: no second snapshot
    assert len(_snaps(db)) == 1


def test_fresh_db_is_not_snapshotted(tmp_path, monkeypatch):
    db = tmp_path / "iris.db"
    monkeypatch.setattr(memory, "_DB_PATH", db)
    memory.init_db()
    assert _snaps(db) == []


def test_snapshot_failure_never_blocks_startup(tmp_path, monkeypatch):
    db = tmp_path / "iris.db"
    _old_db(db)
    monkeypatch.setattr(memory, "_DB_PATH", db)
    from hub import backup
    monkeypatch.setattr(backup, "pre_migration_snapshot", lambda *a, **k: (_ for _ in ()).throw(OSError("disk")))
    memory.init_db()
    assert sqlite3.connect(str(db)).execute("PRAGMA user_version").fetchone()[0] == memory.SCHEMA_VERSION
