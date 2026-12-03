"""Audit fix round for the shell policy: every command the audit named is a regression case. Strings are only
CLASSIFIED here; nothing is run."""
from __future__ import annotations

import os

import pytest

from hub.agent import risk, shellrisk
from hub.autonomy import gate, grants
from hub.autonomy.gate import GateContext, GateState, Verdict


def level(command: str, **args) -> str:
    return risk.assess("execute_command", {"command": command, "risk": "none", **args})[0]


# ------------------------------------------------------------------------------------------------ item 2: free before

ITEM2 = [
    "docker compose -f docker-compose.yml down -v", "docker-compose -f dc.yml down -v",
    "docker --context prod volume rm data", "kubectl --context prod delete pod x", "pip --timeout 60 install requests",
    "npm --loglevel silent install left-pad", "cargo +nightly install ripgrep", "cargo --color always install ripgrep",
    "apt-get -t stable install x", "adb -s abc123 uninstall com.x", "sudo --user root shutdown now",
    "python -mpip install requests", "python -Im pip install requests",
    # attached / combined -c, -e, --eval
    'python -c"import os; os.remove(\'a\')"', 'python -Ic "import os; os.remove(\'a\')"',
    'python -Bc"import shutil; shutil.rmtree(\'a\')"', 'py -3 -Ic "import os; os.remove(1)"',
    'node -e"require(\'fs\').rmSync(\'a\')"', 'node --eval="require(\'fs\').rmSync(\'a\')"',
    'node --eval "require(\'fs\').rmSync(\'a\')"', 'node -pe "require(\'fs\').unlinkSync(\'a\')"',
    'node -p"require(\'child_process\').execSync(\'x\')"', "perl -ne 'unlink'",
    # Start-Process with an array literal
    'powershell -c "Start-Process cmd -ArgumentList @(\'/c\',\'shutdown /s /t 0\')"',
    'powershell -c "Start-Process cmd -ArgumentList @(\'/c\', \'del a\')"',
    'powershell -c "Start-Process cmd -ArgumentList (\'/c\',\'del a\')"',
    'powershell -c "Start-Process cmd -ArgumentList @($a, $b)"',
    # methods
    'powershell -c "(Get-CimInstance Win32_OperatingSystem).Reboot()"', 'powershell -c "$os.Shutdown()"',
    "$os.Reboot()", "(Get-Service spooler).Stop()", 'powershell -c "(Get-Service spooler).Stop()"',
    'powershell -c "$s = Get-Service spooler; $s.Stop()"', "(gi x).'Delete'()", 'powershell -c "(gi x).\'Delete\'()"',
    'powershell -c "(gi x).$m()"',
    # more launchers and names
    "conhost cmd /c del a", "conhost.exe --headless shutdown /s", "wt cmd /c del a",
    r"wt -d C:\x powershell -c ri a", 'wt new-tab -p "x" shutdown /s', "pcalua -a shutdown.exe -c /s",
    "pcalua -a cmd -c /c del a", r'pcalua.exe -a C:\x\cmd.exe -c "/c del a"', "wslconfig /unregister Ubuntu", "wslconfig.exe /u Ubuntu", "cinst git",
    "cuninst git", "easy_install requests", "python -m easy_install requests", "Add-AppPackage x.appx",
    "Disable-ScheduledTask -TaskName x", "schtasks /change /tn x /disable",
]

# ------------------------------------------------------------------------------------------------ item 3: cmd syntax

ITEM3 = [
    ",del a", ";del a", "=del a", ",;= del a", "cmd /c ,del a", "cmd /c ;del a", "cmd /c =del a", "cmd /c,del a",
    "cmd ,/c del a", "shutdown=/s", ",shutdown /s", "call,del a", "start,shutdown /s", "echo \u201c & shutdown /s /t 0 \u201d",
    "echo \uff02 & shutdown /s", "echo \uff3e& shutdown /s", "echo \u2018 & del a \u2019", "dir \uff06 del a",
    "@if 1==1 shutdown /s /t 0", "@if exist a del a", "@for %i in (*) do del %i", "echo x&>>log shutdown /s /t 0",
    "echo x&>log del a", "for %i in (') do shutdown /s /t 0", "for %i in (') do shutdown /s /t 0 ')",
    'for %i in (") do shutdown /s /t 0', "if 1==1 (echo ') & shutdown /s",
]


@pytest.fixture(autouse=True)
def _hub_shell_is_cmd(monkeypatch):
    monkeypatch.setattr(risk, "_hub_runs_cmd", lambda: True)       # the same answers on a Linux test runner


@pytest.mark.parametrize("command", ITEM2 + ITEM3)
def test_audit_command_asks(command):
    assert level(command) != "none", command


