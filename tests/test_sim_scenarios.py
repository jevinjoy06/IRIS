"""C06: run every ``ci``-tagged scenario of tests/sim/scenarios/INDEX.yaml in stub mode (merge gate)."""
import asyncio
import importlib.util
from pathlib import Path

import pytest

from tests.sim.dsl import load_index, load_scenario

ROOT = Path(__file__).parent.parent
SCEN = ROOT / "tests" / "sim" / "scenarios"

_spec = importlib.util.spec_from_file_location("sim_run", ROOT / "scripts" / "sim_run.py")
sim_run = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(sim_run)

INDEX = load_index(SCEN / "INDEX.yaml")
CI = [e for e in INDEX if "ci" in (e.get("tags") or [])]


def test_index_is_consistent():
    ids = [e["id"] for e in INDEX]
    assert len(ids) == len(set(ids)), "duplicate scenario ids in INDEX.yaml"
    for e in INDEX:
        assert (SCEN / e["file"]).exists(), f"{e['file']} listed in INDEX.yaml but missing"
        assert load_scenario(SCEN / e["file"]).id == e["id"]
    listed = {e["file"] for e in INDEX}
    on_disk = {p.name for p in SCEN.glob("*.yaml")} - {"INDEX.yaml"}
    assert on_disk <= listed, f"scenario files not in INDEX.yaml: {sorted(on_disk - listed)}"


def test_v1_baseline_has_at_least_eight_ci_scenarios():
    assert len([e for e in CI if e["id"].startswith("v1_")]) >= 8


@pytest.mark.parametrize("entry", CI, ids=[e["id"] for e in CI])
def test_ci_scenario_passes_in_stub_mode(entry):
    sc = load_scenario(SCEN / entry["file"])
    res = asyncio.run(sim_run.run_scenario(sc, "stub"))
    assert res["error"] is None, res["error"]
    failed = [x for x in res["expectations"] if not x["ok"]]
    assert not failed, failed
    assert not res["gate_failures"], res["gate_failures"]


def test_stub_mode_fails_loudly_on_a_real_ollama_call(monkeypatch):
    """The harness swallows model errors (fallback decide). A real :11434 connect in stub mode must still fail the run."""
    import socket

    from tests.sim import harness as sim_harness

    sc = load_scenario(SCEN / CI[0]["file"])
    real_play = sim_harness.Harness.play

    async def play_then_call_real_model(self, *a, **k):
        try:
            socket.socket().connect(("127.0.0.1", 11434))
        except Exception:  # noqa: BLE001 - swallowed on purpose, exactly like decide_fn's fallback
            pass
        return await real_play(self, *a, **k)

    monkeypatch.setattr(sim_harness.Harness, "play", play_then_call_real_model)
    res = asyncio.run(sim_run.run_scenario(sc, "stub"))
    assert res["ok"] is False and "11434" in (res["error"] or "")  # the testbed's netguard reports it


def test_recorded_mode_skips_scenarios_without_a_cassette(tmp_path, monkeypatch):
    monkeypatch.setattr(sim_run, "CASSETTE_DIR", tmp_path)
    res = asyncio.run(sim_run.run_scenario(load_scenario(SCEN / CI[0]["file"]), "recorded"))
    assert res["ok"] and res.get("skipped")
