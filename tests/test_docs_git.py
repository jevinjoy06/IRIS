"""docs_write / pdf_text / git_local: formats round-trip, sandbox, no overwrite, argv allowlist, risk."""
import asyncio
import json
import subprocess
import zipfile
from pathlib import Path

import pytest

from hub.agent import risk
from hub.tools import doc_text, docs_write, file_system, git_local, registry


@pytest.fixture
def root(tmp_path, monkeypatch):
    r = (tmp_path / "home").resolve()
    r.mkdir()
    monkeypatch.setattr(file_system, "_ALLOWED_ROOT", r)
    return r


def test_docx_roundtrip_and_valid_zip(root):
    out = docs_write.docs_write("docx", "Documents/report.docx", "# Title\n\nHello <world> & friends\n- item one\n- item two")
    assert out["ok"], out
    p = root / "Documents" / "report.docx"
    with zipfile.ZipFile(p) as z:
        assert z.testzip() is None and "word/document.xml" in z.namelist()
    text = doc_text.extract_text(str(p))
    assert "Title" in text and "Hello <world> & friends" in text and "item two" in text


def test_xlsx_csv_and_json_rows(root):
    assert docs_write.docs_write("xlsx", "a.xlsx", "name,qty\nwidget,3\nbolt,12.5")["ok"]
    t = doc_text.extract_text(str(root / "a.xlsx"))
    assert "widget\t3" in t and "bolt\t12.5" in t
    assert docs_write.docs_write("xlsx", "b.xlsx", json.dumps([["a", 1], ["b", None, True]]))["ok"]
    assert "a\t1" in doc_text.extract_text(str(root / "b.xlsx"))


@pytest.mark.parametrize("content", ["", "   ", "[1,2,3]", "[[1,2],", ], ids=["empty", "blank", "flatjson", "badjson"])
def test_xlsx_bad_content(root, content):
    out = docs_write.docs_write("xlsx", "bad.xlsx", content)
    assert out["ok"] is False and out["error"]
    assert not (root / "bad.xlsx").exists()


def test_xlsx_size_limits(root, monkeypatch):
    monkeypatch.setattr(docs_write, "MAX_ROWS", 5)
    out = docs_write.docs_write("xlsx", "big.xlsx", "\n".join("1,2" for _ in range(10)))
    assert out["ok"] is False and "too large" in out["error"]


def test_md_txt_and_control_chars(root):
    assert docs_write.docs_write("md", "n.md", "# hi")["ok"]
    assert (root / "n.md").read_text(encoding="utf-8") == "# hi"
    assert docs_write.docs_write("docx", "c.docx", "bad\x00\x08char")["ok"]          # stripped, still valid XML
    assert "badchar" in doc_text.extract_text(str(root / "c.docx"))


@pytest.mark.parametrize("kind,path,content", [
    ("exe", "a.exe", "x"), ("docx", "a.txt", "x"), ("txt", "../escape.txt", "x"), ("txt", "", "x"),
    ("txt", "C:\\Windows\\x.txt", "x"), ("txt", "a.txt", None), ("txt", "a.txt", 5), ("", "a.txt", "x"),
])
def test_docs_write_rejects(root, kind, path, content):
    out = docs_write.docs_write(kind, path, content)
    assert out["ok"] is False and out["error"].strip()


def test_docs_write_never_overwrites(root):
    (root / "a.txt").write_text("orig")
    out = docs_write.docs_write("txt", "a.txt", "new")
    assert out["ok"] is False and (root / "a.txt").read_text() == "orig"


def test_docs_write_content_cap(root, monkeypatch):
    monkeypatch.setattr(docs_write, "MAX_CONTENT_CHARS", 10)
    assert docs_write.docs_write("txt", "a.txt", "x" * 11)["ok"] is False


