"""`iris-hub watch`: restart with backoff, crash-loop -> safe mode. Fake popen/clock only."""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "packaging"))

import hubctl  # noqa: E402


class Harness:
    """Scripted children: each entry is (exit_code, lifetime_seconds). Fake clock."""

    def __init__(self, script):
        self.script, self.spawned, self.sleeps, self.t = list(script), [], [], 1000.0

    def popen(self, cmd, **kw):
        code, life = self.script.pop(0)
        self.spawned.append({"cmd": cmd, "env": kw.get("env", {})})
        h = self

        class Proc:
            pid = 100 + len(h.spawned)

            def wait(self, timeout=None):
                h.t += life
                return code

        return Proc()

    def sleep(self, s):
        self.sleeps.append(s)
        self.t += s

    def run(self, tmp_path, **kw):
        return hubctl.watch(tmp_path, popen=self.popen, sleep=self.sleep, now=lambda: self.t, **kw)


def test_restarts_with_growing_backoff_then_stops_on_clean_exit(tmp_path):
    h = Harness([(1, 700), (1, 5), (1, 5), (0, 5)])
    res = h.run(tmp_path)
    assert len(h.spawned) == 4
    assert h.sleeps[1] < h.sleeps[2] <= hubctl.BACKOFF_MAX_S
    assert res["restarts"] == 3


def test_three_crashes_in_ten_minutes_enter_safe_mode_with_reason(tmp_path):
    (tmp_path / "logs").mkdir()
    (tmp_path / "logs" / "hub.out.log").write_text("x\nTraceback\nValueError: boom\n", encoding="utf-8")
    h = Harness([(1, 10), (1, 10), (1, 10), (0, 5)])
    h.run(tmp_path)
    assert h.spawned[3]["env"].get("IRIS_SAFE_MODE") == "1"
    assert "IRIS_SAFE_MODE" not in h.spawned[2]["env"]
    reason = json.loads((tmp_path / "runtime" / "safe_mode.json").read_text(encoding="utf-8"))
    assert "3 crashes" in reason["reason"] and "ValueError: boom" in reason["last_error"]


def test_spread_out_crashes_do_not_trigger_safe_mode(tmp_path):
    h = Harness([(1, 700), (1, 700), (1, 700), (0, 5)])
    h.run(tmp_path)
    assert all("IRIS_SAFE_MODE" not in s["env"] for s in h.spawned)


def test_crashloop_counter_persists_in_runtime(tmp_path):
    h = Harness([(1, 10), (0, 1)])
    h.run(tmp_path)
    data = json.loads((tmp_path / "runtime" / "crashloop.json").read_text(encoding="utf-8"))
    assert len(data["exits"]) == 1


def test_stable_safe_mode_run_returns_to_normal(tmp_path):
    h = Harness([(1, 10), (1, 10), (1, 10), (1, 700), (0, 1)])
    h.run(tmp_path)
    assert h.spawned[3]["env"].get("IRIS_SAFE_MODE") == "1"
    assert "IRIS_SAFE_MODE" not in h.spawned[4]["env"]
    assert not (tmp_path / "runtime" / "safe_mode.json").exists()


def test_stop_sentinel_ends_watch(tmp_path):
    h = Harness([(1, 10), (1, 10)])
    orig = h.sleep

    def sleep(s):
        orig(s)
        (tmp_path / "runtime").mkdir(exist_ok=True)
        (tmp_path / "runtime" / "watch.stop").write_text("1", encoding="utf-8")

    h.sleep = sleep
    h.run(tmp_path)
    assert len(h.spawned) == 1


def test_max_spawns_guard(tmp_path):
    h = Harness([(1, 700)] * 10)
    res = h.run(tmp_path, max_spawns=4)
    assert len(h.spawned) == 4 and res["stopped"] == "max_spawns"