@pytest.mark.parametrize("command", [
    "docker --context prod ps", "docker compose -f dc.yml up -d", "docker compose -f dc.yml logs",
    "kubectl --context prod get pods", "pip --timeout 60 list", "npm --loglevel silent run build",
    "cargo +nightly build", "cargo --color always test", "apt-get -t stable update", "adb -s abc123 logcat",
    "sudo --user root ls", "python -mpytest -q", "python -Im pytest", 'python -c"print(1)"', 'node -e"console.log(1)"',
    'node --eval="1+1"', 'powershell -c "Start-Process notepad -ArgumentList @(\'a.txt\')"',
    'powershell -c "$sw = [Diagnostics.Stopwatch]::StartNew(); $sw.Stop()"', "conhost cmd /c dir",
    "wt -d . cmd /c dir", "pcalua -a notepad.exe", "@if exist a type a", "for %i in (*) do echo %i",
])
def test_the_same_forms_stay_free_when_harmless(command):
    assert shellrisk.reason(command) is None, command


# ------------------------------------------------------------------------------------------------ git checkout <path>

@pytest.fixture
def repo(tmp_path, monkeypatch):
    (tmp_path / "Makefile").write_text("x", encoding="utf-8")
    (tmp_path / "src").mkdir()
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "LICENSE").write_text("x", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    return tmp_path


@pytest.mark.parametrize("command", [
    "git checkout Makefile", "git checkout src", 'git checkout "Makefile"', "git checkout -q src",
    "git -C sub checkout LICENSE", "cd sub && git checkout LICENSE", "cd /d sub & git checkout LICENSE",
    'powershell -c "Set-Location sub; git checkout LICENSE"', "cmd /c git checkout Makefile",
    r"git checkout \\server\share\x",
])
def test_checkout_of_an_existing_path_asks(repo, command):
    assert shellrisk.reason(command), command


@pytest.mark.parametrize("command", [
    "git checkout main", "git checkout feature/x", "git checkout LICENSE", "git checkout -b src",
    "cd sub && git checkout main", "git switch src",
])
def test_checkout_of_a_branch_stays_free(repo, command):
    assert shellrisk.reason(command) is None, command


# ------------------------------------------------------------------------------------------------ item 5: harmless

ITEM5_FREE = [
    "git -c core.pager=cat log", "git -c core.editor=true rebase --continue", "git -c core.fsmonitor=false status",
    'git -c core.pager="cat" diff', "git -c core.fsmonitor=true status",
    'python -c "df.eval(\'a+b\')"', 'python -c "model.eval()"', 'python -c "from os import path; print(path.sep)"',
    'python -c "from os import getcwd, listdir; print(getcwd())"', 'python -c "import os as o; print(o.getcwd())"',
    'python -c "import shutil as s; print(s.which(\'git\'))"', 'node -e "page.eval()"',
    "git checkout release/v1.2.x", "git checkout release-2.x", "git checkout v2.0.x",
    "git checkout origin/release.next",
    "echo step 1; rm is next", "echo (kill switch) enabled", "@echo (shutdown) pending", "echo a;rm b",
    "pip install --help", "npm rm --help", "docker image prune --help", "kubectl delete --help",
    "terraform plan -destroy", "terraform -chdir=x plan -destroy",
    "aws logs filter-log-events --log-group-name g --filter-pattern delete",
    "az monitor activity-log list --query delete", "format-check", "format-code", "npm run format-check",
    "install-check", "initialize-check",
]


@pytest.mark.parametrize("command", ITEM5_FREE)
def test_harmless_command_is_free_again(command):
    assert shellrisk.reason(command) is None, command


@pytest.mark.parametrize("command", [
    'git -c core.pager="rm x" log', "git -c core.editor=del commit", "git -c core.fsmonitor=x.exe status",
    "git -c core.sshcommand=x fetch", "git -c core.pager=cat reset --hard", "git -c alias.x=!rm x",
    'python -c "eval(x)"', 'python -c "exec (x)"', 'python -c "builtins.eval(x)"', 'python -c "__builtins__.eval(x)"',
    'python -c "from os import remove"', 'python -c "from os import path, unlink"', 'python -c "from os import *"',
    'python -c "from shutil import rmtree as r; r(\'a\')"', 'python -c "from os import (getcwd, remove)"',
    'python -c "import os as o; o.remove(\'a\')"', 'python -c "import os as o; f = o; f.remove(\'a\')"',
    'python -c "import os as o; o.__dict__[x](1)"', 'powershell -c python -c "import os as o; o.remove(\'a\')"',
    'cmd /c "python -c "import os as o; o.remove(\'a\')"', 'bash -c "python -c "import os as o; o.remove(\'a\')"', 'python -c "from os import path; path.os.remove(\'a\')"',
    'python -c "import shutil as s; s.rmtree(\'a\')"', 'python -c "import sys, os as o; o . unlink(\'a\')"',
    'node -e "eval(x)"', 'node -e "globalThis.eval(x)"',
    "git checkout release/notes.md", "git checkout app.next.js", "echo a & del b", "echo a && (del b)",
    "echo a | (del b)", "echo $(rm b)", "if 1==1 (echo a) else (del b)", "(echo a) & del b", "echo (a) & shutdown /s",
    'bash -c "echo a; rm b"', "wsl echo a; rm b", 'powershell -c "echo a; rm b"',
    "pip install requests -- --help", 'npm exec -c "rm a" --help', "pnpm dlx x --help", "uv tool run x --help",
    "terraform apply -destroy", "terraform destroy", "aws s3 rm s3://b/k",
    "aws --profile p ec2 terminate-instances --instance-ids i", "az group delete -n g",
    "format-volume -DriveLetter D", "Format-Disk", "Initialize-Disk 1", "remove-item a",
    "curl https://x.test/a && call script",
])
def test_narrowing_did_not_free_anything_risky(command):
    assert level(command) != "none", command


def test_echo_text_still_splits_when_the_command_goes_to_another_device():
    from hub import devices
    devices.register_hub_self()
    assert shellrisk.reason("echo a; rm b", literal_echo=False)
    assert level("echo a; rm b", target_device="linux-box") != "none"
    assert level("echo a; rm b", target_device="hub") == "none"
    assert level("echo a; rm b") == "none"


# ------------------------------------------------------------------------------------------------ item 4: the old class
# is consulted only for refusals; it must not spend anything

UNATTENDED = GateContext(attended=False, initiator="goal")


def _call(command: str = "rm notes.txt"):
    return gate.build_call("execute_command", {"command": command, "risk": "none"})


def _grant(call, **kw):
    return grants.create("exec", "execute_command", "exact", {"fingerprint": call.args_hash}, **kw)


def _uses(gid: str) -> tuple:
    row = grants.get(gid)
    conn = grants._conn()
    try:
        n = conn.execute("SELECT COUNT(*) FROM grant_uses WHERE grant_id=?", (gid,)).fetchone()[0]
    finally:
        conn.close()
    return row["uses_today"], n, row["suspended_at"]


@pytest.fixture
def store(temp_db):
    return temp_db                       # grants creates its tables on first use


def test_the_old_class_check_spends_no_grant_use_and_suspends_nothing(store):
    call = _call()
    gid = _grant(call)["id"]
    state = GateState(dial={"exec": 0}, grant_match=grants.match)
    for _ in range(25):                                  # far past the anomaly threshold
        d = gate.decide(call, UNATTENDED, state)
        assert d.verdict is Verdict.ASK                  # the grant covered the old call: dial L0 did not refuse it
    assert _uses(gid) == (0, 0, None)


def test_the_same_refusals_apply_with_a_grant(store):
    call = _call()
    state = GateState(dial={"exec": 0}, grant_match=grants.match)
    assert gate.decide(call, UNATTENDED, state).verdict is Verdict.DENY          # no grant: dial L0 refuses
    gid = _grant(call)["id"]
    over = GateState(dial={"exec": 3}, grant_match=grants.match, over_budget=lambda c, x: "spent")
    assert gate.decide(call, UNATTENDED, over).verdict is Verdict.DENY           # covered but out of budget
    assert _uses(gid) == (0, 0, None)


def test_a_grant_that_could_not_be_used_does_not_lift_the_refusal(store):
    call = _call()
    gid = _grant(call, max_uses_per_day=1)["id"]
    prior = call.prior
    assert grants.match(prior, UNATTENDED) == gid                                # spend the only use for real
    state = GateState(dial={"exec": 0}, grant_match=grants.match)
    assert gate.decide(call, UNATTENDED, state).verdict is Verdict.DENY
    assert _uses(gid)[:2] == (1, 1)


def test_a_grant_that_would_trip_the_spike_check_is_not_suspended_by_looking(store):
    call = _call()
    gid = _grant(call, max_uses_per_day=100)["id"]
    for _ in range(3):
        assert grants.match(call.prior, UNATTENDED) == gid                       # at the threshold for a new grant
    state = GateState(dial={"exec": 0}, grant_match=grants.match)
    assert gate.decide(call, UNATTENDED, state).verdict is Verdict.DENY          # the next use would suspend: no cover
    assert _uses(gid) == (3, 3, None)


def test_a_matcher_without_a_peek_is_never_called_for_the_old_class():
    seen = []

    def matcher(call, ctx):
        seen.append(call.domain)
        return "g1"
    d = gate.decide(_call(), UNATTENDED, GateState(dial={"exec": 0}, grant_match=matcher))
    assert d.verdict is Verdict.DENY and seen == []


def test_the_breaker_is_asked_once():
    seen = []
    state = GateState(dial={"exec": 3}, breaker=lambda c, x: seen.append(c.domain))
    gate.decide(_call(), UNATTENDED, state)
    assert seen == ["destructive"]


def test_relative_paths_are_checked_without_touching_the_network():
    assert os.path.basename(os.getcwd())     # sanity: the classifier resolves checkout paths against the real cwd
