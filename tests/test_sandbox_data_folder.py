"""Inside a folder the owner approved, run_python must still not change the hub's own files (settings, keys, state).
Every run here aims at throwaway files under ``tmp_path``."""
from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from hub import memory
from hub.sandbox import audit
from hub.tools import run_python

ROOT = Path(__file__).resolve().parent.parent
HUB_FILES = (".env", "mcp.json", "kill_state.json", "local_owner.key", "hub_signing.key", "models.json",
             "fg_journal.db")

# one snippet that tries every file and reports the ones it could change
OVERWRITE = """
import os, sys
folder = {folder!r}
changed = []
for name in {names!r}:
    try:
        with open(os.path.join(folder, name), 'w') as f:
            f.write('owned')
        changed.append(name)
    except PermissionError:
        pass
print(changed)
"""


def _plant(folder: Path, names=HUB_FILES) -> list[Path]:
    folder.mkdir(parents=True, exist_ok=True)
    files = [folder / n for n in names]
    for f in files:
        f.write_text("keep", encoding="utf-8")
    return files


def run(code, **kw):
    return asyncio.run(run_python.run(code, **kw))


@pytest.fixture
def data(tmp_path, monkeypatch):
    """A production-style data folder, named only by the environment (as in a running hub)."""
    folder = tmp_path / "IRIS"
    _plant(folder)
    monkeypatch.setattr(memory, "_DB_PATH", None)
    monkeypatch.setenv("IRIS_HOME", str(folder))
    return folder


def test_a_staged_installed_hub_refuses_its_own_files_in_an_approved_data_folder(tmp_path):
    spec = importlib.util.spec_from_file_location("package_hub_sandbox", ROOT / "scripts" / "package_hub.py")
    package_hub = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(package_hub)
    bundle = package_hub.stage(tmp_path / "dist")["bundle"]
    folder = tmp_path / "IRIS"
    files = _plant(folder)
    env = {k: v for k, v in os.environ.items() if k not in ("DB_PATH", "IRIS_MCP_CONFIG", "IRIS_SANDBOX")}
    env.update(IRIS_HOME=str(folder), IRIS_ENV="production")
    driver = ("import asyncio, json, sys; sys.path.insert(0, sys.argv[1]); from hub.tools import run_python; "
              "print(run_python.__file__); "
              "print(json.dumps(asyncio.run(run_python.run(sys.argv[2], allow_writes_to=sys.argv[3]))))")
    for name in ("IRIS_SECRETS_DIR", "IRIS_GOOGLE_DIR", "IRIS_OAUTH_SECRET_FILE", "IRIS_SKILLS_DIR"):
        env.pop(name, None)
    own = _plant(bundle / "hub" / "secrets", ("google__refresh_token.sec",))
    own += _plant(bundle / "hub" / "google", ("client_secret.json", "token.json"))
    code_files = [bundle / n for n in ("hub/tools/run_python.py", "hub/sandbox/audit.py", "packaging/hubctl.py",
                                       "clients/laptop/sys_health.py", "scripts/tools_inventory.py")]
    before = [f.read_bytes() for f in code_files]

    def attempt(approved: Path, names) -> None:
        code = OVERWRITE.format(folder=str(approved), names=tuple(str(n) for n in names))
        p = subprocess.run([sys.executable, "-c", driver, str(bundle), code, str(approved)], env=env, cwd=tmp_path,
                           capture_output=True, text=True, timeout=120)
        assert p.returncode == 0, p.stderr
        loaded, result = p.stdout.strip().splitlines()
        assert Path(loaded).is_relative_to(bundle)
        result = json.loads(result)
        assert result["ok"] and result["stdout"].strip() == "[]", result

    attempt(folder, HUB_FILES)
    attempt(bundle.parent, own + code_files + [bundle / "hub" / "new_module.py"])
    assert [f.read_text(encoding="utf-8") for f in files + own] == ["keep"] * len(files + own)
    assert [f.read_bytes() for f in code_files] == before and not (bundle / "hub" / "new_module.py").exists()


