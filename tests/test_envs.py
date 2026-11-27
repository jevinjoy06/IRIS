"""IRIS_ENV runtimes (production | staging | dev), schema versioning and the restore drill."""
import gc
import sqlite3
from pathlib import Path

import pytest

from hub import backup, memory, paths, version


def test_env_name_resolution():
    assert paths.env_name({}) == "dev"
    assert paths.env_name({"IRIS_ENV": "prod"}) == "production"
    assert paths.env_name({"IRIS_ENV": "Production"}) == "production"
    assert paths.env_name({"IRIS_ENV": "staging"}) == "staging"
    assert paths.env_name({"IRIS_HOME": "x"}) == "production"  # legacy: IRIS_HOME implies production
    assert paths.env_name({"IRIS_ENV": "bogus"}) == "dev"
    assert paths.is_production({"IRIS_ENV": "staging"})
    assert not paths.is_production({})


def test_staging_has_separate_data_dir_and_port():
    base = {"LOCALAPPDATA": "C:/L", "XDG_DATA_HOME": "/x"}
    e = {**base, "IRIS_ENV": "staging"}
    p = {**base, "IRIS_ENV": "production"}
    assert paths.data_dir(e) != paths.data_dir(p)
    assert paths.data_dir(e).name in ("IRIS-staging", "iris-staging")
    assert paths.data_dir(p).name in ("IRIS", "iris")
    assert paths.default_port(e) == 7866
    assert paths.default_port(p) == 7865 == paths.default_port({})


def test_staging_env_file_gets_staging_port_and_own_token(tmp_path):
    f = paths.ensure_env_file({"IRIS_ENV": "staging", "IRIS_HOME": str(tmp_path / "s")})
    text = f.read_text(encoding="utf-8")
    assert "HUB_PORT" not in text and "HUB_HOST" not in text  # defaults, never pinned by a generated file
    pf = paths.ensure_env_file({"IRIS_ENV": "production", "IRIS_HOME": str(tmp_path / "p")})
    ptext = pf.read_text(encoding="utf-8")
    assert "HUB_PORT" not in ptext

    def tok(t):
        return [x for x in t.splitlines() if x.startswith("IRIS_TOKEN=")][0]

    assert tok(text) != tok(ptext)  # separate pairing/tokens


def test_status_fields_report_env(monkeypatch):
    monkeypatch.setenv("IRIS_ENV", "staging")
    assert version.status_fields()["env"] == "staging"
    monkeypatch.delenv("IRIS_ENV")
    monkeypatch.delenv("IRIS_HOME", raising=False)
    assert version.status_fields()["env"] == "dev"


def test_doctor_names_the_environment(tmp_path):
    from hub import doctor
    checks = doctor.check_production({"IRIS_ENV": "staging", "IRIS_HOME": str(tmp_path)}, tmp_path)
    assert "staging" in checks[0].detail


def _db(tmp_path, monkeypatch) -> Path:
    db = tmp_path / "iris.db"
    monkeypatch.setattr(memory, "_DB_PATH", db, raising=False)
    return db


def test_init_db_stamps_schema_version(tmp_path, monkeypatch):
    db = _db(tmp_path, monkeypatch)
    memory.init_db()
    c = sqlite3.connect(db)
    assert c.execute("PRAGMA user_version").fetchone()[0] == memory.SCHEMA_VERSION
    c.close()
    memory.init_db()  # idempotent


def test_older_hub_refuses_newer_schema(tmp_path, monkeypatch):
    db = _db(tmp_path, monkeypatch)
    memory.init_db()
    c = sqlite3.connect(db)
    c.execute(f"PRAGMA user_version = {memory.SCHEMA_VERSION + 5}")
    c.commit()
    c.close()
    with pytest.raises(memory.SchemaTooNewError, match="restore a backup"):
        memory.init_db()


def test_legacy_unversioned_db_migrates_forward(tmp_path, monkeypatch):
    db = _db(tmp_path, monkeypatch)
    c = sqlite3.connect(db)
    c.execute("CREATE TABLE facts (id INTEGER PRIMARY KEY AUTOINCREMENT, tier TEXT NOT NULL, content TEXT NOT NULL,"
              " importance REAL NOT NULL DEFAULT 0.5, tags TEXT NOT NULL DEFAULT '[]',"
              " access_count INTEGER NOT NULL DEFAULT 0, last_accessed TEXT, created_at TEXT NOT NULL)")
    c.execute("INSERT INTO facts(tier,content,created_at) VALUES('core','keep me','2026-01-01')")
    c.commit()
    c.close()
    memory.init_db()
    c = sqlite3.connect(db)
    assert c.execute("SELECT content FROM facts").fetchone()[0] == "keep me"
    assert "source" in {r[1] for r in c.execute("PRAGMA table_info(facts)")}
    assert c.execute("PRAGMA user_version").fetchone()[0] == memory.SCHEMA_VERSION
    c.close()


def test_restore_drill_backup_then_restore_roundtrip(tmp_path, monkeypatch):
    db = _db(tmp_path, monkeypatch)
    memory.init_db()
    gc.collect()  # memory._connect() handles are not closed explicitly; free them before the Windows rename
    c = sqlite3.connect(db)
    c.execute("INSERT INTO facts(tier,content,created_at) VALUES('core','before','2026-01-01')")
    c.commit()
    c.close()
    b = backup.make_backup(db, tmp_path / "bk")
    c = sqlite3.connect(db)
    c.execute("DELETE FROM facts")
    c.commit()
    c.close()
    backup.restore(b, db, running=False)
    c = sqlite3.connect(db)
    assert [r[0] for r in c.execute("SELECT content FROM facts")] == ["before"]
    c.close()


def test_cli_apply_profile(monkeypatch):
    import importlib.util
    import sys

    laptop = Path(__file__).resolve().parent.parent / "clients" / "laptop"
    monkeypatch.syspath_prepend(str(laptop))
    spec = importlib.util.spec_from_file_location("iris_cli_main_profiles", laptop / "main.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    monkeypatch.delitem(sys.modules, "oauth_client", raising=False)  # restored at teardown: other tests hold that class
    cfg = {"hub_url": "ws://localhost:7865/ws", "hub_token": "p",
           "profiles": {"staging": {"hub_url": "ws://localhost:7866/ws", "hub_token": "s"}}}
    monkeypatch.delenv("IRIS_PROFILE", raising=False)
    assert m.apply_profile(cfg, None) == cfg
    out = m.apply_profile(cfg, "staging")
    assert (out["hub_url"], out["hub_token"], out["profile"]) == ("ws://localhost:7866/ws", "s", "staging")
    assert cfg["hub_token"] == "p"  # input not mutated
    monkeypatch.setenv("IRIS_PROFILE", "staging")
    assert m.apply_profile(cfg, None)["hub_token"] == "s"
    with pytest.raises(SystemExit):
        m.apply_profile(cfg, "nope")
