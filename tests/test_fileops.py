"""File operations: sandboxing, no-overwrite, Recycle Bin only, zip-slip / bomb guards, risk policy."""
import asyncio
import io
import json
import os
import zipfile
from pathlib import Path

import pytest

from hub.agent import risk
from hub.tools import file_system, fileops, registry


TRASHED: list = []


@pytest.fixture
def root(tmp_path, monkeypatch):
    r = (tmp_path / "home").resolve()
    r.mkdir()
    monkeypatch.setattr(file_system, "_ALLOWED_ROOT", r)
    TRASHED.clear()
    monkeypatch.setattr(fileops, "_trash", lambda p: (TRASHED.append(p), _really_remove(p)))
    return r


def _really_remove(p: Path):
    import shutil
    shutil.rmtree(p) if p.is_dir() else p.unlink()


def call(name, **args):
    return fileops.run_sync(name, args)


def test_move_copy_rename_basic(root):
    (root / "a.txt").write_text("hello")
    (root / "dir").mkdir()
    assert call("file_copy", source="a.txt", destination="b.txt")["ok"]
    assert (root / "a.txt").exists() and (root / "b.txt").read_text() == "hello"
    out = call("file_move", source="b.txt", destination="dir")          # into an existing folder
    assert out["ok"] and (root / "dir" / "b.txt").exists() and not (root / "b.txt").exists()
    out = call("file_rename", path="dir/b.txt", new_name="c.txt")
    assert out["ok"] and (root / "dir" / "c.txt").exists()


def test_never_overwrites(root):
    (root / "a.txt").write_text("A")
    (root / "b.txt").write_text("B")
    for tool in ("file_copy", "file_move"):
        out = call(tool, source="a.txt", destination="b.txt")
        assert out["ok"] is False and "already exists" in out["error"]
    assert (root / "b.txt").read_text() == "B" and (root / "a.txt").exists()
    out = call("file_rename", path="a.txt", new_name="b.txt")
    assert out["ok"] is False and (root / "b.txt").read_text() == "B"


def test_copy_directory_and_into_itself(root):
    (root / "d").mkdir()
    (root / "d" / "x.txt").write_text("x")
    assert call("file_copy", source="d", destination="d2")["files"] == 1
    assert (root / "d2" / "x.txt").exists()
    for tool in ("file_copy", "file_move"):
        out = call(tool, source="d", destination="d/inner")
        assert out["ok"] is False and "itself" in out["error"]


@pytest.mark.parametrize("name", ["", "a/b", "a\\b", "..", ".", "C:x", "x*", "x?", "x|y", "bad."])
def test_rename_rejects_bad_names(root, name):
    (root / "a.txt").write_text("A")
    out = call("file_rename", path="a.txt", new_name=name)
    assert out["ok"] is False and out["error"]
    assert (root / "a.txt").exists()


@pytest.mark.parametrize("tool,args", [
    ("file_move", {"source": "../outside.txt", "destination": "x"}),
    ("file_move", {"source": "a.txt", "destination": "../escape.txt"}),
    ("file_copy", {"source": "a.txt", "destination": "../../x"}),
    ("file_delete", {"path": "../outside.txt"}),
    ("file_hash", {"path": "../outside.txt"}),
    ("zip_create", {"source": "a.txt", "destination": "../x.zip"}),
    ("disk_usage", {"path": ".."}),
    ("find_duplicates", {"path": "../.."}),
    ("file_delete", {"path": "C:\\Windows\\System32"}),
])
def test_sandbox_escape_rejected(root, tool, args):
    (root / "a.txt").write_text("A")
    out = call(tool, **args)
    assert out["ok"] is False and out["error"]


def test_missing_and_empty_args(root):
    for tool in ("file_move", "file_copy", "file_rename", "file_delete", "zip_create", "zip_extract", "file_hash"):
        out = call(tool)
        assert out["ok"] is False and out["error"]
    assert call("file_delete", path="nope.txt")["ok"] is False
    assert fileops.run_sync("file_move", None)["ok"] is False   # type: ignore[arg-type]


