"""SE-01 sandbox: audit-hook policy (pure), Job Object limits and end-to-end run_python escapes.

End-to-end cases spawn real children with an explicit scrubbed env (run_python does that itself).
No network is contacted: the connect attempts are blocked before any packet is sent.
"""
import asyncio
import sys
from pathlib import Path

import pytest

from hub.agent import risk
from hub.sandbox import audit, boot
from hub.tools import run_python

WIN = sys.platform == "win32"


# ------------------------------------------------------------------ policy, no process needed
@pytest.fixture
def hook(tmp_path):
    return audit.make_hook([tmp_path], lambda p: p.name == ".env"), tmp_path


@pytest.mark.parametrize("event", ["subprocess.Popen", "os.system", "os.exec", "os.spawn", "ctypes.dlopen",
                                   "winreg.OpenKey", "_winapi.CreateProcess"])
def test_hook_blocks_process_and_native_events(hook, event):
    with pytest.raises(PermissionError):
        hook[0](event, ())


@pytest.mark.parametrize("event", ["socket.connect", "socket.getaddrinfo", "socket.bind", "socket.__new__"])
def test_hook_blocks_network_unless_enabled(hook, tmp_path, event):
    with pytest.raises(PermissionError):
        hook[0](event, ())
    audit.make_hook([tmp_path], network=True)(event, ())  # allowed on request


def test_hook_write_confinement(hook):
    h, scratch = hook
    h("open", (str(scratch / "a.txt"), "w", 0))                      # inside: fine
    h("open", (str(scratch / "sub" / "b.txt"), "a", 0))
    for bad in (scratch.parent / "outside.txt", Path("C:/Windows/x.txt") if WIN else Path("/etc/x")):
        with pytest.raises(PermissionError):
            h("open", (str(bad), "w", 0))
    with pytest.raises(PermissionError):
        h("open", (str(scratch.parent / "z.bin"), None, 0o1 | 0o100))  # O_WRONLY|O_CREAT flag form
    with pytest.raises(PermissionError):
        h("os.remove", (str(scratch.parent / "victim"),))
    with pytest.raises(PermissionError):
        h("os.rename", (str(scratch / "a"), str(scratch.parent / "stolen")))
    h("os.remove", (str(scratch / "own"),))


def test_hook_does_not_confuse_prefix_siblings(hook):
    h, scratch = hook
    sibling = Path(str(scratch) + "_evil") / "x.txt"
    with pytest.raises(PermissionError):
        h("open", (str(sibling), "w", 0))


def test_hook_reads_ok_except_protected(hook):
    h, scratch = hook
    h("open", (str(scratch.parent / "readme.txt"), "r", 0))
    h("open", (3, "r", 0))                                           # file descriptors are ignored
    with pytest.raises(PermissionError):
        h("open", (str(scratch.parent / ".env"), "r", 0))


def test_hook_allow_write_dir(tmp_path):
    extra = tmp_path / "extra"
    h = audit.make_hook([tmp_path / "scratch", extra])
    h("open", (str(extra / "ok.txt"), "w", 0))


# ------------------------------------------------------------------ risk gate
def test_risk_asks_when_restrictions_lifted():
    assert risk.assess("run_python", {"code": "print(1)"})[0] == "none"
    assert risk.assess("run_python", {"code": "print(1)", "network": True})[0] == "outbound"
    assert risk.assess("run_python", {"code": "print(1)", "allow_writes_to": "C:/Users/me/out"})[0] == "destructive"
    assert risk.assess("run_python", {"code": "print(1)", "network": False})[0] == "none"


def test_boot_parse_defaults():
    ns = boot.parse(["s.py", "wd"])
    assert ns.network is False and ns.memory_mb == 1024 and ns.procs == 4


# ------------------------------------------------------------------ end to end (real child)
def run(code, **kw):
    return asyncio.run(run_python.run(code, **kw))


def test_normal_code_still_works():
    r = run("import math\nprint(sum(range(10)), math.sqrt(16))")
    assert r["ok"], r
    assert r["stdout"].split() == ["45", "4.0"]


def test_scratch_folder_is_writable_and_tempfile_works():
    r = run("import tempfile, pathlib\nopen('a.txt','w').write('hi')\n"
            "with tempfile.NamedTemporaryFile('w') as f:\n    f.write('x')\nprint(open('a.txt').read())")
    assert r["ok"], r
    assert "hi" in r["stdout"]


