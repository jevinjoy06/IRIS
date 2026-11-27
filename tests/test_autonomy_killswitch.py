"""C07: kill switch (setting + env), callbacks, CLI, settings schema for the v2 keys."""
import asyncio
import json

import pytest

from hub import events, settings
from hub.autonomy import audit, cli, killswitch, runtime


@pytest.fixture(autouse=True)
def _db(temp_db, monkeypatch):
    monkeypatch.delenv("IRIS_AUTONOMY", raising=False)
    killswitch._pause_cbs.clear()
    killswitch._resume_cbs.clear()
    yield
    killswitch._pause_cbs.clear()
    killswitch._resume_cbs.clear()


def test_default_not_paused():
    assert killswitch.is_paused() is False
    assert killswitch.status() == {"paused": False, "by_setting": False, "by_env": False}


def test_pause_resume_roundtrip_audits_and_publishes():
    sub = events.subscribe(["autonomy"])
    try:
        st = killswitch.pause("user", "going to bed", source="test")
        assert st["paused"] and killswitch.is_paused()
        topic, payload = sub.queue.get_nowait()
        assert topic == "autonomy" and payload["paused"] is True
        st = killswitch.resume("user", source="test")
        assert not st["paused"] and not killswitch.is_paused()
    finally:
        events.unsubscribe(sub)
    actions = [r["action"] for r in reversed(audit.recent(5))]
    assert actions == ["autonomy_pause", "autonomy_resume"]
    assert audit.verify().ok


@pytest.mark.parametrize("val", ["0", "false", "OFF", "no"])
def test_env_pauses_and_resume_cannot_override(monkeypatch, val):
    monkeypatch.setenv("IRIS_AUTONOMY", val)
    assert killswitch.is_paused()
    st = killswitch.resume("user")
    assert st["paused"] and st["by_env"] and not st["by_setting"]


def test_env_one_does_not_pause(monkeypatch):
    monkeypatch.setenv("IRIS_AUTONOMY", "1")
    assert not killswitch.is_paused()


def test_unreadable_setting_fails_closed(monkeypatch):
    def boom(_key):
        raise RuntimeError("db gone")
    monkeypatch.setattr(settings, "get", boom)
    assert killswitch.is_paused() is True


def test_callbacks_fire_once_per_edge_and_failures_are_isolated():
    calls = []
    killswitch.on_pause(lambda: (_ for _ in ()).throw(RuntimeError("bad cb")))
    killswitch.on_pause(lambda: calls.append("pause"))
    killswitch.on_resume(lambda: calls.append("resume"))
    killswitch.pause()
    killswitch.pause()          # already paused: no second edge
    killswitch.resume()
    killswitch.resume()
    assert calls == ["pause", "resume"]


@pytest.mark.asyncio
async def test_async_callback_is_scheduled():
    hit = asyncio.Event()

    async def cb():
        hit.set()
    killswitch.on_pause(cb)
    killswitch.pause()
    await asyncio.wait_for(hit.wait(), 1)


def test_guard_raises_only_when_paused():
    killswitch.guard()
    killswitch.pause()
    with pytest.raises(killswitch.AutonomyPaused):
        killswitch.guard()


@pytest.mark.asyncio
async def test_component_refuses_autonomous_runs_but_not_user_accepted_ones():
    rt = runtime.build_runtime()
    ran = []

    async def fake_run(goal, **kw):
        ran.append((goal, kw))
    rt.proactive.engine._run_task = fake_run
    killswitch.COMPONENT["start"](rt)
    eng = rt.proactive.engine
    await eng._run_task("tidy", autonomous=True, source="proactive")
    assert ran and ran[-1][0] == "tidy"
    killswitch.pause()
    with pytest.raises(killswitch.AutonomyPaused):
        await eng._run_task("tidy again", autonomous=True, source="proactive")
    await eng._run_task("user accepted", autonomous=False, source="proactive")   # a human said yes: not autonomy
    assert [g for g, _ in ran] == ["tidy", "user accepted"]
    assert any(r["action"] == "act_blocked" and r["decision"] == "DENY" for r in audit.recent(5))
    killswitch.COMPONENT["stop"](rt)
    assert eng._run_task is fake_run


def test_cli_pause_resume_status_and_audit_verify(capsys):
    assert cli.main(["status"]) == 0
    assert json.loads(capsys.readouterr().out)["paused"] is False
    assert cli.main(["pause", "--reason", "test"]) == 0
    assert json.loads(capsys.readouterr().out)["paused"] is True
    assert settings.get("autonomy_paused") is True
    assert cli.main(["audit", "verify"]) == 0
    assert json.loads(capsys.readouterr().out)["ok"] is True
    assert cli.main(["resume"]) == 0
    assert settings.get("autonomy_paused") is False
    assert cli.main(["audit", "tail", "-n", "5"]) == 0
    assert "autonomy_resume" in capsys.readouterr().out


def test_cli_verify_reports_tampering(capsys):
    seq = audit.record("iris", "x")
    audit.record("iris", "y")
    conn = __import__("hub.memory", fromlist=["x"])._connect()
    conn.execute("UPDATE audit_log SET action = 'forged' WHERE seq = ?", (seq,))
    conn.commit()
    conn.close()
    assert cli.main(["audit", "verify"]) == 1
    assert json.loads(capsys.readouterr().out)["bad_seq"] == seq


def test_cli_usage_error_is_exit_2(capsys):
    assert cli.main(["bogus"]) == 2


def test_cli_resume_notes_env_override(monkeypatch, capsys):
    monkeypatch.setenv("IRIS_AUTONOMY", "0")
    assert cli.main(["resume"]) == 0
    assert "IRIS_AUTONOMY=0" in capsys.readouterr().err


# ------------------------------------------------------------------------------------- v2 settings keys
def test_v2_settings_defaults_and_validation():
    conf = settings.get_all()
    assert conf["autonomy_paused"] is False and conf["autonomy_dial"] == "{}"
    assert conf["bg_episodes_per_day"] == 40 and conf["bg_gpu_s_per_day"] == 1800
    assert conf["persona_humor"] == 1 and conf["persona_verbosity"] == "normal"
    assert "briefing_morning" not in conf and conf["briefing_evening"] == "21:00"
    for bad in ({"persona_humor": 4}, {"persona_humor": True}, {"persona_verbosity": "loud"},
                {"briefing_evening": "7:30am"}, {"briefing_evening": "24:00"}, {"selfeval_sample_pct": 101},
                {"autonomy_dial": "[]"}, {"autonomy_dial": "{"}, {"autonomy_dial": '{"nope":"L1"}'},
                {"autonomy_dial": '{"destructive":"L3"}'}, {"autonomy_dial": '{"exec":"L9"}'},
                {"file_watch_dirs": "{}"}, {"bg_episodes_per_day": -1}):
        with pytest.raises(ValueError):
            settings.update(bad)
    settings.update({"autonomy_dial": '{"exec":"L3","desktop@laptop":"L1","mcp:github":"L2"}', "persona_humor": 3,
                     "briefing_evening": "20:00", "file_watch_dirs": '["C:/work"]'})
    assert settings.get("persona_humor") == 3


def test_v2_safety_settings_are_admin_only():
    for key in ("autonomy_paused", "autonomy_dial", "bg_episodes_per_day", "bg_gpu_s_per_day",
                "trigger_fires_per_day", "file_watch_dirs", "eval_corpus_consent"):
        assert key in settings.admin_keys({key: 1})
    assert not settings.admin_keys({"persona_humor": 2})
