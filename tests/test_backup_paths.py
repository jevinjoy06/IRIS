"""A backup must copy the database it was asked for, whatever characters its folder name holds, and a copy without the
database's tables is not a verified backup."""
import sqlite3
from pathlib import Path

import pytest

from hub import backup


def make_db(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.execute("create table facts (text)")
    conn.execute("insert into facts values ('kept')")
    conn.commit()
    conn.close()


def facts(path) -> list:
    conn = sqlite3.connect(path)
    try:
        return conn.execute("select text from facts").fetchall()
    finally:
        conn.close()


@pytest.mark.parametrize("folder", ["owner #1", "50% done", "a#b/c d"])
@pytest.mark.parametrize("make", [backup.make_backup, backup.pre_migration_snapshot], ids=["daily", "pre-migration"])
def test_a_folder_name_with_url_characters_is_backed_up_for_real(tmp_path, folder, make):
    home = tmp_path / folder
    make_db(home / "iris.db")
    made = make(home / "iris.db", home / "backups")
    assert facts(made) == [("kept",)]
    assert backup.verify(made)
    assert [p for p in tmp_path.rglob("*") if p.is_file() and p.stat().st_size == 0] == []  # no stray empty database


def test_a_copy_without_the_tables_is_not_verified(tmp_path):
    empty = tmp_path / "empty.db"
    sqlite3.connect(empty).close()
    assert backup.verify(empty) is False
    make_db(tmp_path / "full.db")
    assert backup.verify(tmp_path / "full.db") is True
    assert backup.verify(tmp_path / "full.db", tables={"facts", "turns"}) is False


def test_a_database_with_no_tables_yet_can_still_be_backed_up(tmp_path):
    sqlite3.connect(tmp_path / "iris.db").close()
    assert backup.make_backup(tmp_path / "iris.db", tmp_path / "backups").exists()
