"""Packaging-related hub behaviour: path resolution, backup/restore, version compat, prod doctor."""
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from hub import backup, doctor, paths, version


# ---------------------------------------------------------------- path resolution

def test_dev_layout_is_the_source_tree():
    env = {}
    assert not paths.is_production(env)
    assert paths.data_dir(env) == paths.HUB_DIR
    assert paths.db_path(env) == paths.HUB_DIR / "iris.db"
    assert paths.env_file(env) == paths.HUB_DIR / ".env"


def test_production_uses_localappdata(monkeypatch):
    monkeypatch.setattr(paths.sys, "platform", "win32")
    env = {"IRIS_ENV": "production", "LOCALAPPDATA": r"C:\Users\x\AppData\Local"}
    assert paths.is_production(env)
    assert paths.data_dir(env) == Path(r"C:\Users\x\AppData\Local") / "IRIS"
    assert paths.db_path(env).name == "iris.db"
    assert paths.backup_dir(env).name == "backups"


def test_iris_home_override_implies_production(tmp_path):
    env = {"IRIS_HOME": str(tmp_path)}
    assert paths.is_production(env)
    assert paths.data_dir(env) == tmp_path
    assert paths.db_path({**env, "DB_PATH": "other.db"}) == tmp_path / "other.db"
    absolute = tmp_path / "abs.db"
    assert paths.db_path({**env, "DB_PATH": str(absolute)}) == absolute


def test_models_json_seeded_from_bundle(tmp_path):
    target = paths.models_json({"IRIS_HOME": str(tmp_path)})
    assert target == tmp_path / "models.json"
    assert target.read_text(encoding="utf-8") == (paths.HUB_DIR / "models.json").read_text(encoding="utf-8")
    target.write_text('{"roles": {}}', encoding="utf-8")  # user edits survive the next call
    assert paths.models_json({"IRIS_HOME": str(tmp_path)}).read_text(encoding="utf-8") == '{"roles": {}}'


def test_ensure_env_file_generates_strong_token_once(tmp_path):
    env = {"IRIS_HOME": str(tmp_path)}
    p = paths.ensure_env_file(env)
    text = p.read_text(encoding="utf-8")
    token = [ln for ln in text.splitlines() if ln.startswith("IRIS_TOKEN=")][0].split("=", 1)[1]
    assert len(token) >= doctor.MIN_TOKEN_CHARS
    assert "HUB_HOST" not in text and "HUB_PORT" not in text
    paths.ensure_env_file(env)
    assert p.read_text(encoding="utf-8") == text  # idempotent


# ---------------------------------------------------------------- backups

def _make_db(path: Path, rows: int = 3) -> Path:
    c = sqlite3.connect(path)
    c.execute("CREATE TABLE t (v TEXT)")
    c.executemany("INSERT INTO t VALUES (?)", [(f"row{i}",) for i in range(rows)])
    c.commit()
    c.close()
    return path


def _count(path: Path) -> int:
    c = sqlite3.connect(path)
    try:
        return c.execute("SELECT count(*) FROM t").fetchone()[0]
    finally:
        c.close()


def test_backup_is_consistent_and_verified(tmp_path):
    db = _make_db(tmp_path / "iris.db")
    out = backup.make_backup(db, tmp_path / "b", now=datetime(2026, 1, 2, 3, 4, 5))
    assert out.name == "iris-20260102-030405.db"
    assert backup.verify(out)
    assert _count(out) == 3
    assert not list((tmp_path / "b").glob("*.tmp"))


def test_backup_retention_keeps_newest_seven(tmp_path):
    db = _make_db(tmp_path / "iris.db")
    start = datetime(2026, 1, 1)
    for i in range(10):
        backup.make_backup(db, tmp_path / "b", now=start + timedelta(days=i))
    names = [p.name for p in backup.list_backups(tmp_path / "b")]
    assert len(names) == 7
    assert names[0].startswith("iris-20260104") and names[-1].startswith("iris-20260110")


def test_daily_backup_once_per_day_and_never_raises(tmp_path):
    db = _make_db(tmp_path / "iris.db")
    day = datetime(2026, 5, 5, 9)
    assert backup.daily_backup(db, tmp_path / "b", day) is not None
    assert backup.daily_backup(db, tmp_path / "b", day + timedelta(hours=3)) is None
    assert backup.daily_backup(tmp_path / "missing.db", tmp_path / "b", day) is None


def test_failed_backup_leaves_no_partial_file(tmp_path):
    bad = tmp_path / "iris.db"
    bad.write_bytes(b"this is not a sqlite database" * 50)
    with pytest.raises(sqlite3.Error):
        backup.make_backup(bad, tmp_path / "b")
    assert list((tmp_path / "b").glob("iris-*")) == []


