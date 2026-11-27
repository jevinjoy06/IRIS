"""R2-05 A2: study-block planner (pure, fake calendars) and the plan_week / plan_week_apply tools."""
import asyncio
import json
from datetime import datetime, timedelta

import pytest

from hub import pending_confirmations
from hub.agent import risk
from hub.study import assignments, blocks
from hub.tools import assignment_tools as at
from hub.tools import registry

# Monday 2026-11-23 08:00 local
NOW = datetime(2026, 11, 23, 8, 0).timestamp()
DAY = 86400


def ts(day, hh, mm=0):
    return datetime(2026, 11, 23 + day, hh, mm).timestamp()


def asg(i, title, due, course="MATH 2414"):
    return {"id": i, "title": title, "due": due, "course": course}


def run(coro):
    return asyncio.run(coro)


def overlaps(b, intervals):
    return any(b["start"] < e and b["end"] > s for s, e in intervals)


# ------------------------------------------------------------------ effort from the ledger
def test_effort_defaults_then_follows_the_ledger():
    assert blocks.estimate_minutes("MATH", []) == blocks.DEFAULT_MINUTES
    assert blocks.estimate_minutes("MATH", [("MATH", 30)]) == blocks.DEFAULT_MINUTES        # one session is not a trend
    assert blocks.estimate_minutes("math", [("MATH", 60), ("MATH", 60), ("BIO", 600)]) == 120
    assert blocks.estimate_minutes("MATH", [("MATH", 600), ("MATH", 600)]) == 240            # capped
    assert blocks.estimate_minutes("MATH", [("MATH", 5), ("MATH", 5)]) == 45                 # floored


# ------------------------------------------------------------------ planner constraints
def test_blocks_avoid_busy_time_classes_and_quiet_hours():
    busy = [(ts(0, 9), ts(0, 12)), (ts(1, 13), ts(1, 17))]
    classes = [{"dow": 1, "start": "09:00", "end": "11:00"}]                                # Tuesday class
    res = blocks.plan_blocks([asg(1, "HW 5", ts(4, 17))], busy, NOW, quiet_hours="23:00-07:30", classes=classes)
    assert res["blocks"] and not res["unplaced"]
    class_iv = [(ts(1, 9), ts(1, 11))]
    for b in res["blocks"]:
        assert not overlaps(b, busy) and not overlaps(b, class_iv)
        assert b["end"] <= ts(4, 17) - blocks.DUE_BUFFER_MIN * 60                           # before the deadline
        start = datetime.fromtimestamp(b["start"])
        end = datetime.fromtimestamp(b["end"])
        assert start.hour >= 9 and (end.hour < 21 or (end.hour == 21 and end.minute == 0))
        assert blocks.MIN_BLOCK <= b["minutes"] <= blocks.MAX_BLOCK


def test_quiet_hours_wrapping_midnight_and_a_late_study_window():
    # quiet 20:00-07:30 leaves only 09:00-20:00; a window to 21:00 must not leak into quiet time
    res = blocks.plan_blocks([asg(1, "Essay", ts(2, 12))] * 1, [], NOW, quiet_hours="20:00-07:30")
    for b in res["blocks"]:
        assert datetime.fromtimestamp(b["end"]).hour < 20 or datetime.fromtimestamp(b["end"]).strftime("%H:%M") == "20:00"


def test_blocks_never_overlap_each_other_and_keep_a_break():
    items = [asg(1, "A", ts(2, 17)), asg(2, "B", ts(2, 17), "BIO"), asg(3, "C", ts(3, 17), "ENG")]
    res = blocks.plan_blocks(items, [], NOW)
    bs = sorted(res["blocks"], key=lambda b: b["start"])
    for x, y in zip(bs, bs[1:]):
        assert y["start"] >= x["end"] + blocks.BREAK_MIN * 60 - 1


