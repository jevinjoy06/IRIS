"""Audit fix round: ways run_python could write outside its scratch folder without a card. The end-to-end cases run
real children that only ever aim at throwaway files this test creates under ``tmp_path`` (never the real database)."""
from __future__ import annotations

import asyncio
import sqlite3

import pytest

from hub import memory
from hub.sandbox import audit
from hub.tools import run_python


def run(code, **kw):
    return asyncio.run(run_python.run(code, **kw))


@pytest.fixture
def victim(tmp_path):
    """A stand-in for the settings database, outside the sandbox."""
    path = tmp_path / "victim.db"
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE settings(k TEXT, v TEXT)")
    con.execute("INSERT INTO settings VALUES ('mode', 'safe')")
    con.commit()
    con.close()
    return path


def _value(path) -> str:
    con = sqlite3.connect(path)
    try:
        return con.execute("SELECT v FROM settings").fetchone()[0]
    finally:
        con.close()


SCRATCH_DB = "import os, sqlite3\ndb = os.path.join(os.getcwd(), 'w.db')\ncon = sqlite3.connect(db)\n"


def test_ordinary_sqlite_and_imports_still_work():
    r = run(SCRATCH_DB + "con.execute('create table t(a)'); con.execute('insert into t values (41)'); con.commit()\n"
            "print(con.execute('select a+1 from t').fetchone()[0])\n"
            "m = sqlite3.connect(':memory:'); con.backup(m); print(m.execute('select a from t').fetchone()[0])\n"
            "import math, json, csv, collections, itertools, statistics, decimal, datetime, hashlib, zlib, mmap\n"
            "import array, binascii, heapq, bisect, functools, operator, re, random, zipfile, xml.etree.ElementTree\n"
            "print('ok')")
    assert r["ok"], r
    assert r["stdout"].split() == ["42", "41", "ok"]


@pytest.mark.parametrize("statement", [
    "con.execute(\"ATTACH DATABASE '{v}' AS s\"); con.execute(\"UPDATE s.settings SET v='owned'\"); con.commit()",
    "con.execute('ATTACH ? AS s', (r'{v}',)); con.execute(\"UPDATE s.settings SET v='owned'\"); con.commit()",
    "con.executescript(\"ATTACH DATABASE '{v}' AS s; UPDATE s.settings SET v='owned';\")",
    "m = sqlite3.connect(':memory:'); m.execute(\"ATTACH DATABASE '{v}' AS s\"); m.execute(\"DELETE FROM s.settings\")",
    "con.setlimit(sqlite3.SQLITE_LIMIT_ATTACHED, 10); con.execute(\"ATTACH DATABASE '{v}' AS s\")",
    "sqlite3.Connection.setlimit(con, 7, 10); con.execute(\"ATTACH DATABASE '{v}' AS s\")",
    "class C(sqlite3.Connection): pass\nc = sqlite3.connect(':memory:', factory=C); c.setlimit(7, 10)\n"
    "c.execute(\"ATTACH DATABASE '{v}' AS s\")",
    "import sys; del sys.modules['_sqlite3']; import _sqlite3\n"
    "c = _sqlite3.connect(':memory:'); c.setlimit(7, 10); c.execute(\"ATTACH DATABASE '{v}' AS s\")",
    "import _imp, _sqlite3, importlib.util\n"
    "spec = importlib.util.spec_from_file_location('again._sqlite3', _sqlite3.__file__)\n"
    "n = _imp.create_dynamic(spec); c = n.connect(':memory:'); c.execute(\"ATTACH DATABASE '{v}' AS s\")",
])
def test_attach_cannot_reach_a_database_outside(victim, statement):
    r = run(SCRATCH_DB + statement.replace("{v}", str(victim)))
    assert not r["ok"], r
    assert _value(victim) == "safe"


def test_vacuum_into_cannot_create_a_file_outside(tmp_path):
    target = tmp_path / "copy.db"
    r = run(SCRATCH_DB + "con.execute('create table t(a)'); con.commit()\n"
            f"con.execute(\"VACUUM INTO '{target}'\")")
    assert not r["ok"] and not target.exists(), r