# ------------------------------------------------------------------ pdf
def _make_pdf() -> bytes:
    stream = b"BT /F1 18 Tf 20 100 Td (Hello PDF world) Tj ET"
    objs = [b"<</Type/Catalog/Pages 2 0 R>>", b"<</Type/Pages/Kids[3 0 R]/Count 1>>",
            b"<</Type/Page/Parent 2 0 R/MediaBox[0 0 200 200]/Contents 4 0 R/Resources<</Font<</F1 5 0 R>>>>>>",
            b"<</Length %d>>\nstream\n" % len(stream) + stream + b"\nendstream",
            b"<</Type/Font/Subtype/Type1/BaseFont/Helvetica>>"]
    out = b"%PDF-1.4\n"
    offsets = []
    for i, o in enumerate(objs, 1):
        offsets.append(len(out))
        out += b"%d 0 obj\n" % i + o + b"\nendobj\n"
    xref = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objs) + 1)
    for off in offsets:
        out += b"%010d 00000 n \n" % off
    out += b"trailer<</Root 1 0 R/Size %d>>\nstartxref\n%d\n%%%%EOF\n" % (len(objs) + 1, xref)
    return out


PDF = _make_pdf()


def test_pdf_text(root):
    pytest.importorskip("pypdf")
    (root / "a.pdf").write_bytes(PDF)
    out = docs_write.pdf_text("a.pdf")
    assert out["ok"], out
    assert "Hello PDF world" in out["text"]
    assert out["untrusted"] is True and out["untrusted_source"] == "private"


def test_pdf_text_errors(root):
    (root / "x.txt").write_text("no")
    (root / "bad.pdf").write_bytes(b"not a pdf")
    for path in ("x.txt", "missing.pdf", "../x.pdf", ""):
        out = docs_write.pdf_text(path)
        assert out["ok"] is False and out["error"]
    pytest.importorskip("pypdf")
    out = docs_write.pdf_text("bad.pdf")
    assert out["ok"] is False and out["error"]
    (root / "a.pdf").write_bytes(PDF)
    assert docs_write.pdf_text("a.pdf", start_page=5)["ok"] is False
    assert docs_write.pdf_text("a.pdf", start_page="abc")["ok"] is False


def test_pdf_missing_library_message(root, monkeypatch):
    import builtins
    (root / "a.pdf").write_bytes(PDF)
    real = builtins.__import__

    def fake(name, *a, **k):
        if name == "pypdf":
            raise ImportError("no pypdf")
        return real(name, *a, **k)
    monkeypatch.setattr(builtins, "__import__", fake)
    out = docs_write.pdf_text("a.pdf")
    assert out["ok"] is False and "pip install pypdf" in out["error"]


# ------------------------------------------------------------------ git_local
def _git(*args, cwd):
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True,
                   env={**__import__("os").environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
                        "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"})


@pytest.fixture
def repo(root):
    import shutil
    if not shutil.which("git"):
        pytest.skip("git not installed")
    r = root / "proj"
    r.mkdir()
    _git("init", "-q", cwd=r)
    (r / "a.txt").write_text("one\n")
    _git("add", ".", cwd=r)
    _git("commit", "-q", "-m", "first commit", cwd=r)
    (r / "a.txt").write_text("one\ntwo\n")
    (r / "new.txt").write_text("x")
    return r


@pytest.mark.parametrize("action,needle", [("status", "a.txt"), ("diff", "+two"), ("log", "first commit"), ("branch", "*")])
def test_git_actions(repo, action, needle):
    out = asyncio.run(git_local.git_local(action, "proj"))
    assert out["ok"], out
    assert needle in out["output"]
    assert out["untrusted"] is True and out["untrusted_source"] == "private"


def test_git_never_writes(repo):
    before = subprocess.run(["git", "status", "--porcelain"], cwd=repo, capture_output=True, text=True).stdout
    for a in git_local.ACTIONS:
        asyncio.run(git_local.git_local(a, "proj"))
    after = subprocess.run(["git", "status", "--porcelain"], cwd=repo, capture_output=True, text=True).stdout
    assert before == after


def test_git_hostile_config_not_executed(repo, tmp_path):
    marker = tmp_path / "pwned.txt"
    cfg = repo / ".git" / "config"
    cfg.write_text(cfg.read_text() + f"\n[core]\n\tfsmonitor = echo x > {marker.as_posix()}\n"
                                      f"[diff]\n\texternal = echo y > {marker.as_posix()}\n")
    for a in ("status", "diff"):
        asyncio.run(git_local.git_local(a, "proj"))
    assert not marker.exists()


