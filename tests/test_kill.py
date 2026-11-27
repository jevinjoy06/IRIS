"""`python -m hub kill`: pauses autonomy + proactive + connectors, leaves the hub running, resumes exactly."""
import json
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

from hub import kill, settings
from hub.autonomy import audit, killswitch

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture(autouse=True)
def _db(temp_db, monkeypatch):
    monkeypatch.delenv("IRIS_AUTONOMY", raising=False)
    killswitch._pause_cbs.clear()
    killswitch._resume_cbs.clear()
    yield
    p = kill.state_path()
    if p.exists():
        p.unlink()


def test_kill_pauses_all_three_and_resume_restores():
    st = kill.kill("test")
    assert st["killed"] and st["autonomy"]["paused"]
    assert settings.get("proactive_enabled") is False and settings.get("connectors_enabled") is False
    assert [r["action"] for r in audit.recent(1)] == ["autonomy_pause"]
    st = kill.resume()
    assert not st["killed"] and not st["autonomy"]["paused"]
    assert settings.get("proactive_enabled") is True and settings.get("connectors_enabled") is True


def test_resume_restores_what_the_owner_already_had_off():
    settings.update({"proactive_enabled": False, "autonomy_paused": True})
    kill.kill()
    kill.kill()                       # idempotent: the ORIGINAL state is kept
    kill.resume()
    assert settings.get("proactive_enabled") is False      # was off before: stays off
    assert settings.get("autonomy_paused") is True
    assert settings.get("connectors_enabled") is True


def test_resume_without_kill_is_a_no_op():
    assert kill.resume() is None


def test_kill_state_is_private_to_this_test_database(temp_db):
    # kill_state.json lives beside the database: a database directly in the shared temp dir let parallel workers
    # read and delete each other's kill state.
    assert kill.state_path().parent == temp_db.parent
    assert temp_db.parent.resolve() != Path(tempfile.gettempdir()).resolve()


def test_main_exit_codes(capsys):
    assert kill.main(["--resume"]) == 1
    assert kill.main(["--reason", "t"]) == 0
    assert kill.main(["--status"]) == 0
    out = capsys.readouterr().out
    assert '"killed": true' in out
    assert kill.main(["--resume"]) == 0
    assert kill.main(["--status", "--resume"]) == 2


def test_does_not_touch_the_hub_process_or_start_anything():
    src = Path(kill.__file__).read_text(encoding="utf-8")
    for banned in ("subprocess", "os.kill", "taskkill", "terminate"):
        assert banned not in src


def test_entrypoints_exist():
    r = subprocess.run([sys.executable, str(ROOT / "scripts" / "kill_switch.py"), "--bogus"], capture_output=True, text=True)
    assert r.returncode == 2
    assert "kill" in (ROOT / "hub" / "__main__.py").read_text(encoding="utf-8")
    json.dumps(kill.status.__doc__ or "")
