"""Study tools: owner-review steps always ask; egress classes; nothing taints-free that stores data."""
import pytest

from hub.agent import risk
from hub.connectors import egress


@pytest.mark.parametrize("tool,args", [
    ("course_save_syllabus", {"course": "2414"}),
    ("course_dates_to_calendar", {"course": "2414"}),
    ("cards_approve", {"ids": [1], "action": "approve"}),
])
def test_review_steps_always_ask(tool, args):
    kind, reason = risk.assess(tool, args)
    assert kind != "none" and reason


@pytest.mark.parametrize("tool", ["course_info", "study_report", "cards_review"])
def test_reads_are_free_even_when_tainted(tool):
    assert risk.extra_gate(tool, {}, autonomous=False, tainted=True, allow_autonomous_exec=False) is None


@pytest.mark.parametrize("tool", ["cards_import", "cards_draft", "course_add_syllabus", "study_start", "quiz_start"])
def test_writers_ask_when_tainted_or_autonomous(tool):
    assert risk.extra_gate(tool, {}, autonomous=False, tainted=True, allow_autonomous_exec=False)
    assert risk.extra_gate(tool, {}, autonomous=True, tainted=False, allow_autonomous_exec=False)


def test_egress_only_calendar_tool_is_cloud():
    assert egress.BUILTIN_EGRESS["course_dates_to_calendar"] == "cloud"
    for t in ("course_info", "study_start", "cards_draft", "quiz_step"):
        assert egress.BUILTIN_EGRESS[t] == "local"