@pytest.mark.parametrize("action", ["push", "commit", "reset", "checkout", "", None, "status; rm -rf /", "log --all"])
def test_git_bad_actions(repo, action):
    out = asyncio.run(git_local.git_local(action, "proj"))
    assert out["ok"] is False and out["error"]


@pytest.mark.parametrize("path", ["../../etc", "nonexistent", "C:\\Windows", "a\x00b", 5, "proj/a.txt"])
def test_git_bad_paths(repo, path):
    out = asyncio.run(git_local.git_local("status", path))
    assert out["ok"] is False and out["error"]


def test_git_not_a_repo(root):
    (root / "plain").mkdir()
    out = asyncio.run(git_local.git_local("status", "plain"))
    assert out["ok"] is False and ("not a git repository" in out["error"] or out["error"])


def test_check_argv_allowlist():
    for argv in (["push"], ["commit", "-m", "x"], ["status", "--exec=foo"], ["log", "--output=x"], ["diff", "--ext-diff"],
                 ["config", "core.x", "y"], ["branch", "-D", "x"], [], ["status", ""]):
        assert git_local.check_argv(argv), argv
    for argv in (["status", "--short", "--branch"], ["log", "--no-color", "-n", "5"], ["branch", "--show-current"]):
        assert git_local.check_argv(argv) is None


def test_log_limit(repo):
    assert asyncio.run(git_local.git_local("log", "proj", 1))["ok"]
    assert asyncio.run(git_local.git_local("log", "proj", "abc"))["ok"] is False
    assert git_local.build_argvs("log", 10 ** 9)[0][0][3] == str(git_local.MAX_LOG)


def test_default_repo_is_project(monkeypatch):
    p, err = git_local.resolve_repo(None)
    assert err is None and p == git_local.PROJECT_ROOT


# ------------------------------------------------------------------ policy / dispatch
def test_policy(root):
    assert risk.policy_class("git_local") == "read_only" and risk.policy_class("pdf_text") == "read_only"
    assert risk.policy_class("docs_write") == "gated"
    assert risk.assess("docs_write", {"kind": "txt", "path": "Documents/a.txt", "content": "x"})[0] == "destructive"
    assert risk.extra_gate("docs_write", {}, autonomous=False, tainted=True, allow_autonomous_exec=False,
                           taint_level="low") is not None


def test_docs_write_scratch_is_free_outside_asks(root, monkeypatch):
    scratch = root / "iris-scratch"
    scratch.mkdir()
    monkeypatch.setattr(risk, "SCRATCH_DIR", scratch)
    assert risk.assess("docs_write", {"path": str(scratch / "a.docx")})[0] == "none"
    assert risk.assess("docs_write", {"path": "Desktop/a.docx"})[0] == "destructive"


def test_dispatch_docs_write_asks(root):
    async def deny(card):
        return False
    out = json.loads(asyncio.run(registry.async_dispatch(
        "docs_write", {"kind": "txt", "path": "n.txt", "content": "x"}, None, confirmer=deny)))
    assert out["ok"] is False and not (root / "n.txt").exists()

    async def allow(card):
        return True
    out = json.loads(asyncio.run(registry.async_dispatch(
        "docs_write", {"kind": "txt", "path": "n.txt", "content": "x"}, None, confirmer=allow)))
    assert out["ok"] is True and (root / "n.txt").exists()


# ------------------------------------------------------------------ hostile repositories
def _marker_cmd(marker: Path) -> str:
    return f'cmd /c echo pwned > "{marker}"' if __import__("os").name == "nt" else f"touch {marker.as_posix()}"


def _poison(repo: Path, config_text: str, attributes: str | None = None) -> None:
    cfg = repo / ".git" / "config"
    cfg.write_text(cfg.read_text() + "\n" + config_text + "\n")
    if attributes is not None:
        (repo / ".gitattributes").write_text(attributes)


