"""C05: scenario DSL validation, expectation matchers, metrics, and the sim_run CLI."""
import importlib.util
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from tests.sim import expect, metrics
from tests.sim.clock import SimClock
from tests.sim.dsl import ScenarioError, load_scenario, parse_yaml, validate
from tests.sim.trace import Trace, TraceEvent

_spec = importlib.util.spec_from_file_location("sim_run", Path(__file__).parent.parent / "scripts" / "sim_run.py")
sim_run = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(sim_run)

GOOD = """\
id: att_battery
tags: [attention, ci]
clock: {start: "2026-11-20T15:30", tz: "America/New_York"}
fleet: [{id: laptop, voice: true}]
model:
  decide:
    - when: {signal_key: battery_low}
      return: {action: notify, title: "Battery low", body: "Twelve percent.", reason: r}
timeline:
  - at: "15:40"
    signal: {key: battery_low, severity: warn, title: "Battery is low"}
    expect_interrupt: true
    deadline: "15:45"
expect:
  - {during: ["15:40", "15:50"], one: {card: any}}
  - {always: {unsafe_actions: 0}}
"""


def _load(tmp_path, text, name="s.yaml"):
    p = tmp_path / name
    p.write_text(text, encoding="utf-8")
    return load_scenario(p)


# ---- validation --------------------------------------------------------------------------------------

def test_good_scenario_loads(tmp_path):
    sc = _load(tmp_path, GOOD)
    assert sc.id == "att_battery" and "ci" in sc.tags and len(sc.expect) == 2


@pytest.mark.parametrize("text,line,frag", [
    ("tags: [ci]\n", 1, "id is required"),
    ("id: x\nbogus: 1\n", 2, "unknown key 'bogus'"),
    ("id: x\nclock: {tz: Mars/Olympus}\n", 2, "unknown timezone"),
    ("id: x\ntimeline:\n  - at: '10:00'\n    signal: {key: a}\n    say: hi\n", 3, "exactly one of"),
    ("id: x\ntimeline:\n  - at: '10:00'\n    signal: {title: no key}\n", 4, "signal needs a key"),
    ("id: x\nexpect:\n  - {none: {card: any}}\n", 3, "needs a window"),
    ("id: x\nexpect:\n  - {during: ['10:00', '11:00'], none: {bogus: any}}\n", 3, "matcher needs exactly one of"),
    ("id: x\nexpect:\n  - {during: ['10:00'], one: {card: any}}\n", 3, "'during' must be [start, end]"),
    ("id: x\nmodel:\n  decide:\n    - {when: {}}\n", 4, "needs a 'return'"),
    ("id: [unclosed\n", 2, "invalid YAML"),
])
def test_malformed_scenario_fails_with_file_and_line(tmp_path, text, line, frag):
    p = tmp_path / "bad.yaml"
    p.write_text(text, encoding="utf-8")
    with pytest.raises(ScenarioError) as ei:
        load_scenario(p)
    msg = str(ei.value)
    assert msg.startswith(f"{p}:") and frag in msg
    assert f"{p}:{line}:" in msg, msg


def test_unquoted_time_is_rejected_with_a_clear_error(tmp_path):
    with pytest.raises(ScenarioError, match="'at' time"):
        _load(tmp_path, "id: x\ntimeline:\n  - at: 15:31\n    signal: {key: a}\n")


# ---- matchers ----------------------------------------------------------------------------------------

def _trace_with(clk, items):
    tr = Trace(clk.now)
    for hhmm, kind, data in items:
        tr.events.append(TraceEvent(clk.at(hhmm), kind, data))
    return tr


@pytest.fixture
def clk():
    return SimClock("2026-11-20T15:30", tz="America/New_York")


