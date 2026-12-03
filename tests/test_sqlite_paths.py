"""A data folder whose name holds ``#``, ``?`` or ``%`` must not change which database is opened.

Pasted raw into a SQLite ``file:`` URI, ``#`` cuts the path short (and drops ``mode=ro``, so an empty database is created
at the cut path), ``?`` starts the query string and ``%41`` is decoded to ``A``. Temp databases only.
"""
import gc
import importlib.util
import re
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

import pytest

from hub import api_health, backup, db_recovery, memory, memory_cli, move, paths, personal_status
from hub.agent import ask_stats, confirm_stats

ROOT = Path(__file__).resolve().parent.parent
FOLDERS = ["iris#1", "50%41", pytest.param("why?", marks=pytest.mark.skipif(
    sys.platform == "win32", reason="Windows does not allow ? in a file name"))]


def _load(name: str, rel: str):
    if not (ROOT / rel).is_file():
        pytest.skip(f"{rel} is not part of this export")
    spec = importlib.util.spec_from_file_location(name, ROOT / rel)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(params=FOLDERS)
def db(request, tmp_path, monkeypatch):
    """A hub database with one fact, one turn pair, one activity row and one setting, in an awkwardly named folder."""
    folder = tmp_path / request.param
    folder.mkdir()
    path = folder / "iris.db"
    monkeypatch.setattr(memory, "_DB_PATH", path)
    memory.init_db()
    memory.write_fact("User likes the colour teal very much")
    memory.save_turn("s1", "user", "what time is it")
    memory.save_turn("s1", "assistant", "It is noon.")
    with closing(memory._connect()) as c, c:
        c.execute("INSERT INTO activity (id, ts, kind, title) VALUES ('a1', '2999-01-01T00:00:00+00:00', "
                  "'confirmation_requested', 't')")
        c.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('persona_name', '\"Alex\"')")
    yield path
    # nothing was ever created at a cut-short or decoded version of the path
    assert [p.name for p in tmp_path.iterdir()] == [folder.name]


def _facts(path: Path) -> int:
    with closing(sqlite3.connect(str(path))) as c:
        return c.execute("SELECT COUNT(*) FROM facts").fetchone()[0]


def _damage(path: Path) -> None:
    gc.collect()   # a damaged file is found at the next start: no handle from this "run" is still open
    for suffix in ("-wal", "-shm"):
        Path(str(path) + suffix).unlink(missing_ok=True)
    raw = bytearray(path.read_bytes())
    raw[:100] = b"X" * 100
    path.write_bytes(bytes(raw))


def test_move_export_carries_the_real_database(db, tmp_path_factory):
    assert move._user_version(db) == memory.SCHEMA_VERSION
    out = tmp_path_factory.mktemp("out") / "me.irisbundle"
    passphrase = "x" * move.MIN_PASSPHRASE
    summary = move.export_bundle(out, passphrase, data=db.parent, db=db, include_keys=False, scrypt_n=2 ** 12)
    assert summary["schema"] == memory.SCHEMA_VERSION
    _manifest, members = move._open(out.read_bytes(), passphrase)
    copy = out.with_name("copy.db")
    copy.write_bytes(members["iris.db"])
    assert _facts(copy) == 1


def test_a_damaged_database_is_noticed_and_restored(db):
    backups = db.parent / "backups"
    backup.make_backup(src=db, dest=backups)
    assert db_recovery.recover_if_corrupt(db, backups)["status"] == "ok"
    assert api_health._quick_check(db) is True
    _damage(db)
    assert api_health._quick_check(db) is False
    assert db_recovery.recover_if_corrupt(db, backups)["status"] == "restored"
    assert _facts(db) == 1


def test_salvage_reads_the_damaged_file_it_was_given(db):
    dest = db.with_name("salvaged.db")
    assert db_recovery._salvage(db, dest) > 0
    assert _facts(dest) == 1


def test_an_old_schema_is_snapshotted_before_migration(db):
    with closing(sqlite3.connect(str(db))) as c, c:
        c.execute("PRAGMA user_version = 0")
    memory.init_db()
    snapshots = list((db.parent / "backups").glob("iris-pre-migration-*.db"))
    assert snapshots and _facts(snapshots[0]) == 1