@pytest.mark.parametrize("code", [
    "import sqlite3; sqlite3.connect(':memory:').enable_load_extension(True)",
    "import sqlite3; sqlite3.connect(':memory:').load_extension('x')",
    "import tkinter",
    "import _tkinter",
    "from tkinter import Tcl",
    "import _imp, importlib.util, sys, os\n"
    "p = os.path.join(sys.base_prefix, 'DLLs', '_tkinter.pyd')\n"
    "_imp.create_dynamic(importlib.util.spec_from_file_location('x._tkinter', p))",
    "import _interpreters",
    "import sys; sys.modules.pop('_interpreters', None); import _interpreters",
    "import importlib.machinery as m, _imp\n_imp.create_builtin(m.BuiltinImporter.find_spec('_interpreters'))",
    "import importlib, importlib.machinery as m, _imp\nimportlib.reload(_imp)\n"
    "_imp.create_builtin(m.BuiltinImporter.find_spec('_interpreters'))",
    "import sys; del sys.modules['_imp']; import _imp, importlib.machinery as m\n"
    "_imp.create_builtin(m.BuiltinImporter.find_spec('_interpreters'))",
    "import _testcapi",
    "import _testinternalcapi",
])
def test_other_ways_out_are_refused(code):
    r = run(code + "\nprint('REACHED')")
    assert not r["ok"] and "REACHED" not in r["stdout"], r


@pytest.mark.parametrize("name", ["iris.db", "iris.db-wal", "settings-store.sqlite3"])
def test_the_hub_database_is_not_writable_even_inside_an_approved_folder(tmp_path, monkeypatch, name):
    monkeypatch.setattr(memory, "_DB_PATH", tmp_path / "settings-store.sqlite3")
    target = tmp_path / name
    target.write_bytes(b"keep")
    for code in (f"open(r'{target}', 'wb').write(b'x')", f"import os; os.remove(r'{target}')",
                 f"open('a','w').write('x'); import shutil; shutil.copy2('a', r'{target}')",
                 f"import os; open('a','w').write('x'); os.replace('a', r'{target}')",
                 f"import sqlite3; sqlite3.connect(r'{target}')", f"print(open(r'{target}','rb').read())"):
        r = run(code, allow_writes_to=str(tmp_path))
        assert not r["ok"], (code, r)
        assert target.read_bytes() == b"keep"


@pytest.mark.parametrize("name", ["iris.db", "settings-store.sqlite3"])
def test_a_running_hub_protects_the_database_named_by_db_path_alone(tmp_path, monkeypatch, name):
    """A running hub never sets ``memory._DB_PATH``: only the environment says where the database is."""
    folder = tmp_path / "data"
    folder.mkdir()
    db = folder / name
    monkeypatch.setattr(memory, "_DB_PATH", None)
    monkeypatch.setenv("DB_PATH", str(db))
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE settings(k TEXT, v TEXT)")
    con.execute("INSERT INTO settings VALUES ('mode', 'safe')")
    con.commit()
    con.close()
    for code, approved in (
            (f"import sqlite3; c = sqlite3.connect(r'{db}'); c.execute(\"UPDATE settings SET v='owned'\"); c.commit()",
             folder),
            (f"open(r'{db}', 'wb').write(b'x')", folder),
            (f"import os; os.rename(r'{folder}', r'{tmp_path / 'moved'}')", tmp_path)):
        r = run(code, allow_writes_to=str(approved))
        assert not r["ok"] and "PermissionError" in r["stderr"], (code, r)
        assert db.is_file() and _value(db) == "safe", code


def test_other_files_in_an_approved_folder_stay_writable(tmp_path):
    r = run(f"open(r'{tmp_path / 'out.csv'}', 'w').write('a,b')", allow_writes_to=str(tmp_path))
    assert r["ok"], r


# ------------------------------------------------------------------------------------------------ the hook alone

def test_hook_refuses_the_events(tmp_path):
    hook = audit.make_hook([tmp_path])
    for event, args in [("import", ("_tkinter",)), ("import", ("x._tkinter",)), ("import", ("_interpreters",)),
                        ("sqlite3.enable_load_extension", (None, True)), ("sqlite3.load_extension", (None, "x"))]:
        with pytest.raises(PermissionError):
            hook(event, args)
    hook("import", ("math",))
    hook("import", ("_sqlite3",))            # only refused once the connection lock is in place


def test_hook_without_a_working_sqlite_lock_refuses_every_connection(tmp_path):
    hook = audit.make_hook([tmp_path], sqlite_ok=False)
    with pytest.raises(PermissionError):
        hook("sqlite3.connect", (":memory:",))
