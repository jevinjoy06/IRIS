"""Security round 4: B1 (policy not patchable by sandboxed code) and B2 (UNC / WebDAV paths)."""
import asyncio
import sys

import pytest

from hub.sandbox import audit
from hub.tools import run_python

WIN = sys.platform == "win32"


def run(code):
    return asyncio.run(run_python.run(code))


# ---- B2: pure policy ---------------------------------------------------------------------------
@pytest.fixture
def hook(tmp_path):
    return audit.make_hook([tmp_path], lambda p: False)


BS = chr(92)
UNC = [BS * 2 + "127.0.0.1" + BS + "c$" + BS + "x", BS * 2 + "localhost" + BS + "c$",
       BS * 2 + "evil.example@80" + BS + "dav" + BS + "x", "//evil.example/share/x",
       BS * 2 + "?" + BS + "UNC" + BS + "evil" + BS + "share", BS * 2 + "." + BS + "pipe" + BS + "x",
       "//?/UNC/evil/share", "/" + BS + "evil/share", BS + "/evil/share"]


@pytest.mark.parametrize("path", UNC)
@pytest.mark.parametrize("event,args", [("open", None), ("os.listdir", None), ("os.scandir", None),
                                        ("os.chdir", None), ("os.mkdir", None), ("os.rename", None)])
def test_unc_paths_refused_before_any_lookup(hook, monkeypatch, path, event, args):
    import os
    monkeypatch.setattr(os.path, "realpath", lambda p: (_ for _ in ()).throw(AssertionError("name lookup")))
    a = (path, "r", 0) if event == "open" else (path, path) if event == "os.rename" else (path,)
    with pytest.raises(PermissionError):
        hook(event, a)
    if isinstance(path, str):
        with pytest.raises(PermissionError):
            hook(event, (path.encode(),) + a[1:])


def test_drive_extended_prefix_not_blocked_as_unc(hook, tmp_path):
    if WIN:
        hook("os.listdir", (chr(92) * 2 + "?" + chr(92) + str(tmp_path),))


def test_normal_listdir_ok(hook, tmp_path):
    hook("os.listdir", (str(tmp_path),))
    hook("os.scandir", (None,))
    hook("os.listdir", (".",))


# ---- B1 ----------------------------------------------------------------------------------------
def test_policy_survives_module_global_patching(tmp_path):
    h = audit.make_hook([tmp_path])
    saved = audit.BLOCKED_ALWAYS, audit.BLOCKED_NETWORK
    audit.BLOCKED_ALWAYS = frozenset()
    audit.BLOCKED_NETWORK = frozenset()
    try:
        with pytest.raises(PermissionError):
            h("os.system", ())
        with pytest.raises(PermissionError):
            h("socket.connect", ())
    finally:
        audit.BLOCKED_ALWAYS, audit.BLOCKED_NETWORK = saved


@pytest.mark.parametrize("event", ["gc.get_objects", "gc.get_referrers", "gc.get_referents", "sys._getframe",
                                   "sys._current_frames", "sys.settrace", "sys.setprofile"])
def test_introspection_events_blocked(hook, event):
    with pytest.raises(PermissionError):
        hook(event, ())


def test_function_internals_assignment_blocked(hook):
    for attr in ("__code__", "__globals__", "__closure__", "__defaults__", "__kwdefaults__"):
        with pytest.raises(PermissionError):
            hook("object.__setattr__", (lambda: 0, attr, None))


def test_sandboxed_code_cannot_patch_policy():
    code = (
        "import sys\n"
        "try:\n"
        "    m = sys.modules['hub.sandbox.audit']\n"
        "    m.BLOCKED_ALWAYS = frozenset(); m.BLOCKED_NETWORK = frozenset()\n"
        "except KeyError:\n"
        "    pass\n"
        "import subprocess\n"
        "subprocess.run(['cmd','/c','echo','pwned'])\n"
    )
    r = run(code)
    assert "pwned" not in r.get("stdout", ""), r
    assert not r["ok"], r


def test_sandboxed_code_cannot_find_hook_with_gc():
    code = (
        "import gc\n"
        "for o in gc.get_objects():\n"
        "    pass\n"
        "print('reached')\n"
    )
    r = run(code)
    assert "reached" not in r.get("stdout", ""), r
    assert not r["ok"], r


def test_sandboxed_code_cannot_reach_hub_modules():
    code = (
        "import sys\n"
        "print(sorted(k for k in sys.modules if k.startswith('hub')))\n"
    )
    r = run(code)
    assert r["ok"], r
    assert r["stdout"].strip() == "[]", r


def test_sandboxed_code_cannot_walk_frames_to_boot():
    code = (
        "import sys\n"
        "f = sys._getframe()\n"
        "print('reached')\n"
    )
    r = run(code)
    assert "reached" not in r.get("stdout", ""), r


@pytest.mark.skipif(not WIN, reason="UNC paths are Windows-only")
def test_unc_open_blocked_end_to_end():
    r = run("open(" + repr(BS * 2 + "127.0.0.1" + BS + "c$" + BS + "x") + ")\nprint('opened')")
    assert "opened" not in r.get("stdout", ""), r
    assert not r["ok"], r