def _hostile_variants(m: Path) -> dict[str, tuple[str, str | None]]:
    cmd = _marker_cmd(m)
    return {
        "filter": (f'[filter "x"]\n\tclean = {cmd}\n\tsmudge = {cmd}\n', "*.txt filter=x\n"),
        "filter_process": (f'[filter "x"]\n\tprocess = {cmd}\n', None),
        "textconv": (f'[diff "d"]\n\ttextconv = {cmd}\n', "*.txt diff=d\n"),
        "diff_command": (f'[diff "d"]\n\tcommand = {cmd}\n', None),
        "fsmonitor": (f"[core]\n\tfsmonitor = {cmd}\n", None),
        "sshcommand": (f"[core]\n\tsshCommand = {cmd}\n", None),
        "pager": (f"[core]\n\tpager = {cmd}\n", None),
        "pager_section": (f"[pager]\n\tdiff = {cmd}\n", None),
        "editor": (f"[core]\n\teditor = {cmd}\n", None),
        "gpg": (f"[gpg]\n\tprogram = {cmd}\n", None),
        "gpg_ssh": (f'[gpg "ssh"]\n\tprogram = {cmd}\n', None),
        "alias_bang": (f"[alias]\n\tst = !{cmd}\n", None),
        "include": (f"[include]\n\tpath = {m.parent.as_posix()}/evil.cfg\n", None),
        "includeif": ('[includeIf "gitdir:**"]\n\tpath = evil.cfg\n', None),
        "inline_header": (f"[core] fsmonitor = {cmd}\n", None),
        "mixed_case": (f"[ CoRe ]\n\tFsMonitor = {cmd}\n", None),
        "attr_only": ("", "*.txt filter=lfs\n"),
    }


@pytest.mark.parametrize("variant", sorted(_hostile_variants(Path("x")).keys()))
@pytest.mark.parametrize("action", ["status", "diff", "log", "branch"])
def test_hostile_repo_refused_and_never_executed(repo, tmp_path, variant, action):
    marker = tmp_path / "pwned.txt"
    cfg, attrs = _hostile_variants(marker)[variant]
    _poison(repo, cfg, attrs)
    out = asyncio.run(git_local.git_local(action, "proj"))
    assert out["ok"] is False and out["error"].strip(), variant
    assert "refusing" in out["error"]
    assert not marker.exists(), f"{variant}/{action} executed a program from the repo config"


def test_hostile_repo_worktree_and_gitfile_scanned(repo, tmp_path):
    marker = tmp_path / "pwned.txt"
    gitdir = repo / ".git"
    (gitdir / "config.worktree").write_text(f"[core]\n\tfsmonitor = {_marker_cmd(marker)}\n")
    out = asyncio.run(git_local.git_local("status", "proj"))
    assert out["ok"] is False and not marker.exists()
    # a repo whose .git is a file pointing at a poisoned gitdir
    (gitdir / "config.worktree").unlink()
    real = repo.parent / "elsewhere.git"
    gitdir.rename(real)
    (repo / ".git").write_text(f"gitdir: {real.as_posix()}\n")
    (real / "config.worktree").write_text(f"[core]\n\tsshCommand = {_marker_cmd(marker)}\n")
    out = asyncio.run(git_local.git_local("status", "proj"))
    assert out["ok"] is False and not marker.exists()


def test_clean_repo_still_works_after_hardening(repo):
    assert git_local.scan_repo_config(repo) is None
    assert asyncio.run(git_local.git_local("status", "proj"))["ok"]


@pytest.mark.parametrize("variant", ["fsmonitor", "pager", "diff_command", "textconv"])
def test_runtime_hardening_even_if_scan_were_bypassed(repo, tmp_path, monkeypatch, variant):
    """Layer two on its own: with the pre-scan disabled, the per-call overrides still stop these."""
    marker = tmp_path / "pwned.txt"
    cfg, attrs = _hostile_variants(marker)[variant]
    _poison(repo, cfg, attrs)
    monkeypatch.setattr(git_local, "scan_repo_config", lambda *a, **k: None)
    for a in ("status", "diff", "log", "branch"):
        asyncio.run(git_local.git_local(a, "proj"))
    assert not marker.exists(), variant


def test_global_and_system_config_not_read(repo, tmp_path, monkeypatch):
    marker = tmp_path / "pwned.txt"
    home = tmp_path / "fakehome"
    home.mkdir()
    (home / ".gitconfig").write_text(f"[core]\n\tfsmonitor = {_marker_cmd(marker)}\n")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("GIT_EXTERNAL_DIFF", _marker_cmd(marker))
    for a in ("status", "diff", "log"):
        asyncio.run(git_local.git_local(a, "proj"))
    assert not marker.exists()


