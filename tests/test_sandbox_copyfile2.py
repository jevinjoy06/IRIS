"""``shutil.copy2`` on Windows (Python 3.12+) copies through ``_winapi.CopyFile2``, which raises no ``open`` event:
sandboxed run_python could create or overwrite any file with it, without a card. The hook judges both ends. Pure:
the hook is called directly, nothing is copied."""
import pytest

from hub.sandbox import audit


def _hook(tmp_path):
    return audit.make_hook([tmp_path / "scratch"], lambda p: p.name == ".env")


def test_copy_inside_scratch_is_allowed(tmp_path):
    s = tmp_path / "scratch"
    _hook(tmp_path)("_winapi.CopyFile2", (str(s / "a"), str(s / "b"), 0))


def test_reading_a_file_from_outside_into_scratch_is_allowed(tmp_path):
    _hook(tmp_path)("_winapi.CopyFile2", (str(tmp_path / "data.csv"), str(tmp_path / "scratch" / "data.csv"), 0))


@pytest.mark.parametrize("src,dst", [
    ("scratch/a", "outside.docx"), ("scratch/a", "scratch/../outside.docx"), (".env", "scratch/copy"),
    ("scratch/a", r"\server\share\x"),
])
def test_copy_that_would_escape_or_leak_is_refused(tmp_path, src, dst):
    full = lambda p: p if p.startswith("\\\\") else str(tmp_path / p)          # noqa: E731
    with pytest.raises(PermissionError):
        _hook(tmp_path)("_winapi.CopyFile2", (full(src), full(dst), 0))
