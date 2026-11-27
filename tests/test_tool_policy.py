"""Every registered tool must be consciously classified; risk behavior of the new tools;
capability summary; generated docs/TOOLS.md stays in sync."""
import subprocess
import sys
from pathlib import Path

import pytest

from hub import capabilities
from hub.agent import risk
from hub.tools import registry

ROOT = Path(__file__).resolve().parent.parent
HOSTS = frozenset({"github.com", "example.com"})


def _names():
    return [t["function"]["name"] for t in registry.TOOL_DEFINITIONS]


def test_every_registered_tool_is_classified():
    missing = [n for n in _names() if risk.policy_class(n) is None]
    assert not missing, (f"tools with no risk-policy entry: {missing}. Add each to READ_ONLY_TOOLS, "
                         "TAINT_POLICY, ACTION_TOOLS or GATED_BY_DESIGN in hub/agent/risk.py")


def test_tool_names_are_unique():
    assert len(_names()) == len(set(_names()))


def test_unclassified_tool_is_gated_everywhere():
    for level in ("low", "strict"):
        assert risk.extra_gate("brand_new_tool", {}, autonomous=False, tainted=True, allow_autonomous_exec=False,
                               taint_level=level) is not None
    assert risk.extra_gate("brand_new_tool", {}, autonomous=True, tainted=False, allow_autonomous_exec=False)


def gate(tool, args, taint=None, autonomous=False):
    return risk.extra_gate(tool, args, autonomous=autonomous, tainted=taint is not None,
                           allow_autonomous_exec=False, taint_level=taint or "strict", context_hosts=HOSTS)


# ------------------------------------------------------------------ normal (untainted) behavior
@pytest.mark.parametrize("tool,args", [
    ("media_control", {"action": "play_pause"}),
    ("volume", {"action": "up"}),
    ("volume", {"action": "mute"}),
    ("volume", {"action": "set", "level": 100}),     # user asked for it; only taint limits jumps
    ("window_action", {"title": "x", "action": "minimize"}),
    ("open_url", {"url": "https://github.com/x"}),
    ("web_browse", {"url": "https://anything.example"}),
    ("github", {"action": "prs", "repo": "a/b"}),
])
def test_untainted_runs_without_asking(tool, args):
    assert risk.assess(tool, args)[0] == "none"
    assert gate(tool, args) is None


@pytest.mark.parametrize("tool,args", [
    ("lock_screen", {}),
    ("window_action", {"title": "x", "action": "close"}),
    ("window_action", {"title": "x", "action": " CLOSE "}),
])
def test_lock_and_close_always_ask(tool, args):
    level, reason = risk.assess(tool, args)
    assert level == "destructive" and reason


def test_open_url_unknown_host_asks_even_untainted():
    assert gate("open_url", {"url": "https://evil.example/"}) is not None
    assert gate("open_url", {"url": "https://github.com/"}) is None
    assert gate("open_url", {"url": "http://github.com/"}) is not None      # plain http is not auto
    assert gate("open_url", {"url": "https://github.com/?q=" + "a" * 50}) is not None   # data-carrying query


# ------------------------------------------------------------------ low taint (web/file content in context)
@pytest.mark.parametrize("tool,args,free", [
    ("media_control", {"action": "next"}, True),
    ("volume", {"action": "up"}, True),
    ("volume", {"action": "up", "steps": 5}, True),
    ("volume", {"action": "up", "steps": 10}, False),
    ("volume", {"action": "set", "level": 60}, True),
    ("volume", {"action": "set", "level": 95}, False),
    ("volume", {"action": "set", "level": 10**9}, False),
    ("volume", {"action": "set", "level": "loud"}, False),
    ("volume", {"action": "mute"}, True),
    ("window_action", {"title": "x", "action": "minimize"}, True),
    ("window_action", {"title": "x", "action": "close"}, False),
    ("open_url", {"url": "https://github.com/"}, True),
    ("open_url", {"url": "https://evil.example/"}, False),
    ("open_url", {"url": "javascript:alert(1)"}, False),
    ("open_url", {"url": "https://github.com/?d=secret"}, False),
    ("web_browse", {"url": "https://example.com/"}, True),         # bare https host already in context
    ("web_browse", {"url": "https://example.com/docs"}, False),    # a model-chosen path is a covert channel (H1)
    ("web_browse", {"url": "https://evil.example/?data=secret"}, False),
    ("web_screenshot", {"url": "https://evil.example/"}, False),
    ("lock_screen", {}, False),
    ("github", {"action": "prs"}, True),
])
def test_low_taint(tool, args, free):
    assert (gate(tool, args, "low") is None) is free