def test_secrets_not_in_environment(monkeypatch):
    monkeypatch.setenv("IRIS_TOKEN", "tok-sandbox-test-1234567890")
    r = run("import os\nprint(os.environ.get('IRIS_TOKEN'))")
    assert r["ok"] and "tok-sandbox" not in r["stdout"]


def test_network_blocked():
    r = run("import socket\nsocket.create_connection(('127.0.0.1', 9), timeout=1)")
    assert not r["ok"] and "network access is off" in r["stderr"]
    r = run("import urllib.request\nurllib.request.urlopen('http://127.0.0.1:9/', timeout=1)")
    assert not r["ok"] and "PermissionError" in r["stderr"]


def test_subprocess_and_system_blocked():
    r = run("import subprocess\nsubprocess.run(['cmd','/c','echo hi'] if __import__('os').name=='nt' else ['echo','hi'])")
    assert not r["ok"] and "not allowed" in r["stderr"]
    r = run("import os\nos.system('echo hi')")
    assert not r["ok"] and "not allowed" in r["stderr"]


def test_write_outside_scratch_blocked(tmp_path):
    target = tmp_path / "escape.txt"
    r = run(f"open({str(target)!r}, 'w').write('x')")
    assert not r["ok"] and "outside the scratch folder" in r["stderr"]
    assert not target.exists()


def test_allow_writes_to_lifts_only_that_folder(tmp_path):
    ok_dir, other = tmp_path / "ok", tmp_path / "other"
    ok_dir.mkdir()
    other.mkdir()
    r = run(f"open({str(ok_dir / 'f.txt')!r}, 'w').write('x')", allow_writes_to=str(ok_dir))
    assert r["ok"], r
    assert (ok_dir / "f.txt").exists()
    r = run(f"open({str(other / 'f.txt')!r}, 'w').write('x')", allow_writes_to=str(ok_dir))
    assert not r["ok"]


def test_protected_file_read_blocked(tmp_path):
    secret = tmp_path / ".env"
    secret.write_text("TOKEN=abc", encoding="utf-8")
    r = run(f"print(open({str(secret)!r}).read())")
    assert not r["ok"] and "protected" in r["stderr"] and "TOKEN" not in r["stdout"]


def test_cannot_import_hub_by_path():
    r = run("import sys\nprint([p for p in sys.path if 'IRIS' in p or p.endswith('worktrees')])")
    assert r["ok"] and r["stdout"].strip() == "[]" or "agent-" not in r["stdout"]


def test_timeout_still_kills():
    r = run("import time\ntime.sleep(30)", timeout=1)
    assert r["timed_out"]


@pytest.mark.skipif(not WIN, reason="Job Object limits are Windows-specific here")
def test_memory_limit_kills_allocation():
    r = run("x = bytearray(2_500_000_000)\nprint(len(x))")
    assert not r["ok"] and ("MemoryError" in r["stderr"] or r["returncode"] != 0)


def test_ctypes_library_loading_blocked():
    r = run("import ctypes\nctypes.CDLL(None) if __import__('os').name != 'nt' else ctypes.WinDLL('kernel32')")
    assert not r["ok"] and "not allowed" in r["stderr"]


def test_fails_closed_when_limits_cannot_be_applied(monkeypatch):
    # the shim exits 97 and the user's script must not run
    from hub.sandbox import job
    monkeypatch.setattr(job, "apply_limits", lambda *a, **k: (False, "forced failure"))
    import subprocess
    marker = Path(sys.executable).parent / "never_written.marker"
    code = f"open({str(marker)!r}, 'w')"
    root = str(Path(boot.__file__).resolve().parents[2])
    script = Path(root) / ".sandbox_probe_tmp.py"
    script.write_text(code, encoding="utf-8")
    try:
        # run main() in-process via a child that patches job first
        probe = ("import sys; sys.path.insert(0, sys.argv[1]); from hub.sandbox import job, boot;"
                 "job.apply_limits=lambda *a, **k:(False,'forced');boot.main(sys.argv[2:])")
        p = subprocess.run([sys.executable, "-I", "-c", probe, root, str(script), str(script.parent)],
                           capture_output=True, text=True, timeout=30, env={"SYSTEMROOT": __import__("os").environ.get("SYSTEMROOT", "")})
    finally:
        script.unlink(missing_ok=True)
    assert p.returncode == boot.EXIT_SANDBOX_FAILED
    assert "forced" in p.stderr
    assert not marker.exists()