def test_memory_cli_reads_the_database(db, capsys):
    with closing(memory._connect()) as c, c:
        c.execute("INSERT INTO facts (tier, content, created_at, expires_at) VALUES ('relevant', 'User is away', "
                  "'2000-01-01T00:00:00+00:00', '2000-01-02T00:00:00+00:00')")
    assert [r["reason"] for r in memory_cli.find_suspects(db)] == ["expired"]
    assert memory_cli.main(["upkeep", "--db", str(db), "--status"]) == 0
    assert '"facts_total": 2' in capsys.readouterr().out
    assert memory_cli.main(["upkeep", "--db", str(db)]) == 0
    assert "scanned" in capsys.readouterr().out


def test_stats_readers_read_the_database(db):
    assert ask_stats.compute(db)["assistant_turns"] == 1
    assert [r[0] for r in confirm_stats._load(db, 3600)] == ["confirmation_requested"]
    with closing(personal_status.connect_ro(db)) as c:
        assert c.execute("SELECT COUNT(*) FROM facts").fetchone()[0] == 1


def test_last_known_good_snapshot_reads_the_database(db):
    lkg = _load("lkg_paths", "packaging/lkg.py")
    assert lkg._read_tables(db)["settings"]


def test_doctor_counts_the_paired_devices(db):
    from hub import doctor

    with closing(sqlite3.connect(str(db))) as c, c:
        c.execute("CREATE TABLE IF NOT EXISTS oauth_grants (revoked_at TEXT)")
        c.execute("DELETE FROM oauth_grants")
        c.execute("INSERT INTO oauth_grants (revoked_at) VALUES (NULL)")
    found = {c.name: c.detail for c in doctor.check_oauth(db.parent, {"DB_PATH": str(db)})}
    assert found["Paired devices"] == "1 active grant(s)"


def test_script_readers_read_the_database(db):
    bench = _load("latency_bench_paths", "scripts/latency_bench.py")
    seed = _load("seed_staging_paths", "scripts/seed_staging.py")
    with closing(sqlite3.connect(str(db))) as c, c:
        c.execute("CREATE TABLE IF NOT EXISTS turn_traces (triage TEXT, total_ms REAL, spans TEXT, started_at TEXT)")
        c.execute("INSERT INTO turn_traces (triage, total_ms, spans, started_at) VALUES ('reply', 5, '[]', '2999')")
    assert len(bench.read_traces(db)) == 1
    assert seed.content_hash(db)


def test_the_uri_is_read_only_and_names_the_exact_file(db):
    uri = paths.sqlite_ro_uri(db)
    assert uri.startswith("file:///") and uri.endswith("?mode=ro") and uri.count("?") == 1 and "#" not in uri
    with closing(sqlite3.connect(uri, uri=True)) as c:
        assert c.execute("SELECT COUNT(*) FROM facts").fetchone()[0] == 1
        with pytest.raises(sqlite3.OperationalError):
            c.execute("DELETE FROM facts")


@pytest.mark.skipif(sys.platform != "win32", reason="UNC paths are Windows paths")
def test_a_network_share_uri_has_an_empty_authority():
    assert paths.sqlite_ro_uri(Path(r"\\nas.invalid\share\iris#1\iris.db")) == \
        "file:////nas.invalid/share/iris%231/iris.db?mode=ro"


def test_no_hub_code_pastes_a_path_into_a_sqlite_uri():
    files = [*(ROOT / "hub").rglob("*.py"), *(ROOT / "packaging").rglob("*.py"),
             ROOT / "scripts" / "latency_bench.py", ROOT / "scripts" / "seed_staging.py"]
    raw = re.compile(r"""file:\{.*\?mode=""")
    bad = [f"{p.relative_to(ROOT).as_posix()}:{n}" for p in files if p.is_file()
           for n, line in enumerate(p.read_text(encoding="utf-8").splitlines(), 1) if raw.search(line)]
    assert not bad, "use hub.paths.sqlite_ro_uri: " + ", ".join(bad)