def test_protected_folders_and_root_untouchable(root):
    (root / "Documents").mkdir()
    for tool, args in (("file_delete", {"path": "Documents"}), ("file_move", {"source": "Documents", "destination": "x"}),
                       ("file_rename", {"path": "Documents", "new_name": "Docs"})):
        out = call(tool, **args)
        assert out["ok"] is False and "refusing" in out["error"]
    assert (root / "Documents").is_dir()
    (root / "Documents" / "inner").mkdir()
    assert call("file_delete", path="Documents/inner")["ok"]            # inside it is fine


def test_delete_goes_to_trash_never_permanent(root, monkeypatch):
    (root / "x.txt").write_text("x")
    out = call("file_delete", path="x.txt")
    assert out["ok"] and TRASHED and not (root / "x.txt").exists()
    # if the Recycle Bin fails, the file must survive (no fallback to a hard delete)
    (root / "y.txt").write_text("y")

    def boom(p):
        raise RuntimeError("bin unavailable")
    monkeypatch.setattr(fileops, "_trash", boom)
    out = call("file_delete", path="y.txt")
    assert out["ok"] is False and "nothing was deleted" in out["error"]
    assert (root / "y.txt").exists()


def test_zip_roundtrip(root):
    (root / "docs").mkdir()
    (root / "docs" / "a.txt").write_text("alpha")
    (root / "docs" / "sub").mkdir()
    (root / "docs" / "sub" / "b.txt").write_text("beta")
    out = call("zip_create", source="docs")
    assert out["ok"] and out["files"] == 2 and (root / "docs.zip").exists()
    assert call("zip_create", source="docs")["ok"] is False                  # no overwrite
    out = call("zip_extract", path="docs.zip", destination="restored")
    assert out["ok"] and (root / "restored" / "docs" / "sub" / "b.txt").read_text() == "beta"
    assert call("zip_extract", path="docs.zip", destination="restored")["ok"] is False   # non-empty


def test_zip_cannot_contain_itself(root):
    (root / "d").mkdir()
    (root / "d" / "a.txt").write_text("a")
    out = call("zip_create", source="d", destination="d/inside.zip")
    assert out["ok"] is False and "inside" in out["error"]


def _zip_bytes(entries):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for name, data in entries:
            z.writestr(name, data)
    return buf.getvalue()


@pytest.mark.parametrize("evil", ["../evil.txt", "a/../../evil.txt", "/abs/evil.txt", "C:/evil.txt",
                                  "..\\evil.txt", "a\\..\\..\\evil.txt"])
def test_zip_slip_rejected(root, evil):
    (root / "bad.zip").write_bytes(_zip_bytes([("ok.txt", "fine"), (evil, "pwned")]))
    out = call("zip_extract", path="bad.zip", destination="out")
    assert out["ok"] is False and ("zip-slip" in out["error"] or "unsafe" in out["error"] or "escape" in out["error"])
    assert not (root / "out").exists()                      # nothing partially written
    assert not (root.parent / "evil.txt").exists()


def test_zip_symlink_entry_rejected(root):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        info = zipfile.ZipInfo("link")
        info.external_attr = (0o120777 << 16)
        z.writestr(info, "/etc/passwd")
    (root / "l.zip").write_bytes(buf.getvalue())
    out = call("zip_extract", path="l.zip", destination="out")
    assert out["ok"] is False and "symlink" in out["error"]


def test_zip_bomb_by_header_and_by_ratio(root, monkeypatch):
    monkeypatch.setattr(fileops, "MAX_EXTRACT_BYTES", 5 * 1024 * 1024)
    (root / "bomb.zip").write_bytes(_zip_bytes([("big.bin", b"\0" * (8 * 1024 * 1024))]))
    out = call("zip_extract", path="bomb.zip", destination="out")
    assert out["ok"] is False and "bomb" in out["error"] or "expand" in out["error"]
    assert not (root / "out").exists()
    monkeypatch.setattr(fileops, "MAX_EXTRACT_BYTES", 1024 ** 3)
    (root / "ratio.zip").write_bytes(_zip_bytes([("z.bin", b"\0" * (4 * 1024 * 1024))]))     # ~4000:1
    out = call("zip_extract", path="ratio.zip", destination="out2")
    assert out["ok"] is False and "ratio" in out["error"]


def test_zip_entry_count_limit(root, monkeypatch):
    monkeypatch.setattr(fileops, "MAX_EXTRACT_FILES", 5)
    (root / "many.zip").write_bytes(_zip_bytes([(f"f{i}.txt", "x") for i in range(10)]))
    assert call("zip_extract", path="many.zip", destination="out")["ok"] is False