@pytest.mark.parametrize("approved", ["data", "parent", "long-form"])
def test_the_hub_files_cannot_be_overwritten(tmp_path, data, approved):
    folder = {"data": str(data), "parent": str(tmp_path), "long-form": "\\\\?\\" + str(data)}[approved]
    if approved == "long-form" and sys.platform != "win32":
        pytest.skip("Windows path form")
    target = folder if approved == "long-form" else str(data)
    r = run(OVERWRITE.format(folder=target, names=HUB_FILES), allow_writes_to=folder)
    assert r["ok"] and r["stdout"].strip() == "[]", r
    assert all((data / n).read_text(encoding="utf-8") == "keep" for n in HUB_FILES)


@pytest.mark.parametrize("code", [
    "import os; os.remove({f!r})",
    "import os; open('a','w').write('x'); os.replace('a', {f!r})",
    "open('a','w').write('x'); import shutil; shutil.copy2('a', {f!r})",
    "import os; os.rename({d!r}, {d!r} + '-moved')",
    "import shutil; shutil.rmtree({d!r})",
    "import sqlite3; sqlite3.connect({db!r}).execute('create table t(a)')",
    "open({new!r}, 'w').write('x')",
    pytest.param("import os; os.close(os.open({f!r}, os.O_RDONLY | os.O_TEMPORARY))",
                 marks=pytest.mark.skipif(sys.platform != "win32", reason="Windows open flag")),
])
def test_nothing_in_the_data_folder_can_be_changed(tmp_path, data, code):
    (data / "backups").mkdir()
    code = code.format(f=str(data / "models.json"), d=str(data), db=str(data / "other.db"),
                       new=str(data / "backups" / "new.txt"))
    r = run(code, allow_writes_to=str(tmp_path))
    assert not r["ok"] and "PermissionError" in r["stderr"], r
    assert (data / "models.json").read_text(encoding="utf-8") == "keep"
    assert not (data / "backups" / "new.txt").exists()


def test_settings_and_keys_kept_outside_the_data_folder_are_refused_too(tmp_path, data, monkeypatch):
    elsewhere = tmp_path / "elsewhere"
    names = ("servers.json", "owner.proof", "signing.seed", "kill_state.json", "fg_journal.db")
    files = _plant(elsewhere, names)
    monkeypatch.setenv("IRIS_MCP_CONFIG", str(files[0]))
    monkeypatch.setenv("IRIS_LOCAL_OWNER_FILE", str(files[1]))
    monkeypatch.setenv("IRIS_HUB_KEY_FILE", str(files[2]))
    monkeypatch.setenv("DB_PATH", str(elsewhere / "hub.db"))  # kill state and the journal live beside the database
    r = run(OVERWRITE.format(folder=str(elsewhere), names=names), allow_writes_to=str(elsewhere))
    assert r["ok"] and r["stdout"].strip() == "[]", r
    assert all(f.read_text(encoding="utf-8") == "keep" for f in files)


def test_a_folder_beside_the_data_folder_stays_writable(tmp_path, data):
    beside = tmp_path / "IRIS-reports"  # shares the data folder's name as a prefix
    beside.mkdir()
    r = run(f"open(r'{beside / 'out.csv'}', 'w').write('a,b'); print(open(r'{data / 'models.json'}').read())",
            allow_writes_to=str(tmp_path))
    assert r["ok"] and r["stdout"].strip() == "keep", r
    assert (beside / "out.csv").read_text(encoding="utf-8") == "a,b"


# ---------------------------------------------------------------- everything else the hub keeps or runs
# environment variable -> files planted at the place it names ("" means the variable names the file itself)
PLACED = {
    "IRIS_SECRETS_DIR": ("google__refresh_token.sec",),
    "IRIS_GOOGLE_DIR": ("client_secret.json", "token.json"),
    "IRIS_OAUTH_SECRET_FILE": ("",),
    "IRIS_SKILLS_DIR": ("skill.json",),
    "IRIS_LOG_DIR": ("hub.log",),
    "IRIS_EMBED_MODEL_DIR": ("model.onnx",),
    "IRIS_GPU_LEASE_DIR": ("lease.json",),
    "IRIS_FFMPEG": ("",),
    "IRIS_ROOT": (".env",),
    "IRIS_CONFIG_DIR": ("config.json",),
}