# ------------------------------------------------------------------ strict taint (email / calendar / github / unknown)
@pytest.mark.parametrize("tool,args,free", [
    ("github", {"action": "issues", "repo": "a/b"}, True),     # read-only listing, repo regex-validated
    ("media_control", {"action": "next"}, False),
    ("volume", {"action": "mute"}, False),
    ("open_url", {"url": "https://github.com/"}, False),
    ("web_browse", {"url": "https://example.com/"}, False),
    ("window_action", {"title": "x", "action": "minimize"}, False),
    ("lock_screen", {}, False),
])
def test_strict_taint(tool, args, free):
    assert (gate(tool, args, "strict") is None) is free


@pytest.mark.parametrize("tool,args", [
    ("media_control", {"action": "next"}), ("volume", {"action": "up"}), ("open_url", {"url": "https://github.com/"}),
    ("web_browse", {"url": "https://github.com/"}), ("lock_screen", {}),
])
def test_autonomous_asks_for_all_new_actions(tool, args):
    assert gate(tool, args, autonomous=True) is not None


def test_github_results_are_strict_and_web_results_low():
    from hub.agent import runner
    assert runner._untrusted_source("github", {"untrusted_source": "private"}) == "private"
    assert runner._untrusted_source("web_browse", {"untrusted_source": "web"}) == "web"


def test_tool_timeout_includes_confirmation_wait_for_gated_calls():
    base = registry.tool_timeout("media_control", {"action": "next"}, 30)
    assert registry.tool_timeout("lock_screen", {}, 30) >= base + registry.CONFIRMATION_TIMEOUT_SECONDS


# ------------------------------------------------------------------ capability summary
def _summary(names):
    return capabilities.capabilities_summary(set(names), False)


def test_summary_mentions_new_capabilities_when_registered():
    text = _summary(_names())
    for needle in ("music playback and volume", "open links in the browser", "JavaScript-heavy web pages",
                   "GitHub pull requests"):
        assert needle in text


def test_summary_omits_them_when_absent(monkeypatch):
    # the summary also lists whatever connector accounts the process-wide registry has (state other tests, or a CI
    # runner's earlier tests, may have left behind): this test is about the TOOL-derived phrases only
    from hub.connectors.registry import registry as _connectors
    from hub.mcp.manager import manager as _mcp
    monkeypatch.setattr(_connectors, "summary_lines", lambda: [])
    monkeypatch.setattr(_mcp, "summary_lines", lambda: [])
    text = _summary(["file_read"])
    assert "GitHub" not in text and "volume" not in text and "lock the screen" not in text


# ------------------------------------------------------------------ docs
def test_runs_where_map_covers_every_tool():
    sys.path.insert(0, str(ROOT / "scripts"))
    import tools_doc
    unknown = [r["name"] for r in tools_doc.rows() if "?" in (r["runs"], r["taint_policy"])]
    assert not unknown, f"add {unknown} to scripts/tools_doc.py RUNS_ON and the policy tables"


def test_tools_md_is_current():
    r = subprocess.run([sys.executable, str(ROOT / "scripts" / "tools_doc.py"), "--check"],
                       capture_output=True, text=True, cwd=ROOT)
    assert r.returncode == 0, r.stdout + r.stderr


# ------------------------------------------------------------------ timer_cancel under LOW taint (minor-fixes 1)
def test_timer_cancel_free_under_low_taint_single_timer():
    assert gate("timer_cancel", {}, "low") is None
    assert gate("timer_cancel", {"id": "t1"}, "low") is None
    assert gate("timer_list", {}, "low") is None


def test_timer_cancel_still_gated_where_it_should_be():
    assert gate("timer_cancel", {"all": True}, "low") is not None       # mass cancel asks
    assert gate("timer_cancel", {}, "strict") is not None                # email/calendar taint unchanged
    assert gate("timer_cancel", {}, autonomous=True) is not None         # autonomy unchanged


@pytest.mark.parametrize("tool,args", [
    ("alarm_cancel", {}), ("alarm_set", {}), ("file_delete", {"path": "C:/x"}), ("file_move", {}),
    ("process_stop", {}), ("power_action", {}), ("memory_forget", {}), ("memory_write", {}),
    ("clipboard_write", {}), ("lock_screen", {}), ("watch_remove", {"action": "delete"}),
])
def test_other_destructive_tools_stay_gated_under_low_taint(tool, args):
    assert gate(tool, args, "low") is not None