def test_restore_roundtrip_and_safety(tmp_path):
    db = _make_db(tmp_path / "iris.db", rows=3)
    snap = backup.make_backup(db, tmp_path / "b")
    c = sqlite3.connect(db)
    c.execute("INSERT INTO t VALUES ('later')")
    c.commit()
    c.close()
    with pytest.raises(RuntimeError):
        backup.restore(snap, db, running=True)
    backup.restore(snap, db, running=False)
    assert _count(db) == 3
    pre = db.with_name("iris.db.pre-restore")
    assert _count(pre) == 4
    corrupt = tmp_path / "iris-20200101-000000.db"
    corrupt.write_bytes(b"garbage" * 100)
    with pytest.raises(sqlite3.Error):
        backup.restore(corrupt, db, running=False)


def test_backup_cli(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("IRIS_HOME", str(tmp_path))
    _make_db(tmp_path / "iris.db")
    assert backup.main([]) == 0
    assert backup.main(["--list"]) == 0
    assert "iris-" in capsys.readouterr().out
    assert backup.main(["--restore", "latest", "--force"]) == 0


# ---------------------------------------------------------------- version compat

def test_version_parse():
    assert version.parse("v1.2.3") == (1, 2, 3)
    assert version.parse("1.2") == (1, 2, 0)
    assert version.parse("junk") == (0, 0, 0)


def test_compat_levels():
    assert version.check_compat("1.0.5", "1.0.0")["level"] == "ok"
    assert version.check_compat("1.1.0", "1.0.0")["level"] == "warn"
    assert version.check_compat("2.0.0", "1.0.0")["level"] == "error"
    assert version.check_compat("1.0.0", "1.0.0", client_protocol=99)["level"] == "error"
    assert version.check_compat("0.9.0", "1.0.0")["ok"] is False


def test_status_reports_version():
    from fastapi.testclient import TestClient

    from hub import server

    r = TestClient(server.app).get("/status")
    body = r.json()
    assert body["version"] == version.get_version()
    assert body["protocol"] == version.PROTOCOL


# ---------------------------------------------------------------- doctor prod checks

def test_doctor_production_flags_wildcard_bind_and_weak_token(tmp_path):
    env = {"IRIS_HOME": str(tmp_path), "HUB_HOST": "0.0.0.0", "IRIS_TOKEN": "short"}
    res = {c.name: c for c in doctor.check_production(env, tmp_path)}
    assert res["bind address"].status == doctor.FAIL
    assert res["production token"].status == doctor.FAIL


def test_doctor_production_ok(tmp_path):
    paths.ensure_env_file({"IRIS_HOME": str(tmp_path)})
    _make_db(tmp_path / "iris.db")
    backup.make_backup(tmp_path / "iris.db", tmp_path / "backups")
    token = "x" * 40
    env = {"IRIS_HOME": str(tmp_path), "HUB_HOST": "100.64.0.1", "IRIS_TOKEN": token}
    res = {c.name: c for c in doctor.check_production(env, tmp_path)}
    assert res["bind address"].status == doctor.PASS
    assert res["backups"].status == doctor.PASS
    assert res["production token"].status == doctor.PASS


# ---------------------------------------------------------------- backup permissions

def test_backup_permissions_posix(tmp_path):
    import os
    import sys

    if sys.platform == "win32":
        pytest.skip("POSIX modes only")
    db = _make_db(tmp_path / "iris.db")
    out = backup.make_backup(db, tmp_path / "b")
    assert (tmp_path / "b").stat().st_mode & 0o777 == 0o700
    assert out.stat().st_mode & 0o777 == 0o600
    backup.restore(out, db, running=False)
    assert db.with_name("iris.db.pre-restore").stat().st_mode & 0o777 == 0o600


def test_backup_restricts_via_icacls_on_windows(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(paths.sys, "platform", "win32")
    monkeypatch.setenv("USERNAME", "tester")
    monkeypatch.setattr("subprocess.run", lambda cmd, **kw: calls.append(cmd))
    db = _make_db(tmp_path / "iris.db")
    out = backup.make_backup(db, tmp_path / "b")
    targets = [c[1] for c in calls if c[0] == "icacls"]
    assert str(tmp_path / "b") in targets          # directory
    assert any(t.endswith(".db.tmp") for t in targets)  # temp file, before writing
    assert all("/inheritance:r" in c for c in calls)
    calls.clear()
    backup.restore(out, db, running=False)
    assert any(c[1].endswith(".pre-restore") for c in calls)