def test_daily_cap_is_respected():
    items = [asg(i, f"T{i}", ts(5, 17), f"C{i}") for i in range(1, 6)]
    res = blocks.plan_blocks(items, [], NOW, day_cap_min=120)
    per_day = {}
    for b in res["blocks"]:
        d = datetime.fromtimestamp(b["start"]).date()
        per_day[d] = per_day.get(d, 0) + b["minutes"]
    assert per_day and max(per_day.values()) <= 120


def test_earliest_deadline_first_and_unplaceable_work_is_reported():
    soon, later = asg(1, "Soon", ts(0, 15)), asg(2, "Later", ts(3, 17))
    res = blocks.plan_blocks([later, soon], [], NOW)
    assert res["blocks"][0]["assignment_id"] == 1
    # no free time at all before the deadline -> reported, never silently dropped
    packed = [(ts(d, 0), ts(d, 23, 59)) for d in range(0, 5)]
    res2 = blocks.plan_blocks([asg(1, "Doomed", ts(2, 17))], packed, NOW)
    assert res2["blocks"] == [] and res2["unplaced"][0]["assignment_id"] == 1


def test_nothing_in_the_past_and_garbage_input_is_skipped():
    res = blocks.plan_blocks([asg(1, "X", ts(1, 12)), {"title": "no id"}, "junk", None], [], NOW + 4 * 3600)
    assert all(b["start"] >= NOW + 4 * 3600 for b in res["blocks"])


def test_planner_is_deterministic():
    items = [asg(1, "A", ts(3, 17)), asg(2, "B", ts(4, 17), "BIO")]
    assert blocks.plan_blocks(items, [], NOW) == blocks.plan_blocks(items, [], NOW)


# ------------------------------------------------------------------ tools
@pytest.fixture
def cal(monkeypatch, temp_db):
    created = []

    async def busy(t0, t1):
        return [(ts(0, 9), ts(0, 12))]

    async def create(args):
        created.append(args)
        return {"ok": True, "event": {"id": f"ev{len(created)}"}}
    monkeypatch.setattr(at, "BUSY", busy)
    monkeypatch.setattr(at, "CREATE", create)
    monkeypatch.setattr(at, "NOW", lambda: NOW)
    monkeypatch.setattr(at, "_quiet", lambda: "23:00-07:30")
    assignments.add_manual("Problem set 7", "MATH 2414", ts(3, 17), now=NOW)
    assignments.add_manual("Lab report", "PHYS 2425", ts(4, 12), now=NOW)
    return created


def make_confirmer(requests, ticked=None, approve=True):
    async def confirmer(request):
        requests.append(request)
        rid = request["request_id"]
        fut = pending_confirmations.create(rid)
        asyncio.get_running_loop().call_soon(pending_confirmations.resolve, rid, approve, None, ticked)
        return (await fut) is True
    return confirmer


def dispatch(tool, args, confirmer=None):
    return json.loads(run(registry.async_dispatch(tool, args, None, "dev1", confirmer=confirmer)))


def test_plan_week_previews_and_changes_nothing(cal):
    out = dispatch("plan_week", {})
    assert out["ok"] and out["plan_id"] and out["blocks"] and cal == []
    assert out["note"].startswith("preview only") and out["untrusted"]


def test_plan_week_without_a_calendar_makes_no_plan(cal, monkeypatch):
    async def down(t0, t1):
        raise RuntimeError("not connected")
    monkeypatch.setattr(at, "BUSY", down)
    out = dispatch("plan_week", {})
    assert out["ok"] is False and "no plan" in out["error"]


def test_plan_week_with_nothing_to_do(temp_db, monkeypatch):
    monkeypatch.setattr(at, "NOW", lambda: NOW)
    assert dispatch("plan_week", {})["plan_id"] is None


