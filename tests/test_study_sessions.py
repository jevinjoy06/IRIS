"""NF-03 T1: study sessions, ledger and the study tools. Temp DB, fake hooks, no clock, no device."""
import asyncio
from datetime import datetime

import pytest

from hub.study import courses, sessions
from hub.tools import study_tools

T0 = datetime(2026, 11, 18, 10, 0).timestamp()   # a Wednesday


@pytest.fixture(autouse=True)
def _db(temp_db):
    yield


def run(coro):
    return asyncio.run(coro)


def test_start_stop_records_actual_minutes():
    r = sessions.start("linear algebra", 45, now=T0)
    assert r["ok"] and r["ends_at"] == T0 + 45 * 60
    assert sessions.focus_until() == T0 + 45 * 60
    s = sessions.stop("did ch 3", now=T0 + 30 * 60)
    assert s["minutes"] == 30 and s["reflection"] == "did ch 3"
    assert sessions.focus_until() is None and sessions.active() is None


@pytest.mark.parametrize("bad", [0, -5, 99999, "abc", None, True, float("nan")])
def test_bad_minutes_rejected(bad):
    assert not sessions.start("x", bad, now=T0)["ok"]


def test_one_session_at_a_time_and_stop_without_session():
    assert sessions.start("a", 10, now=T0)["ok"]
    assert not sessions.start("b", 10, now=T0)["ok"]
    sessions.stop(now=T0 + 600)
    assert not sessions.stop(now=T0 + 700)["ok"]
    assert not sessions.start("", 10, now=T0)["ok"]


def test_extend():
    sessions.start("a", 10, now=T0)
    assert sessions.extend(5)["minutes"] == 15
    assert not sessions.extend(10**6)["ok"]
    sessions.stop(now=T0)
    assert not sessions.extend(5)["ok"]


def test_weekly_totals_per_course_and_week_boundary():
    sessions.start("math", 60, now=T0)
    sessions.stop(now=T0 + 3600)
    sessions.start("math", 30, now=T0 + 7200)
    sessions.stop(now=T0 + 7200 + 1800)
    sessions.start("physics", 20, now=T0 + 86400)
    sessions.stop(now=T0 + 86400 + 1200)
    last_week = T0 - 7 * 86400
    sessions.start("math", 50, now=last_week)
    sessions.stop(now=last_week + 3000)
    w = sessions.weekly_totals(T0 + 3 * 86400)
    assert w["minutes_by_course"] == {"math": 90, "physics": 20} and w["total_minutes"] == 110
    assert sessions.weekly_totals(T0, weeks_back=1)["minutes_by_course"] == {"math": 50}


class Hooks:
    def __init__(self):
        self.calls = []

    async def dnd(self, on, device):
        self.calls.append(("dnd", on, device))
        return True

    def ring(self, label, minutes, device):
        self.calls.append(("ring", label, minutes, device))
        return 7

    def cancel(self, alarm_id):
        self.calls.append(("cancel", alarm_id))

    def resume(self, course, text):
        self.calls.append(("resume", course, text))
        return True


@pytest.fixture
def hooks(monkeypatch):
    h = Hooks()
    monkeypatch.setattr(study_tools, "HOOKS", study_tools.Hooks(dnd=h.dnd, ring=h.ring, cancel=h.cancel,
                                                                resume=h.resume))
    return h


def test_tool_start_sets_dnd_and_alarm_and_stop_undoes_and_writes_resume(hooks):
    courses.add_course("MATH 2414", "Calculus II")
    r = run(study_tools.run("study_start", {"course": "2414", "minutes": 45}, "laptop"))
    assert r["ok"] and r["course"] == "MATH 2414"
    assert ("dnd", True, "laptop") in hooks.calls and ("ring", "Study block over: MATH 2414", 45, "laptop") in hooks.calls
    r = run(study_tools.run("study_stop", {"reflection": "finished series; stuck on ratio test"}, "laptop"))
    assert r["ok"] and ("dnd", False, "laptop") in hooks.calls and ("cancel", 7) in hooks.calls
    assert hooks.calls[-1][0] == "resume" and "ratio test" in hooks.calls[-1][2]
    rep = run(study_tools.run("study_report", {}, None))
    assert rep["ok"] and "MATH 2414" in rep["minutes_by_course"]


def test_tool_start_failure_of_dnd_is_a_warning_not_an_error(hooks):
    async def broken(on, device):
        raise RuntimeError("no device")
    study_tools.HOOKS.dnd = broken
    r = run(study_tools.run("study_start", {"course": "history", "minutes": 20}, "laptop"))
    assert r["ok"] and r["warnings"]


def test_tool_unknown_and_bad_args(hooks):
    assert not run(study_tools.run("study_nope", {}, None))["ok"]
    assert not run(study_tools.run("study_start", {"minutes": 10}, None))["ok"]
    assert not run(study_tools.run("study_start", "junk", None))["ok"]