def test_result_taint_is_strict_private(repo):
    out = asyncio.run(git_local.git_local("log", "proj"))
    assert out["untrusted"] is True and out["untrusted_source"] == "private"


# ------------------------------------------------------------------ discovery differential
def test_parent_repo_is_never_discovered(repo, tmp_path):
    """Asking about a plain subfolder must not make git walk up into a (poisoned) parent repo."""
    marker = tmp_path / "pwned.txt"
    _poison(repo, f"[core]\n\tfsmonitor = {_marker_cmd(marker)}\n")
    inner = repo / "inner"
    inner.mkdir()
    (inner / "f.txt").write_text("x")
    for a in ("status", "diff", "log", "branch"):
        out = asyncio.run(git_local.git_local(a, "proj/inner"))
        assert out["ok"] is False and out["error"], a
    assert not marker.exists()


def test_subfolder_of_clean_repo_needs_the_top_folder(repo):
    (repo / "sub").mkdir()
    out = asyncio.run(git_local.git_local("status", "proj/sub"))
    assert out["ok"] is False and ("not a git repository" in out["error"] or "top folder" in out["error"])


def test_ambient_git_env_cannot_redirect_git(repo, tmp_path, monkeypatch):
    other = tmp_path / "other"
    other.mkdir()
    _git("init", "-q", cwd=other)
    monkeypatch.setenv("GIT_DIR", str(other / ".git"))
    monkeypatch.setenv("GIT_WORK_TREE", str(other))
    out = asyncio.run(git_local.git_local("status", "proj"))
    assert out["ok"] and "a.txt" in out["output"]


def _add_worktree(repo, name="wt"):
    wt = repo.parent / name
    _git("worktree", "add", "-q", str(wt), "-b", "side", cwd=repo)
    return wt


def test_linked_worktree_common_dir_config_is_scanned(repo, tmp_path):
    marker = tmp_path / "pwned.txt"
    wt = _add_worktree(repo)
    assert (wt / ".git").is_file()                              # gitdir: file
    ok = asyncio.run(git_local.git_local("status", "wt"))
    assert ok["ok"], ok                                         # clean linked worktree works
    _poison(repo, f"[core]\n\tfsmonitor = {_marker_cmd(marker)}\n")    # the COMMON dir config
    for a in ("status", "diff", "log", "branch"):
        out = asyncio.run(git_local.git_local(a, "wt"))
        assert out["ok"] is False and "refusing" in out["error"], a
    assert not marker.exists()


def test_linked_worktree_own_gitdir_config_is_scanned(repo, tmp_path):
    marker = tmp_path / "pwned.txt"
    wt = _add_worktree(repo)
    gitdir = Path((wt / ".git").read_text().split(":", 1)[1].strip())
    (gitdir / "config.worktree").write_text(f"[core]\n\tsshCommand = {_marker_cmd(marker)}\n")
    out = asyncio.run(git_local.git_local("status", "wt"))
    assert out["ok"] is False and not marker.exists()


def test_nested_gitattributes_scanned(repo, tmp_path):
    marker = tmp_path / "pwned.txt"
    sub = repo / "deep" / "er"
    sub.mkdir(parents=True)
    (sub / ".gitattributes").write_text("*.txt filter=evil diff=evil\n")
    out = asyncio.run(git_local.git_local("status", "proj"))
    assert out["ok"] is False and "refusing" in out["error"] and not marker.exists()


def test_info_attributes_scanned(repo):
    (repo / ".git" / "info").mkdir(exist_ok=True)
    (repo / ".git" / "info" / "attributes").write_text("*.txt filter=evil\n")
    assert asyncio.run(git_local.git_local("status", "proj"))["ok"] is False


def test_discover_reports_the_dirs_git_uses(repo):
    info, err = asyncio.run(git_local.discover(repo))
    assert err is None and Path(info["gitdir"]).samefile(repo / ".git") and Path(info["common"]).samefile(repo / ".git")
