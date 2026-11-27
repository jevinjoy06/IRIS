"""NF-21 last-known-good snapshots: allow-list only, secrets never copied, rollback restores. tmp dirs only."""
import json
import sqlite3
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "packaging"))

import hubctl  # noqa: E402
import lkg  # noqa: E402

DAY = 86400.0


def make_home(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    (home / "models.json").write_text('{"roles": {"agent": ["good"]}}', encoding="utf-8")
    (home / ".env").write_text("IRIS_TOKEN=SECRET-TOKEN-VALUE\n", encoding="utf-8")
    (home / "secrets.json").write_text('{"k": "SECRET-IN-SECRETS"}', encoding="utf-8")
    (home / "secrets.enc").write_bytes(b"SECRET-ENC")
    (home / "token.pem").write_text("SECRET-PEM", encoding="utf-8")
    mcp = tmp_path / "mcp.json"
    mcp.write_text('{"servers": {}}', encoding="utf-8")
    db = home / "iris.db"
    c = sqlite3.connect(db)
    c.execute("CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    c.execute("CREATE TABLE connector_config (connector TEXT NOT NULL, key TEXT NOT NULL, value TEXT NOT NULL, "
              "PRIMARY KEY (connector, key))")
    c.execute("CREATE TABLE memories (id INTEGER PRIMARY KEY, text TEXT)")
    c.execute("INSERT INTO memories (text) VALUES ('PRIVATE-MEMORY')")
    c.execute("INSERT INTO settings VALUES ('quiet', 'false')")
    c.execute("INSERT INTO connector_config VALUES ('canvas', 'base_url', 'https://x.edu')")
    c.execute("INSERT INTO connector_config VALUES ('canvas', 'api_token', 'SECRET-TOKEN-ROW')")
    c.commit()
    c.close()
    return home, mcp, db


def tree_bytes(root: Path) -> bytes:
    return b"".join(p.read_bytes() for p in sorted(root.rglob("*")) if p.is_file())


def test_snapshot_copies_only_allow_listed_and_never_secrets(tmp_path):
    home, mcp, db = make_home(tmp_path)
    info = lkg.snapshot(home, db_path=db, mcp_path=mcp, now=1000.0)
    snap = home / "backups" / "lkg"
    names = sorted(p.name for p in snap.rglob("*") if p.is_file())
    assert names == ["lkg.json", "mcp.json", "models.json", "tables.json"]
    blob = tree_bytes(snap)
    for forbidden in (b"SECRET", b"IRIS_TOKEN", b"PRIVATE-MEMORY"):
        assert forbidden not in blob
    tables = json.loads((snap / "tables.json").read_text(encoding="utf-8"))
    assert tables["settings"] == [["quiet", "false"]]
    assert tables["connector_config"] == [["canvas", "base_url", "https://x.edu"]]  # token-ish row dropped
    assert info["created"] == 1000.0


@pytest.mark.parametrize("name", [".env", "secrets.json", "secrets.enc", "iris.db", "iris.db-wal", "x.pem", "oauth_tokens.json"])
def test_refuses_secret_names(name):
    with pytest.raises(ValueError):
        lkg.check_allowed(name)


def test_allowed_names_pass():
    lkg.check_allowed("models.json")
    lkg.check_allowed("mcp.json")


def test_rollback_restores_files_and_settings(tmp_path):
    home, mcp, db = make_home(tmp_path)
    lkg.snapshot(home, db_path=db, mcp_path=mcp, now=1.0)
    (home / "models.json").write_text('{"roles": {"agent": ["broken"]}}', encoding="utf-8")
    mcp.write_text("garbage", encoding="utf-8")
    c = sqlite3.connect(db)
    c.execute("UPDATE settings SET value = 'true' WHERE key = 'quiet'")
    c.execute("INSERT INTO settings VALUES ('junk', '1')")
    c.commit()
    c.close()
    res = lkg.restore(home, db_path=db, mcp_path=mcp)
    assert res["restored"]
    assert json.loads((home / "models.json").read_text(encoding="utf-8"))["roles"]["agent"] == ["good"]
    assert mcp.read_text(encoding="utf-8") == '{"servers": {}}'
    c = sqlite3.connect(db)
    rows = dict(c.execute("SELECT key, value FROM settings").fetchall())
    mem = c.execute("SELECT text FROM memories").fetchall()
    c.close()
    assert rows == {"quiet": "false"}
    assert mem == [("PRIVATE-MEMORY",)]  # nothing outside the allow-list is touched
    assert (home / ".env").read_text(encoding="utf-8").startswith("IRIS_TOKEN=")
    assert list((home / "backups").glob("lkg-pre-restore-*"))  # the broken state is kept, not lost


def test_restore_without_snapshot_is_a_clear_error(tmp_path):
    home, mcp, db = make_home(tmp_path)
    with pytest.raises(RuntimeError, match="no last-known-good"):
        lkg.restore(home, db_path=db, mcp_path=mcp)


def test_maybe_snapshot_needs_a_quiet_day(tmp_path):
    home, mcp, db = make_home(tmp_path)
    now = 10 * DAY
    kw = dict(db_path=db, mcp_path=mcp, now=now)
    (home / "runtime").mkdir()
    (home / "runtime" / "crashloop.json").write_text(json.dumps({"exits": [now - 3600]}), encoding="utf-8")
    assert lkg.maybe_snapshot(home, **kw) is None  # crashed an hour ago
    (home / "runtime" / "crashloop.json").write_text(json.dumps({"exits": [now - 2 * DAY]}), encoding="utf-8")
    (home / "runtime" / "safe_mode.json").write_text("{}", encoding="utf-8")
    assert lkg.maybe_snapshot(home, **kw) is None  # in safe mode: never bless a broken config
    (home / "runtime" / "safe_mode.json").unlink()
    assert lkg.maybe_snapshot(home, **kw) is not None
    assert lkg.maybe_snapshot(home, **kw) is None  # fresh snapshot already exists


def test_cli_rollback_refuses_while_hub_runs(tmp_path, monkeypatch, capsys):
    home, mcp, db = make_home(tmp_path)
    lkg.snapshot(home, db_path=db, mcp_path=mcp, now=1.0)
    monkeypatch.setattr(hubctl, "home", lambda: home)
    monkeypatch.setattr(hubctl, "status", lambda data=None: {"running": True})
    assert hubctl.main(["rollback", "--yes"]) == 1
    assert "stop" in capsys.readouterr().err.lower()
    monkeypatch.setattr(hubctl, "status", lambda data=None: {"running": False})
    monkeypatch.setattr(lkg, "default_paths", lambda data: (db, mcp))
    assert hubctl.main(["rollback", "--yes"]) == 0
