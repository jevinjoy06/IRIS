"""`iris-hub stop` stops a process only when it is verifiably the hub the data folder recorded: alive, started as
`-m hub`, and created when the record says. Every process here is a throwaway child started by the test."""
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import psutil
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "packaging"))

import hubctl  # noqa: E402

SLEEP = "import time\ntime.sleep(120)\n"


@pytest.fixture
def children(tmp_path):
    """Start throwaway processes; whatever is still alive afterwards is killed (only these, by handle)."""
    started = []

    def start(hub: bool):
        pkg = tmp_path / "stub" / "hub"
        pkg.mkdir(parents=True, exist_ok=True)
        (pkg / "__init__.py").write_text("", encoding="utf-8")
        (pkg / "__main__.py").write_text(SLEEP, encoding="utf-8")
        argv = [sys.executable, "-m", "hub"] if hub else [sys.executable, "-c", SLEEP]
        env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
        proc = subprocess.Popen(argv, cwd=str(tmp_path / "stub"), env=env)
        started.append(proc)
        return proc

    yield start
    for proc in started:
        if proc.poll() is None:
            proc.kill()
        proc.wait(timeout=10)


@pytest.fixture
def home(tmp_path):
    d = tmp_path / "home"
    d.mkdir()
    (d / ".env").write_text("HUB_PORT=17997\n", encoding="utf-8")  # nothing listens here
    return d


def record(home, pid, started=None, **extra):
    rec = {"pid": pid, "started": time.time() if started is None else started, **extra}
    (home / "hub.pid").write_text(json.dumps(rec), encoding="utf-8")
    return rec


def test_own_hub_is_verified_and_stopped(home, children):
    proc = children(hub=True)
    rec = record(home, proc.pid)
    assert hubctl.verify_hub_pid(rec, home) is True
    st = hubctl.status(home)
    assert (st["running"], st["pid"]) == (True, proc.pid)
    assert hubctl.stop(home) == {"running": False, "message": "stopped"}
    assert proc.wait(timeout=10) is not None
    assert not (home / "hub.pid").exists()


def test_reused_pid_is_not_killed(home, children):
    other = children(hub=False)  # after a reboot the recorded pid can belong to anything
    rec = record(home, other.pid)
    assert hubctl.verify_hub_pid(rec, home) is False
    assert hubctl.status(home)["running"] is False
    res = hubctl.stop(home)
    assert res["running"] is False
    assert other.poll() is None
    assert not (home / "hub.pid").exists()


def test_creation_time_mismatch_is_unverified(home, children):
    proc = children(hub=True)
    for off in (60, -60):
        assert hubctl.verify_hub_pid(record(home, proc.pid, time.time() + off), home) is False
    assert hubctl.verify_hub_pid(record(home, proc.pid, time.time() + 5), home) is True
    record(home, proc.pid, time.time() - 3600)
    assert hubctl.stop(home)["running"] is False
    assert proc.poll() is None


@pytest.mark.parametrize("rec", [None, [], "x", {}, {"pid": "abc"}, {"pid": -1}, {"pid": 0}])
def test_junk_records_are_never_verified(home, rec):
    assert hubctl.verify_hub_pid(rec, home) is False


@pytest.mark.parametrize("started", [None, "soon", float("nan")])
def test_a_record_without_a_usable_start_time_is_unverified(home, children, started):
    proc = children(hub=True)
    rec = {"pid": proc.pid} if started is None else {"pid": proc.pid, "started": started}
    (home / "hub.pid").write_text(json.dumps(rec), encoding="utf-8")
    assert hubctl.verify_hub_pid(rec, home) is False
    hubctl.stop(home)
    assert proc.poll() is None


def _unreadable(monkeypatch):
    def denied(pid):
        raise psutil.AccessDenied(pid)

    monkeypatch.setattr(psutil, "Process", denied)


def _no_psutil(monkeypatch):
    monkeypatch.setitem(sys.modules, "psutil", None)  # `import psutil` raises ImportError


@pytest.mark.parametrize("blind", [_unreadable, _no_psutil], ids=["access-denied", "no-psutil"])
def test_unreadable_process_is_unverified_and_left_alone(home, children, monkeypatch, blind):
    proc = children(hub=True)
    rec = record(home, proc.pid, watched=True)
    ran = []
    real_run = subprocess.run
    blind(monkeypatch)
    monkeypatch.setattr(hubctl, "_alive", lambda pid: pid == proc.pid)
    monkeypatch.setattr(hubctl.subprocess, "run", lambda *a, **k: ran.append(a) or real_run([sys.executable, "-c", ""]))
    assert hubctl.verify_hub_pid(rec, home) is False
    st = hubctl.status(home)
    assert (st["running"], st["unverified"]) == (False, True)
    res = hubctl.stop(home)
    assert res["running"] is True and "not stopped" in res["message"]
    assert not ran and proc.poll() is None
    assert (home / "hub.pid").exists()  # kept: a later run that can check it may stop it
    assert not (home / "runtime" / "watch.stop").exists()
    with pytest.raises(RuntimeError, match="second hub"):
        hubctl.start(home, popen=lambda *a, **k: pytest.fail("must not spawn"))
    with pytest.raises(RuntimeError, match="stop"):
        hubctl.rollback(home, yes=True)


def test_stale_supervised_record_still_tells_the_supervisor_to_stop(home):
    record(home, 999_999_999, watched=True)  # between two restarts the child is gone
    assert hubctl.stop(home)["message"] == "not running"
    assert (home / "runtime" / "watch.stop").exists()


def test_a_kill_that_fails_keeps_the_record(home, children, monkeypatch):
    proc = children(hub=True)
    record(home, proc.pid)
    monkeypatch.setattr(hubctl, "_kill", lambda pid: None)  # access denied, for example
    assert hubctl.stop(home, wait=0.3)["running"] is True
    assert (home / "hub.pid").exists() and proc.poll() is None


def test_start_over_a_reused_pid_starts_the_hub(home, children, monkeypatch):
    other = children(hub=False)
    record(home, other.pid)
    answers = iter([None])
    monkeypatch.setattr(hubctl, "probe", lambda *a, **k: next(answers, {"version": "1.1.0"}))
    spawned = []

    class Proc:
        pid = 999_999_998

        def poll(self):
            return None

    hubctl.start(home, wait=2, popen=lambda *a, **k: spawned.append(a) or Proc())
    assert len(spawned) == 1 and other.poll() is None
