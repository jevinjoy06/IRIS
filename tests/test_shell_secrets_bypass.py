"""Parser-differential bypasses of the secret-read gate (review finding): all must ask, none may be read-only."""
import os

import pytest

from hub.agent import risk, shellclass
from tests._platform import winp

BYPASSES = [
    r"type hub\.e[n]v", r"type hub\.[e]nv", r"type hub\.e[a-z]v", r"type hub\[.]env", r"cat hub/.e[n]v",
    r'gc ("hub\"+".env")', r'type .e""nv', r"more < .env", r"more < hub\.env", r"findstr . hub\.env",
    r"copy hub\.env %TEMP%\x & type %TEMP%\x",
    r'''powershell -c "$p='.en'+'v';gc hub\$p"''',
    r'powershell -Command "gc (\"hub\\.e\"+\"nv\")"',
    r"powershell -c gc hub\.e`nv", r"type hub\.e^nv", r"type hub\.env::$DATA", r"type hub\.env:secret",
    r"type \\?\C:\proj\hub\.env", r"type \\.\C:\proj\hub\.env", r"type //?/C:/proj/hub/.env",
    r"type \\localhost\c$\proj\hub\.env", r"type \\127.0.0.1\c$\x",
    r"type %REPO%\hub\.env", r"type %SOMEVAR%", r"type %HIDDEN%\x",
    r"gc $env:APPDATA\x", r"cat $HOME/x", "gc $(echo .env)", r"powershell -c gc (Join-Path hub .env)",
    r'powershell -c "gc hub\" + ".env"', "powershell -c \"[IO.File]::ReadAllText('hub\\.env')\"",
    r"powershell -c ""[System.IO.File]::ReadAllText(('hub\.e'+'nv'))""", r"type HUB~1\ENV~1",
    r"type .\hub\..\hub\.env", r"type hub\.env.", r"type hub\.env ", r"gc -Path hub\.e?v", r"gc -LiteralPath hub\.e[n]v",
    r"cmd /c type hub\.e[n]v", r'cmd /c "type hub\.e""nv"', r"cmd /c cmd /c type hub\.env",
    r'powershell -Command "powershell -Command \"gc hub\.env\""', r"cmd /c powershell gc hub\.env",
    r"type hub\.env > %TEMP%\a.txt", r"type hub\.env >> x", r"dir | findstr . hub\.env",
    r"cmd /c for /f %i in (hub\.env) do echo %i", r"for /f %i in ('type hub\.env') do @echo %i",
    r"powershell -c Import-Csv hub\.env", r"powershell -c Select-String . hub\.env",
    r"powershell -c gc ./hub/.env", r"pwsh -c gc hub\.env", r"powershell -nop -c gc hub\.env",
]


@pytest.mark.parametrize("cmd", BYPASSES)
def test_bypass_is_flagged_and_gated(cmd):
    assert shellclass.secret_reason(cmd) is not None, cmd
    assert shellclass.is_read_only(cmd) is False, cmd
    level, _ = risk.assess("execute_command", {"command": cmd, "risk": "none"})
    assert level != "none", cmd


@pytest.mark.parametrize("cmd", [winp(c) for c in [
    "dir", r"type notes.txt", r"type C:\Users\x\Documents\a.txt", r"Get-ChildItem -Path src -Recurse",
    "findstr /s todo *.py", r'type "C:\My Documents\a.txt"', r"findstr /c:\"hello world\" a.txt".replace("\\", ""),
]])
def test_literal_plain_paths_still_pass(cmd):
    assert shellclass.secret_reason(cmd) is None, cmd


def test_symlink_or_junction_hop_onto_a_secret_is_caught(tmp_path):
    real = tmp_path / "vault"
    real.mkdir()
    (real / ".env").write_text("X=1")
    link = tmp_path / "innocent"
    try:
        os.symlink(real, link, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks not permitted here")
    cmd = f"type {link}\\.env"
    # the component check already sees .env; the interesting hop is a link NAMED innocently to a file
    flink = tmp_path / "readme.txt"
    try:
        os.symlink(real / ".env", flink)
    except (OSError, NotImplementedError):
        pytest.skip("file symlinks not permitted here")
    assert shellclass.secret_reason(f"type {flink}") is not None
    assert shellclass.secret_reason(cmd) is not None