def test_apply_shows_one_batch_card_and_creates_only_ticked_blocks(cal):
    plan = dispatch("plan_week", {})
    ids = [b["id"] for b in plan["blocks"]]
    assert len(ids) >= 2
    reqs = []
    out = dispatch("plan_week_apply", {"plan_id": plan["plan_id"]}, make_confirmer(reqs, ticked=[ids[0]]))
    assert len(reqs) == 1 and reqs[0]["risk"] == "destructive"
    assert reqs[0]["preview"]["kind"] == "plan_batch" and len(reqs[0]["preview"]["rows"]) == len(ids)
    for b in plan["blocks"]:
        assert b["when"] in reqs[0]["command"]
    assert out["created"] == 1 and len(cal) == 1
    assert cal[0]["title"].startswith(blocks.TITLE_PREFIX) and "attendees" not in cal[0]
    assert out["not_ticked"] == ids[1:]


def test_apply_replay_never_duplicates_events(cal):
    plan = dispatch("plan_week", {})
    dispatch("plan_week_apply", {"plan_id": plan["plan_id"]}, make_confirmer([]))
    n = len(cal)
    again = dispatch("plan_week_apply", {"plan_id": plan["plan_id"]}, make_confirmer([]))
    assert again["ok"] is False and len(cal) == n


def test_apply_refuses_unknown_tampered_or_unapproved_plans(cal):
    assert dispatch("plan_week_apply", {"plan_id": "nope"}, make_confirmer([]))["ok"] is False
    plan = dispatch("plan_week", {})
    with blocks._conn() as c:
        c.execute("UPDATE study_plans SET plan_json=replace(plan_json, 'Problem', 'Evil') WHERE id=?", (plan["plan_id"],))
    out = dispatch("plan_week_apply", {"plan_id": plan["plan_id"]}, make_confirmer([]))
    assert out["ok"] is False and cal == []
    # the tool alone (no gate, no frozen block list) does nothing
    assert run(at.run("plan_week_apply", {"plan_id": plan["plan_id"]}))["ok"] is False and cal == []


def test_plan_changed_after_approval_is_refused(cal):
    plan = dispatch("plan_week", {})

    async def sneaky(request):
        with blocks._conn() as c:        # the plan is swapped while the card is open
            c.execute("UPDATE study_plans SET plan_hash='deadbeef' WHERE id=?", (plan["plan_id"],))
        return True
    out = dispatch("plan_week_apply", {"plan_id": plan["plan_id"]}, sneaky)
    assert out["ok"] is False and cal == []


def test_declined_apply_creates_nothing(cal):
    plan = dispatch("plan_week", {})
    assert dispatch("plan_week_apply", {"plan_id": plan["plan_id"]}, make_confirmer([], approve=False))["ok"] is False
    assert cal == []


def test_assignment_tools_list_and_update(cal):
    lst = dispatch("assignments_list", {})
    assert len(lst["assignments"]) == 2
    aid = lst["assignments"][0]["id"]
    out = dispatch("assignment_update", {"id": aid, "status": "done"}, make_confirmer([]))
    assert out["ok"] and len(dispatch("assignments_list", {})["assignments"]) == 1
    assert not at._update({"id": "x"})["ok"]


# ------------------------------------------------------------------ policy
def gate(tool, **kw):
    return risk.extra_gate(tool, {}, allow_autonomous_exec=False, **{"autonomous": False, "tainted": False, **kw})


def test_unattended_is_read_only():
    for t in ("assignments_list", "plan_week"):
        assert gate(t, autonomous=True) is None
    for t in ("assignment_update", "plan_week_apply"):
        assert gate(t, autonomous=True) and gate(t, tainted=True, taint_level="strict")
    assert risk.assess("plan_week_apply", {"plan_id": "x", "risk": "none"})[0] == "destructive"


def test_local_only_blocks_planning_and_apply(monkeypatch):
    from hub.connectors import egress
    monkeypatch.setenv("IRIS_LOCAL_ONLY", "1")
    assert egress.blocked_tool_message("plan_week") and egress.blocked_tool_message("plan_week_apply")
    assert egress.blocked_tool_message("assignments_list") is None
