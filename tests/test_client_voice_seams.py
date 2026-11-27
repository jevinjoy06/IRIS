"""Laptop agent -> voice pipeline seams (idle-time report, earcon player). Fakes only; no audio device."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "clients" / "laptop"))
import agent  # noqa: E402
import context_sensor  # noqa: E402


def test_last_input_age_reports_idle_seconds(monkeypatch):
    monkeypatch.setattr(context_sensor, "_win_idle_seconds", lambda: 42)
    assert agent.last_input_age_s() == 42.0


def test_last_input_age_never_raises(monkeypatch):
    def boom():
        raise OSError("no user32")
    monkeypatch.setattr(context_sensor, "_win_idle_seconds", boom)
    assert agent.last_input_age_s() == agent.UNKNOWN_INPUT_AGE_S


def test_wire_voice_seams_sets_provider_and_player_without_overriding():
    cfg = agent.wire_voice_seams({}, player="P")
    assert cfg["last_input_age_provider"] is agent.last_input_age_s and cfg["earcon_player"] == "P"
    mine = lambda: 1.0  # noqa: E731
    cfg2 = agent.wire_voice_seams({"last_input_age_provider": mine, "earcon_player": "X"}, player="P")
    assert cfg2["last_input_age_provider"] is mine and cfg2["earcon_player"] == "X"


def test_earcons_disabled_gets_no_player():
    assert "earcon_player" not in agent.wire_voice_seams({"earcons": False}, player="P")


def test_pipeline_claim_uses_the_wired_provider(monkeypatch):
    from voice.pipeline import Pipeline
    monkeypatch.setattr(context_sensor, "_win_idle_seconds", lambda: 7)
    p = Pipeline(agent.wire_voice_seams({"device_id": "laptop"}, player=lambda s, r: None))
    import numpy as np
    claim = p._build_claim(0.9, np.zeros(1280, dtype=np.float32))
    assert claim["last_input_age_s"] == 7.0