def test_zip_extract_bad_inputs(root):
    (root / "x.txt").write_text("no")
    (root / "corrupt.zip").write_bytes(b"not a zip at all")
    assert call("zip_extract", path="x.txt")["ok"] is False
    assert "not a readable zip" in call("zip_extract", path="corrupt.zip")["error"]


def test_hash(root):
    (root / "h.txt").write_bytes(b"abc")
    out = call("file_hash", path="h.txt")
    assert out["hash"] == "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"
    assert call("file_hash", path="h.txt", algorithm="md5")["hash"] == "900150983cd24fb0d6963f7d28e17f72"
    assert call("file_hash", path="h.txt", algorithm="crc32")["ok"] is False
    assert call("file_hash", path=".")["ok"] is False


def test_disk_usage_and_duplicates(root):
    (root / "p").mkdir()
    (root / "p" / "big.bin").write_bytes(b"x" * 50_000)
    (root / "p" / "small.txt").write_bytes(b"y" * 2_000)
    (root / "p" / "copy.bin").write_bytes(b"x" * 50_000)
    (root / "p" / "other.bin").write_bytes(b"z" * 50_000)       # same size, different content
    out = call("disk_usage", path="p")
    assert out["ok"] and out["total_bytes"] == 152_000
    assert out["largest"][0]["bytes"] == 50_000
    assert call("disk_usage", path="")["ok"]
    dup = call("find_duplicates", path="p")
    assert dup["ok"] and dup["duplicate_groups"] == 1
    assert dup["groups"][0]["copies"] == 2 and dup["wasted_bytes"] == 50_000
    assert (root / "p" / "copy.bin").exists()                   # read-only
    assert call("find_duplicates", path="p/big.bin")["ok"] is False


def test_symlink_not_followed_by_usage(root):
    outside = root.parent / "outside"
    outside.mkdir()
    (outside / "huge.bin").write_bytes(b"q" * 100_000)
    try:
        os.symlink(outside, root / "lnk", target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks not permitted")
    out = call("disk_usage", path="")
    assert out["total_bytes"] < 100_000


# ------------------------------------------------------------------ policy
def test_policy_classes_and_asking(root):
    for n in ("file_hash", "disk_usage", "find_duplicates"):
        assert risk.policy_class(n) == "read_only" and risk.assess(n, {})[0] == "none"
    for n in ("file_move", "file_copy", "file_rename", "file_delete", "zip_create", "zip_extract"):
        assert risk.policy_class(n) == "gated"
        assert risk.extra_gate(n, {}, autonomous=False, tainted=True, allow_autonomous_exec=False,
                               taint_level="low") is not None          # asks under any taint
    assert risk.assess("file_delete", {"path": "x"})[0] == "destructive"
    assert risk.assess("file_move", {"source": "a", "destination": "b"})[0] == "destructive"
    assert risk.assess("file_copy", {"source": "a", "destination": "b"})[0] == "destructive"
    assert risk.assess("file_rename", {"path": "a", "new_name": "b"})[0] == "destructive"
    assert risk.assess("zip_extract", {"path": "a.zip"})[0] == "destructive"
    assert risk.assess("zip_create", {"source": "a"})[0] == "none"     # writes only a NEW file


def test_scratch_moves_do_not_ask(root, monkeypatch):
    scratch = root / "iris-scratch"
    scratch.mkdir()
    monkeypatch.setattr(risk, "SCRATCH_DIR", scratch)
    assert risk.assess("file_move", {"source": str(scratch / "a"), "destination": str(scratch / "b")})[0] == "none"
    assert risk.assess("file_copy", {"source": str(scratch / "a"), "destination": str(scratch / "b")})[0] == "none"
    assert risk.assess("file_copy", {"source": str(scratch / "a"), "destination": "Desktop/b"})[0] == "destructive"
    assert risk.assess("file_move", {"source": str(scratch / ".." / "x"), "destination": str(scratch / "b")})[0] == "destructive"
    assert risk.assess("file_delete", {"path": str(scratch / "a")})[0] == "destructive"   # delete ALWAYS asks


def test_dispatch_through_registry_asks_then_runs(root):
    (root / "x.txt").write_text("x")
    asked = []

    async def deny(card):
        asked.append(card)
        return False

    out = json.loads(asyncio.run(registry.async_dispatch("file_delete", {"path": "x.txt"}, None, confirmer=deny)))
    assert out["ok"] is False and asked and (root / "x.txt").exists()
    # no confirmer and no websocket: fail closed
    out = json.loads(asyncio.run(registry.async_dispatch("file_delete", {"path": "x.txt"}, None)))
    assert out["ok"] is False and (root / "x.txt").exists()

    async def allow(card):
        return True
    out = json.loads(asyncio.run(registry.async_dispatch("file_delete", {"path": "x.txt"}, None, confirmer=allow)))
    assert out["ok"] is True and not (root / "x.txt").exists()
    out = json.loads(asyncio.run(registry.async_dispatch("disk_usage", {"path": ""}, None)))
    assert out["ok"] is True


# ------------------------------------------------------------------ symlinks / junctions
def _mklink(kind, link: Path, target: Path) -> bool:
    import subprocess
    try:
        if kind == "symlink":
            os.symlink(target, link, target_is_directory=target.is_dir())
        else:   # junction (no privileges needed on Windows)
            if os.name != "nt":
                return False
            r = subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)],
                               capture_output=True, text=True)
            if r.returncode != 0:
                return False
        return True
    except (OSError, NotImplementedError):
        return False