# ------------------------------------------------------------------ security review round 2
@pytest.mark.parametrize("event", [
    "_winapi.CreateFile", "_winapi.CreateJunction", "_winapi.CreateNamedPipe", "msvcrt.open_osfhandle",
    "os.kill", "os.killpg", "os.fork", "os.forkpty", "_winapi.OpenProcess", "_winapi.TerminateProcess",
    "_winapi.DuplicateHandle"])
def test_hook_blocks_handle_and_process_events(hook, event):
    with pytest.raises(PermissionError):
        hook[0](event, ())


def test_hook_sqlite_is_confined(hook):
    h, scratch = hook
    h("sqlite3.connect", (":memory:",))
    h("sqlite3.connect", (str(scratch / "ok.db"),))
    with pytest.raises(PermissionError):
        h("sqlite3.connect", (str(scratch.parent / "other.db"),))
    with pytest.raises(PermissionError):
        h("sqlite3.connect", (str(scratch.parent / ".env"),))


def test_hook_links_check_source_and_destination(hook):
    h, scratch = hook
    h("os.link", (str(scratch / "a"), str(scratch / "b")))
    for ev in ("os.link", "os.symlink"):
        with pytest.raises(PermissionError):   # source outside the roots (e.g. a secret)
            h(ev, (str(scratch.parent / "secret"), str(scratch / "b")))
        with pytest.raises(PermissionError):   # destination outside
            h(ev, (str(scratch / "a"), str(scratch.parent / "b")))


def test_hook_follows_symlinks_and_refuses_hardlinked_writes(hook):
    import os
    h, scratch = hook
    outside = scratch.parent / "outside_target.txt"
    outside.write_text("x", encoding="utf-8")
    link = scratch / "lnk.txt"
    try:
        link.symlink_to(outside)
    except (OSError, NotImplementedError):
        link = None
    if link is not None:
        with pytest.raises(PermissionError):
            h("open", (str(link), "w", 0))
    hard = scratch / "hard.txt"
    try:
        os.link(outside, hard)
    except OSError:
        pytest.skip("hard links unavailable")
    with pytest.raises(PermissionError):
        h("open", (str(hard), "a", 0))


def test_hook_sqlite_uri_and_odd_names_refused(hook):
    h, scratch = hook
    for bad in ("file:C:/protected.db?mode=rwc", "FILE:x.db", " file:x.db", "file::memory:?cache=shared",
                "C:evil.db", str(scratch) + "\a.db:stream", b"file:x", None):
        with pytest.raises(PermissionError):
            h("sqlite3.connect", (bad,))
    with pytest.raises(PermissionError):                  # relative: SQLite would use the real cwd
        h("sqlite3.connect", ("rel.db",))
    h("sqlite3.connect", (str(scratch / "abs.db"),))
    with pytest.raises(PermissionError):
        h("sqlite3.connect", ("../up.db",))              # escapes the scratch folder


def test_hook_chdir_confined(hook):
    h, scratch = hook
    h("os.chdir", (str(scratch),))
    h("os.chdir", (str(scratch / "sub"),))
    for bad in (str(scratch.parent), "..", "C:/"):
        with pytest.raises(PermissionError):
            h("os.chdir", (bad,))
    with pytest.raises(PermissionError):
        h("os.fchdir", (3,))


def test_child_cwd_is_scratch_and_cannot_escape_via_chdir_sqlite():
    r = run("import os, sqlite3\nprint(os.getcwd())\nos.chdir('..')")
    assert not r["ok"] and "scratch folder" in r["stderr"] and "iris_py_" in r["stdout"]
    r = run("import sqlite3\nsqlite3.connect('rel.db')")
    assert not r["ok"] and "absolute path" in r["stderr"]


def test_link_count_check_applies_to_regular_files_not_directories(monkeypatch, tmp_path):
    """POSIX directories have st_nlink >= 2 (tempfile opens the scratch dir itself): that is not a hard link."""
    import os
    import stat as st

    def fake(mode, nlink):
        return os.stat_result((mode, 0, 0, nlink, 0, 0, 0, 0, 0, 0))

    f = tmp_path / "f"
    f.write_text("x")
    monkeypatch.setattr(audit.os, "stat", lambda p: fake(st.S_IFDIR | 0o755, 3))
    audit._refuse_hardlinked(f)  # a directory with 3 links: allowed
    monkeypatch.setattr(audit.os, "stat", lambda p: fake(st.S_IFREG | 0o644, 2))
    with pytest.raises(PermissionError):
        audit._refuse_hardlinked(f)  # a regular file with a second name: refused