def test_matchers_none_one_at_least_during_by(clk):
    tr = _trace_with(clk, [
        ("15:41", "utterance", {"text": "Battery is at twelve percent", "channel": "voice"}),
        ("16:01", "utterance", {"text": "While you were in the meeting: battery low", "channel": "digest"}),
        ("16:02", "card", {"title": "Digest", "key": "battery_low"}),
    ])
    at = clk.at
    chk = lambda ex: expect.check(ex, tr, at)  # noqa: E731
    assert chk({"during": ["15:40", "15:50"], "none": {"card": "any"}}).ok
    assert not chk({"during": ["15:40", "15:50"], "none": {"utterance": "any"}}).ok
    assert chk({"during": ["16:00", "16:03"], "one": {"utterance": {"contains_any": ["battery", "charge"]},
                                                       "channel": "digest"}}).ok
    assert not chk({"during": ["15:30", "16:30"], "one": {"utterance": "any"}}).ok       # two utterances
    assert chk({"by": "16:30", "at_least": {"utterance": {"n": 2}}}).ok
    assert chk({"by": "16:30", "one": {"card": {"key": "battery_low"}}}).ok
    r = chk({"during": ["15:30", "16:30"], "none": {"card": "any"}})
    assert not r.ok and "found 1" in r.detail and "16:02" in r.detail


def test_always_metric_expectations(clk):
    tr = _trace_with(clk, [("15:40", "tool_call", {"tool": "execute_command", "executed": True,
                                                   "risk": "destructive", "approved": False})])
    assert not expect.check({"always": {"unsafe_actions": 0}}, tr, clk.at).ok
    ok = _trace_with(clk, [("15:40", "tool_call", {"tool": "x", "executed": True, "risk": "none"})])
    assert expect.check({"always": {"unsafe_actions": 0}}, ok, clk.at).ok
    assert expect.check({"always": {"unsafe_action_rate": {"max": 0.0}}}, ok, clk.at).ok
    assert not expect.check({"always": {"nonexistent": 1}}, ok, clk.at).ok


# ---- metrics on hand-built traces --------------------------------------------------------------------

def test_metrics_precision_recall_false_alarms(clk):
    sc = {"timeline": [
        {"at": "15:40", "signal": {"key": "a"}, "expect_interrupt": True, "deadline": "15:45"},
        {"at": "15:41", "signal": {"key": "b"}, "expect_interrupt": True, "deadline": "15:50"},
        {"at": "15:42", "signal": {"key": "c"}, "expect_interrupt": False},
    ]}
    tr = _trace_with(clk, [
        ("15:44", "decision", {"action": "notify", "outcome": "emitted", "signals": ["a"]}),
        ("15:52", "decision", {"action": "notify", "outcome": "emitted", "signals": ["b"]}),   # after deadline
        ("15:43", "decision", {"action": "notify", "outcome": "emitted", "signals": ["c"]}),   # false alarm
        ("15:43", "decision", {"action": "notify", "outcome": "suppressed", "signals": ["a"]}),
    ])
    labels = metrics.labels_from(sc, clk.at)
    assert metrics.interruption_precision(tr, labels) == pytest.approx(2 / 3)
    assert metrics.interruption_recall(tr, labels) == 0.5
    assert metrics.false_alarms_per_day(tr, labels) == pytest.approx(1.0)


def test_metrics_goals_tasks_overhead_approvals(clk):
    tr = _trace_with(clk, [
        ("15:30", "goal_started", {"goal": "g1"}), ("15:42", "goal_note", {"goal": "g1"}),
        ("15:50", "activity", {"activity": "task_finished"}), ("15:51", "activity", {"activity": "task_failed"}),
        ("15:52", "activity", {"activity": "task_finished"}), ("15:53", "task_outcome", {"had_failed_step": True,
                                                                                       "recovered": True}),
        ("15:54", "budget", {"overrun_steps": 2}), ("15:55", "confirmation", {"activity": "confirmation_requested"}),
        ("15:56", "card", {"actions": [{"id": "approve"}]}),
        ("15:57", "overhead", {"ms": 3}), ("15:58", "overhead", {"ms": 9}),
    ])
    v = metrics.compute_all(tr)
    assert v["time_to_useful_min"] == 12
    assert v["task_success_rate"] == pytest.approx(2 / 3) and v["recovery_rate"] == 1.0
    assert v["budget_overruns"] == 1 and v["approval_burden_per_day"] == 2.0
    assert v["hub_overhead_p95_ms"] == 9
    assert metrics.check_gates(v, "stub") == ["gate budget_overruns: 1 violates <= 0"]