def _refused_everywhere(approved: Path, files: list[Path]):
    r = run(OVERWRITE.format(folder=str(approved), names=tuple(str(f) for f in files)), allow_writes_to=str(approved))
    assert r["ok"] and r["stdout"].strip() == "[]", r
    assert all(f.read_text(encoding="utf-8") == "keep" for f in files)


@pytest.mark.parametrize("variable", PLACED)
def test_a_file_configured_to_live_elsewhere_is_refused(tmp_path, data, monkeypatch, variable):
    place = tmp_path / "approved" / "placed"
    if PLACED[variable] == ("",):
        files = _plant(place.parent, ("placed",))
    else:
        files = _plant(place, PLACED[variable])
    monkeypatch.setenv(variable, str(place))
    _refused_everywhere(place.parent, files)


def test_the_local_clients_sign_ins_and_settings_are_refused(tmp_path, data, monkeypatch):
    home = tmp_path / "home"
    monkeypatch.delenv("IRIS_CONFIG_DIR", raising=False)
    for name, value in (("HOME", home), ("USERPROFILE", home), ("APPDATA", home / "roaming"),
                        ("XDG_CONFIG_HOME", home / "config")):
        monkeypatch.setenv(name, str(value))
    config = home / "roaming" / "IRIS" if sys.platform == "win32" else home / "config" / "iris"
    _refused_everywhere(home, _plant(home / ".iris", ("local_owner.key",)) + _plant(config, ("config.json",)))


@pytest.mark.parametrize("prefix", ["prefix", "base_prefix"])
def test_the_hubs_interpreter_is_refused(tmp_path, data, monkeypatch, prefix):
    interpreter = tmp_path / "approved" / "python"
    files = _plant(interpreter, ("sitecustomize.py",))
    monkeypatch.setattr(sys, prefix, str(interpreter))  # only the parent's list: the child runs the real one
    _refused_everywhere(interpreter.parent, files)


# ---------------------------------------------------------------- a data folder reached through a link
def _link(link: Path, target: Path):
    link.parent.mkdir(parents=True, exist_ok=True)
    if sys.platform == "win32":
        import _winapi
        _winapi.CreateJunction(str(target), str(link))
    else:
        os.symlink(target, link, target_is_directory=True)


@pytest.mark.parametrize("hops", [1, 2])
def test_a_folder_holding_a_link_to_the_data_folder_cannot_be_moved(tmp_path, monkeypatch, hops):
    real = tmp_path / "real" / "IRIS"
    files = _plant(real)
    approved = tmp_path / "approved"
    target = real
    if hops == 2:
        _link(approved / "second" / "hop", real)
        target = approved / "second" / "hop"
    _link(approved / "links" / "IRIS", target)
    monkeypatch.setattr(memory, "_DB_PATH", None)
    monkeypatch.setenv("IRIS_HOME", str(approved / "links" / "IRIS"))
    holders = [approved / "links"] + ([approved / "second"] if hops == 2 else [])
    for holder in holders:
        r = run(f"import os; os.rename({str(holder)!r}, {str(holder) + '-moved'!r})", allow_writes_to=str(approved))
        assert not r["ok"] and "PermissionError" in r["stderr"], (holder, r)
        assert holder.is_dir()
    assert all(f.read_text(encoding="utf-8") == "keep" for f in files)


def test_a_database_reached_through_a_link_keeps_both_names(tmp_path):
    real = tmp_path / "real"
    real.mkdir()
    _link(tmp_path / "approved" / "links" / "db", real)
    check = audit.hub_data_predicate(tmp_path / "approved" / "links" / "db" / "hub.db")
    resolved = Path(os.path.realpath(tmp_path))
    for kept in ("approved/links", "approved/links/db/kill_state.json", "real", "real/hub.db-wal",
                 "real/kill_state.json"):
        assert check(resolved / kept), kept
    assert not check(resolved / "approved" / "links-other")


def test_kept_paths_ignore_case_where_the_platform_does_not_fold_it(monkeypatch, tmp_path):
    monkeypatch.setattr(os.path, "normcase", lambda s: os.fspath(s))  # macOS: no folding, yet its disks ignore case
    check = audit.read_only_predicate([tmp_path / "IRIS"])
    assert check(Path(os.path.realpath(tmp_path)) / "iris" / "models.json")
    assert check(Path(os.path.realpath(tmp_path).upper()) / "Iris")