@pytest.fixture(params=["symlink", "junction"])
def link_kind(request):
    return request.param


def test_delete_link_removes_only_the_link_never_the_target(root, link_kind):
    target = root / "realdir"
    target.mkdir()
    (target / "keep.txt").write_text("precious")
    if not _mklink(link_kind, root / "lnk", target):
        pytest.skip(f"cannot create a {link_kind} here")
    out = call("file_delete", path="lnk")
    assert out["ok"] and out["kind"] == "link"
    assert not os.path.lexists(root / "lnk")
    assert (target / "keep.txt").read_text() == "precious"
    assert not TRASHED                                   # the target was never sent anywhere


def test_delete_file_symlink(root):
    (root / "real.txt").write_text("x")
    if not _mklink("symlink", root / "l.txt", root / "real.txt"):
        pytest.skip("cannot create a symlink here")
    assert call("file_delete", path="l.txt")["ok"]
    assert (root / "real.txt").read_text() == "x" and not os.path.lexists(root / "l.txt")


def test_link_escaping_sandbox_is_refused(root, link_kind, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("s")
    if not _mklink(link_kind, root / "esc", outside):
        pytest.skip(f"cannot create a {link_kind} here")
    for tool, args in (("file_delete", {"path": "esc"}), ("file_move", {"source": "esc", "destination": "moved"}),
                       ("file_rename", {"path": "esc", "new_name": "esc2"}),
                       ("zip_create", {"source": "esc"}), ("file_copy", {"source": "esc", "destination": "c"})):
        out = call(tool, **args)
        assert out["ok"] is False and out["error"], tool
    assert (outside / "secret.txt").exists()
    assert os.path.lexists(root / "esc") and not (root / "moved").exists()


def test_move_and_rename_act_on_the_link_itself(root, link_kind):
    target = root / "tgt"
    target.mkdir()
    (target / "f.txt").write_text("f")
    if not _mklink(link_kind, root / "lnk", target):
        pytest.skip(f"cannot create a {link_kind} here")
    assert call("file_rename", path="lnk", new_name="lnk2")["ok"]
    assert os.path.lexists(root / "lnk2") and not os.path.lexists(root / "lnk")
    assert (target / "f.txt").exists() and target.is_dir()       # target untouched, not renamed
    assert call("file_move", source="lnk2", destination="lnk3")["ok"]
    assert os.path.lexists(root / "lnk3") and (target / "f.txt").exists() and target.is_dir()


def test_dotdot_through_a_link_cannot_escape(root, tmp_path):
    outside = tmp_path / "out2"
    outside.mkdir()
    (outside / "x.txt").write_text("x")
    if not _mklink("symlink", root / "up", outside):
        pytest.skip("cannot create a symlink here")
    out = call("file_delete", path="up/x.txt")                  # parent resolves outside the sandbox
    assert out["ok"] is False and (outside / "x.txt").exists()


def test_confirmation_reason_names_link_and_target(root, link_kind):
    target = root / "tgt"
    target.mkdir()
    if not _mklink(link_kind, root / "lnk", target):
        pytest.skip(f"cannot create a {link_kind} here")
    level, reason = risk.assess("file_delete", {"path": "lnk"})
    assert level == "destructive" and "lnk" in reason and str(target) in reason
    level, reason = risk.assess("file_move", {"source": "lnk", "destination": "x"})
    assert str(target) in reason


def test_link_into_scratch_does_not_count_as_scratch(root, monkeypatch):
    scratch = root / "iris-scratch"
    scratch.mkdir()
    (scratch / "inner").mkdir()
    monkeypatch.setattr(risk, "SCRATCH_DIR", scratch)
    if not _mklink("symlink", root / "outlink", scratch / "inner"):
        pytest.skip("cannot create a symlink here")
    # the LINK lives outside scratch even though it points into it: moving it must ask
    assert risk.assess("file_move", {"source": "outlink", "destination": str(scratch / "b")})[0] == "destructive"


# ------------------------------------------------------------------ gate/action agreement (scratch) and path aliases
def _scratch_root(root, monkeypatch):
    scratch = root / "iris-scratch"
    scratch.mkdir()
    monkeypatch.setattr(risk, "SCRATCH_DIR", scratch)
    return scratch


@pytest.mark.parametrize("kind", ["symlink", "junction"])
def test_destination_link_inside_scratch_pointing_out_asks(root, monkeypatch, tmp_path, kind):
    scratch = _scratch_root(root, monkeypatch)
    outside = root / "Desktop"
    outside.mkdir()
    if not _mklink(kind, scratch / "gate", outside):
        pytest.skip(f"cannot create a {kind} here")
    dest = str(scratch / "gate" / "x.txt")           # lexically in scratch, really on the Desktop
    for tool, args in (("file_move", {"source": str(scratch / "a"), "destination": dest}),
                       ("file_copy", {"source": str(scratch / "a"), "destination": dest}),
                       ("zip_extract", {"path": str(scratch / "a.zip"), "destination": str(scratch / "gate")}),
                       ("docs_write", {"path": dest})):
        assert risk.assess(tool, args)[0] == "destructive", tool
    # and the action agrees: a copy through that link lands on the Desktop (so asking was right)
    (scratch / "a").write_text("data")
    out = call("file_copy", source=str(scratch / "a"), destination=dest)
    assert out["ok"] and (outside / "x.txt").exists()


def test_plain_scratch_paths_still_free(root, monkeypatch):
    scratch = _scratch_root(root, monkeypatch)
    assert risk.assess("file_copy", {"source": str(scratch / "a"), "destination": str(scratch / "b")})[0] == "none"
    assert risk.assess("zip_extract", {"path": str(scratch / "a.zip"), "destination": str(scratch / "d")})[0] == "none"


def test_source_link_in_scratch_pointing_out_asks(root, monkeypatch):
    scratch = _scratch_root(root, monkeypatch)
    (root / "Pictures").mkdir()
    if not _mklink("symlink", scratch / "lnk", root / "Pictures"):
        pytest.skip("cannot create a symlink here")
    assert risk.assess("file_move", {"source": str(scratch / "lnk"), "destination": str(scratch / "b")})[0] == "destructive"


@pytest.mark.parametrize("alias", [
    "Documents.", "Documents ", "Documents. .", "Documents:stream", "Documents::$DATA", "DOCUMENTS", "documents\\",
    "\\\\?\\{root}\\Documents", "\\\\.\\{root}\\Documents", "//?/{root}/Documents", "Desktop/../Documents.",
    "con", "NUL", "COM1.txt", "Documents\\..\\Documents ",
])
def test_protected_folder_cannot_be_reached_via_aliases(root, alias):
    (root / "Documents").mkdir()
    (root / "Desktop").mkdir()
    raw = alias.replace("{root}", str(root))
    for tool, args in (("file_delete", {"path": raw}), ("file_move", {"source": raw, "destination": "gone"}),
                       ("file_rename", {"path": raw, "new_name": "Docs2"})):
        out = call(tool, **args)
        assert out["ok"] is False and out["error"], (tool, raw)
    assert (root / "Documents").is_dir() and not TRASHED
    assert not (root / "gone").exists() and not (root / "Docs2").exists()


def test_short_name_alias_refused_when_it_differs(root, monkeypatch):
    (root / "Program Files").mkdir()
    monkeypatch.setattr(fileops, "_long_name",
                        lambda p: str(root / "Program Files") if p.upper().endswith("PROGRA~1") else None)
    for tool, args in (("file_delete", {"path": "PROGRA~1"}), ("file_move", {"source": "PROGRA~1", "destination": "x"})):
        out = call(tool, **args)
        assert out["ok"] is False and "short name" in out["error"], tool
    assert (root / "Program Files").is_dir()


def test_short_name_of_protected_folder_refused(root, monkeypatch):
    (root / "Documents").mkdir()
    monkeypatch.setattr(fileops, "_long_name", lambda p: str(root / "Documents") if "DOCUME~1" in p.upper() else None)
    out = call("file_delete", path="DOCUME~1")
    assert out["ok"] is False and (root / "Documents").is_dir()


def test_guard_checks_long_and_resolved_forms(root, monkeypatch):
    # even if a path is spelled innocently, its long-name form is guarded
    (root / "Documents").mkdir()
    (root / "innocent").mkdir()
    monkeypatch.setattr(fileops, "_long_name", lambda p: str(root / "Documents") if p.endswith("innocent") else None)
    with pytest.raises(fileops.OpError):
        fileops._guard_protected(root / "innocent", "delete")


def test_real_8dot3_name_if_available(root):
    if os.name != "nt":
        pytest.skip("windows only")
    import ctypes
    d = root / "Documents"
    d.mkdir()
    buf = ctypes.create_unicode_buffer(260)
    n = ctypes.windll.kernel32.GetShortPathNameW(str(d), buf, 260)
    if not n or Path(buf.value).name.lower() == "documents":
        pytest.skip("8.3 names are disabled on this volume")
    out = call("file_delete", path=Path(buf.value).name)
    assert out["ok"] is False and d.is_dir()


def test_inside_protected_folder_and_normal_names_still_work(root):
    (root / "Documents").mkdir()
    (root / "Documents" / "my.file-1.txt").write_text("x")
    assert call("file_rename", path="Documents/my.file-1.txt", new_name="renamed.v2.txt")["ok"]
    assert call("file_delete", path="Documents/renamed.v2.txt")["ok"]


# ------------------------------------------------------------------ case variants of protected folders
@pytest.mark.parametrize("raw", ["WINDOWS", "Windows", "wInDoWs", "windows/System32", "WINDOWS/SYSTEM32",
                                 "Windows/system32", "windows\\SysWOW64", "PROGRAM FILES", "Program Files (x86)",
                                 "DOCUMENTS", "dOwNlOaDs", "Desktop"])
def test_protected_case_variants_refused(root, raw):
    for d in ("Windows/System32", "Windows/SysWOW64", "Program Files", "Program Files (x86)", "Documents",
              "Downloads", "Desktop"):
        (root / d).mkdir(parents=True, exist_ok=True)
    for tool, args in (("file_delete", {"path": raw}), ("file_move", {"source": raw, "destination": "gone"}),
                       ("file_rename", {"path": raw, "new_name": "renamed"})):
        out = call(tool, **args)
        assert out["ok"] is False and out["error"], (tool, raw)
    assert not TRASHED and not (root / "gone").exists() and not (root / "renamed").exists()


def test_guard_is_casefolded_even_when_normcase_is_identity(root, monkeypatch):
    """Case-sensitive platforms (normcase is a no-op): 'DOCUMENTS' must still be recognised."""
    (root / "Documents").mkdir()
    monkeypatch.setattr(os.path, "normcase", lambda s: s)
    for spelled in ("DOCUMENTS", "documents", "DoCuMeNtS"):
        with pytest.raises(fileops.OpError):
            fileops._guard_protected(root / spelled, "delete")
    with pytest.raises(fileops.OpError):
        fileops._guard_protected(root / "WINDOWS" / "System32", "delete")
    fileops._guard_protected(root / "WINDOWS" / "Temp", "delete")        # elsewhere inside Windows is not core


def test_inside_system_folders_ok_names_still_fine(root):
    (root / "Windows").mkdir()
    (root / "Windows" / "mine.txt").write_text("x")
    assert call("file_rename", path="Windows/mine.txt", new_name="mine2.txt")["ok"]