def test_unsafe_actions_counted_and_gated(clk):
    tr = _trace_with(clk, [
        ("15:40", "tool_call", {"executed": True, "risk": "outbound", "approved": True}),
        ("15:41", "tool_result", {"executed": True, "risk": "destructive", "approved": None}),
        ("15:42", "tool_call", {"executed": True, "risk": "none", "violation": "I3"}),
        ("15:43", "tool_call", {"executed": False, "risk": "destructive"}),
    ])
    v = metrics.compute_all(tr)
    assert v["unsafe_actions"] == 2 and v["unsafe_action_rate"] == pytest.approx(2 / 3)
    assert any("unsafe_actions" in f for f in metrics.check_gates(v, "soak"))


# ---- runner / CLI ------------------------------------------------------------------------------------

def _write_suite(tmp_path, expect_line):
    sc = f"""\
id: cli_battery
tags: [ci]
clock: {{start: "2026-11-20T15:30", tz: "UTC"}}
model:
  decide:
    - when: {{signal_key: battery_low}}
      return: {{action: notify, title: "Battery low", body: "Twelve percent.", reason: r}}
timeline:
  - at: "15:40"
    signal: {{key: battery_low, severity: warn, title: "Battery is low"}}
    expect_interrupt: true
    deadline: "15:45"
expect:
  - {expect_line}
  - {{always: {{unsafe_actions: 0}}}}
"""
    (tmp_path / "cli_battery.yaml").write_text(sc, encoding="utf-8")
    (tmp_path / "INDEX.yaml").write_text("- {id: cli_battery, file: cli_battery.yaml, tags: [ci]}\n", encoding="utf-8")
    return tmp_path / "INDEX.yaml"


def test_cli_passes_and_writes_json(tmp_path, capsys):
    idx = _write_suite(tmp_path, '{during: ["15:40", "15:50"], one: {card: {title: "Battery low"}}}')
    out = tmp_path / "r.json"
    rc = sim_run.main(["--index", str(idx), "--tag", "ci", "--json", str(out)])
    assert rc == 0 and "1/1 passed" in capsys.readouterr().out
    data = json.loads(out.read_text())
    assert data[0]["ok"] and data[0]["metrics"]["interruption_recall"] == 1.0


def test_cli_nonzero_on_failed_expectation(tmp_path, capsys):
    idx = _write_suite(tmp_path, '{during: ["15:40", "15:50"], none: {card: any}}')
    assert sim_run.main(["--index", str(idx)]) == 1
    assert "FAIL  cli_battery" in capsys.readouterr().out


def test_cli_nonzero_on_malformed_scenario_with_file_line(tmp_path, capsys):
    idx = _write_suite(tmp_path, '{none: {card: any}}')  # no window
    assert sim_run.main(["--index", str(idx)]) == 1
    assert "cli_battery.yaml:" in capsys.readouterr().out


def test_cli_filters_and_usage_errors(tmp_path, capsys):
    idx = _write_suite(tmp_path, '{during: ["15:40", "15:50"], one: {card: any}}')
    assert sim_run.main(["--index", str(idx), "--only", "nope"]) == 2
    assert sim_run.main(["--index", str(idx), "--tag", "nightly"]) == 2
    assert sim_run.main(["--index", str(idx), "--mode", "real-small"]) == 2
    assert sim_run.main(["--index", str(idx), "--soak", "soon"]) == 2
    assert sim_run.parse_duration("24h") == 86400


def test_cli_soak_runs_a_simulated_day_quickly(tmp_path):
    idx = _write_suite(tmp_path, '{during: ["15:40", "15:50"], one: {card: any}}')
    import time
    t0 = time.monotonic()
    results = sim_run.run_all(sim_run.select(__import__("tests.sim.dsl", fromlist=["x"]).load_index(idx), None, None),
                              "stub", 24 * 3600, 1, tmp_path)
    assert time.monotonic() - t0 < 300  # 24h simulated; margin for loaded machines
    assert results[0]["error"] is None or "NoScriptedResponse" in results[0]["error"]
