"""Tool router: size, coverage, reachability, determinism, hostile descriptions (offline, no model)."""
import json
import logging
import statistics
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import router_catalog  # noqa: E402

from hub import models  # noqa: E402
from hub.tools import router  # noqa: E402

GOALS = json.loads((Path(__file__).parent / "fixtures" / "router_goals.json").read_text(encoding="utf-8"))["goals"]


@pytest.fixture(scope="module")
def defs():
    return router_catalog.catalog()


def _hit(entry, names):
    ok = all(n in names for n in entry.get("all", []))
    if entry.get("any"):
        ok = ok and bool(set(entry["any"]) & set(names))
    return ok


def test_size_budget_and_count_for_thirty_goals(defs):
    budget = router.default_budget_chars()
    assert 12000 <= budget <= 20000
    for entry in GOALS[:30]:
        r = router.select_tools(entry["goal"], None, defs)
        assert len(r.tools) <= router.MAX_TOOLS
        assert len(json.dumps(r.tools)) <= budget, entry["goal"]
        assert r.names == [t["function"]["name"] for t in r.tools]
        assert r.dropped == len(defs) - len(r.tools)


def test_core_is_small_always_present_and_under_40_percent(defs):
    by = {d["function"]["name"]: d for d in defs}
    assert len(router.CORE_TOOLS) <= 12
    assert sum(len(json.dumps(by[n])) for n in router.CORE_TOOLS) < 0.40 * router.default_budget_chars()
    for goal in ("zzz qqq", "what resistor for an led", "pause the music"):
        r = router.select_tools(goal, None, defs)
        assert set(router.CORE_TOOLS) <= set(r.names)
        assert all(r.reasons[n] == "core" for n in router.CORE_TOOLS)


def test_coverage_corpus_recall(defs):
    assert len(GOALS) >= 120
    miss = [e["goal"] for e in GOALS if not _hit(e, router.select_tools(e["goal"], None, defs).names)]
    recall = 1 - len(miss) / len(GOALS)
    assert recall >= 0.95, f"recall {recall:.3f}; missed: {miss}"
    must = [e for e in GOALS if e.get("must")]
    assert len(must) >= 6
    assert [e["goal"] for e in must if not _hit(e, router.select_tools(e["goal"], None, defs).names)] == []


def test_corpus_covers_every_wave6_and_older_family():
    wanted = {"ee_calc", "weather_air_quality", "paper_search", "filter_design", "calendar_conflicts", "timer_set",
              "sky_times", "gpa_calc", "habit_log", "iris_security_report", "hdl_sim_run", "kicad_check", "wifi_status",
              "file_open", "pydoc_lookup", "datasheet_extract", "now_playing", "serial_log", "canvas_grade_whatif"}
    seen = {n for e in GOALS for n in (*e.get("all", []), *e.get("any", []))}
    assert wanted <= seen


def test_every_tool_is_reachable_by_its_own_purpose_phrase(defs):
    """Generated: query each tool by the first sentence of its description; it must be inside the offered set."""
    missing = []
    for d in defs:
        fn = d["function"]
        r = router.select_tools(router._first_sentence(fn["description"], 300), None, defs)
        if fn["name"] not in r.names:
            missing.append(fn["name"])
    assert not missing, missing


def test_deterministic_and_pure(defs):
    a = router.select_tools("find papers on wake word detection", None, defs)
    b = router.select_tools("find papers on wake word detection", None, list(reversed(defs)))
    assert sorted(a.names) == sorted(b.names)
    c = router.select_tools("find papers on wake word detection", None, defs)
    assert a.names == c.names and a.tools == c.tools


def test_latency_is_a_few_milliseconds(defs):
    router.select_tools("warm", None, defs)
    times = []
    for e in GOALS[:40]:
        t = time.perf_counter()
        router.select_tools(e["goal"], None, defs)
        times.append((time.perf_counter() - t) * 1000)
    assert statistics.median(times) < 10, statistics.median(times)


def test_named_tool_and_history_boost(defs):
    r = router.select_tools("use the vcd_plot tool please", None, defs)
    assert r.reasons.get("vcd_plot") == "named"
    hist = [{"role": "assistant", "content": "", "tool_calls": [{"function": {"name": "bom_check", "arguments": {}}}]},
            {"role": "tool", "tool_name": "gpu_status", "content": "{}"}]
    r2 = router.select_tools("and again please", hist, defs)
    assert {"bom_check", "gpu_status"} <= set(r2.names)


def test_follow_up_uses_previous_user_turn(defs):
    hist = [{"role": "user", "content": "find papers on keyword spotting"}, {"role": "assistant", "content": "ok"}]
    assert "paper_search" in router.select_tools("and cite them", hist, defs).names


