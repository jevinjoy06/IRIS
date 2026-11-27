"""Fail-closed policy: auto only for explicitly listed reads; a forgotten tool asks."""
from hub.agent import risk
from hub.connectors.google import policy, tools


def test_each_tool_is_in_exactly_one_set():
    names = tools.TOOL_NAMES
    assert names == policy.READ_ONLY | policy.WRITE_TOOLS
    assert not (policy.READ_ONLY & policy.WRITE_TOOLS)
    assert set(policy.STATIC_ASSESS) == policy.WRITE_TOOLS == set(policy.SUMMARIZE)


def test_auto_only_for_listed_reads():
    for n in tools.TOOL_NAMES:
        assert policy.risk_for(n) == ("auto" if n in policy.READ_ONLY else "ask")
    assert policy.risk_for("gmail_brand_new_tool") == "ask"          # a forgotten tool asks
    assert policy.risk_for("") == "ask"


def test_unlisted_google_style_tool_is_gated_by_the_risk_module():
    for lvl in ("strict", "low"):
        assert risk.extra_gate("gmail_brand_new_tool", {}, autonomous=False, tainted=True,
                               allow_autonomous_exec=False, taint_level=lvl)
    assert risk.policy_class("gmail_brand_new_tool") is None        # the registry test would flag it