def test_apply_verified_update_records_outcome_and_always_restarts(tmp_path, monkeypatch):
    import pytest
    from hub import update_verify as uv
    calls = []
    monkeypatch.setattr(hubctl, "stop", lambda d=None, **k: calls.append("stop"))
    monkeypatch.setattr(hubctl, "start", lambda d=None, **k: calls.append("start"))
    v = uv.Verified("1.0.9", "stable", (), None, "k", "c" * 64)
    monkeypatch.setattr(uv, "prepare_update", lambda *a, **k: {"version": "1.0.9", "backup": None})
    with pytest.raises(RuntimeError):
        hubctl.apply_verified_update(v, lambda x: (_ for _ in ()).throw(RuntimeError("x")), data=tmp_path)
    assert calls == ["stop", "start"] and uv.last_result(tmp_path)["result"] == "failed"
    hubctl.apply_verified_update(v, lambda x: True, data=tmp_path)
    assert uv.last_result(tmp_path)["result"] == "applied" and uv.highest_seen(tmp_path) == "1.0.9"


def _apply_env(tmp_path, monkeypatch, start_impl):
    from hub import update_verify as uv
    calls = []
    monkeypatch.setattr(hubctl, "stop", lambda d=None, **k: calls.append("stop"))

    def fake_start(d=None, **k):
        calls.append("start")
        return start_impl()
    monkeypatch.setattr(hubctl, "start", fake_start)
    monkeypatch.setattr(uv, "prepare_update", lambda *a, **k: {"version": "1.0.9", "backup": None})
    return uv, calls, uv.Verified("1.0.9", "stable", (), None, "k", "c" * 64)


def test_apply_stop_failure_still_restarts_and_records_failed(tmp_path, monkeypatch):
    import pytest
    uv, calls, v = _apply_env(tmp_path, monkeypatch, lambda: {"message": "started"})
    monkeypatch.setattr(hubctl, "stop", lambda d=None, **k: (_ for _ in ()).throw(RuntimeError("stop broke")))
    with pytest.raises(RuntimeError, match="stop broke"):
        hubctl.apply_verified_update(v, lambda x: True, data=tmp_path)
    assert "start" in calls
    assert uv.last_result(tmp_path)["result"] == "failed" and uv.highest_seen(tmp_path) == "0.0.0"


def test_apply_start_failure_does_not_mask_installer_error(tmp_path, monkeypatch):
    import pytest

    def boom():
        raise RuntimeError("port taken")
    uv, calls, v = _apply_env(tmp_path, monkeypatch, boom)
    with pytest.raises(RuntimeError) as ei:
        hubctl.apply_verified_update(v, lambda x: (_ for _ in ()).throw(OSError("disk full")), data=tmp_path)
    msg = str(ei.value)
    assert "disk full" in msg and "port taken" in msg and "DOWN" in msg
    assert isinstance(ei.value.__cause__, OSError)
    assert uv.last_result(tmp_path)["result"] == "failed" and uv.highest_seen(tmp_path) == "0.0.0"


def test_apply_installed_but_start_failed_is_failed_and_says_hub_down(tmp_path, monkeypatch):
    import pytest

    def boom():
        raise RuntimeError("hub exited immediately")
    uv, calls, v = _apply_env(tmp_path, monkeypatch, boom)
    with pytest.raises(RuntimeError, match="DOWN"):
        hubctl.apply_verified_update(v, lambda x: True, data=tmp_path)
    assert uv.last_result(tmp_path)["result"] == "failed" and uv.highest_seen(tmp_path) == "0.0.0"


def test_apply_started_but_not_healthy_is_failed_and_floor_not_raised(tmp_path, monkeypatch):
    import pytest
    uv, calls, v = _apply_env(tmp_path, monkeypatch, lambda: {"message": "started but not healthy after 45s; see x"})
    with pytest.raises(RuntimeError, match="not healthy"):
        hubctl.apply_verified_update(v, lambda x: True, data=tmp_path)
    assert uv.last_result(tmp_path)["result"] == "failed"
    assert uv.highest_seen(tmp_path) == "0.0.0"
    assert uv._attempt(tmp_path) == ("1.0.9", "c" * 64)


def test_apply_healthy_start_records_applied(tmp_path, monkeypatch):
    uv, calls, v = _apply_env(tmp_path, monkeypatch, lambda: {"message": "started"})
    hubctl.apply_verified_update(v, lambda x: True, data=tmp_path)
    assert calls == ["stop", "start"] and uv.highest_seen(tmp_path) == "1.0.9"