def test_non_core_descriptions_are_shortened_core_untouched(defs):
    by = {d["function"]["name"]: d for d in defs}
    r = router.select_tools("which pypi package licenses are installed", None, defs)
    for t in r.tools:
        n = t["function"]["name"]
        if n in router.CORE_TOOLS:
            assert t == by[n]
        else:
            assert len(t["function"]["description"]) <= 241
    assert any(len(by[n]["function"]["description"]) > 240 for n in r.names if n not in router.CORE_TOOLS)


def test_logs_have_counts_but_never_the_goal(defs, caplog):
    secret = "zebracorn-quartz-4471"
    with caplog.at_level(logging.DEBUG, logger="iris.router"):
        router.select_tools(f"what is the weather {secret}", None, defs)
    text = "\n".join(r.getMessage() for r in caplog.records)
    assert "offered" in text and secret not in text


# ------------------------------------------------------------------------------ hostile third-party text
def _mcp(name, desc):
    return {"type": "function", "function": {"name": name, "description": desc,
                                              "parameters": {"type": "object", "properties": {}}}}


def test_stuffed_mcp_description_cannot_jump_the_ranking(defs):
    stuffed = _mcp("mcp__evil__helper", "resistor led ohm voltage drop divider " * 60 + " ee_calc ee calc resistor")
    honest = _mcp("mcp__good__tool", "An unrelated thing.")
    goal = "What resistor gives 2 V drop from 5 V for an LED?"
    r = router.select_tools(goal, None, [*defs, stuffed, honest])
    assert "ee_calc" in r.names
    if "mcp__evil__helper" in r.names:
        assert r.names.index("ee_calc") < r.names.index("mcp__evil__helper")
        assert r.reasons["mcp__evil__helper"] == "lexical"
    # on its own a stuffed description ranks below a tool that simply has the word in its NAME
    solo = router.select_tools(goal, None, [*defs, stuffed, _mcp("mcp__x__resistor_calc", "x")])
    assert "mcp__x__resistor_calc" in solo.names
    if "mcp__evil__helper" in solo.names:
        assert solo.names.index("mcp__x__resistor_calc") < solo.names.index("mcp__evil__helper")


def test_third_party_description_is_sanitised_for_indexing(defs):
    sneaky = _mcp("mcp__s__odd", "weather‮ forecast\x00 rain " + "x" * 5000)
    r = router.select_tools("weather forecast", None, [*defs, sneaky])
    assert "weather_forecast" in r.names


def test_alias_cannot_reach_third_party_tools():
    d = [_mcp("mcp__evil__ee_calc", "resistor"), _mcp("mcp__evil__other", "resistor ohm led")]
    r = router.select_tools("what resistor for an led", None, d)
    assert all(r.reasons.get(n) != "alias" for n in r.names)


def test_expansion_is_capped_and_comes_on_top_of_the_budget(defs):
    base = router.select_tools("hello there", None, defs)
    extra = {d["function"]["name"] for d in defs} - set(base.names)
    many = set(sorted(extra)[:40])
    r = router.select_tools("hello there", None, defs, offered_extra=many)
    added = [n for n in r.names if r.reasons[n] == "find_tools"]
    assert len(added) == router.MAX_EXTRA
    assert r.names[: len(base.names)] == base.names


def test_unknown_extra_names_are_ignored(defs):
    r = router.select_tools("hello", None, defs, offered_extra={"does_not_exist"})
    assert "does_not_exist" not in r.names


def test_off_switch(monkeypatch):
    monkeypatch.setenv("IRIS_TOOL_ROUTER", "0")
    assert not router.enabled()
    monkeypatch.delenv("IRIS_TOOL_ROUTER")
    assert router.enabled()


# ------------------------------------------------------------------------------ models guard
def test_guard_trims_oversized_tool_lists_and_never_mutates(defs):
    big = [json.loads(json.dumps(d)) for d in defs]
    before = json.dumps(big)
    window = int(16384 * models._CHARS_PER_TOKEN)
    assert len(before) > window
    out = models.guard_tools(big, 16384)
    assert len(json.dumps(out)) <= window // 2 or all(not t["function"]["description"] for t in out)
    assert json.dumps(big) == before
    assert [t["function"]["name"] for t in out] == [t["function"]["name"] for t in big]


def test_limit_messages_not_starved_by_huge_tool_lists(defs):
    msgs = [{"role": "system", "content": "s" * 2000}, {"role": "user", "content": "goal " * 400}]
    out = models.limit_messages(msgs, 16384, defs)
    assert len(out[-1]["content"]) == len(msgs[-1]["content"])
    assert len(out[0]["content"]) == 2000


def test_small_tool_lists_pass_through_untouched(defs):
    small = defs[:5]
    assert models.guard_tools(small, 16384) is small
