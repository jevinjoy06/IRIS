"""LR-1: the user's request must never drop from the agent context (no models, no DB)."""
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from hub import models  # noqa: E402
from hub.agent import prompts  # noqa: E402


def _convo():
    msgs = [{"role": "system", "content": "S" * 14000}]
    for i in range(20):
        msgs.append({"role": "user", "content": f"old question {i} " + "q" * 200})
        msgs.append({"role": "assistant", "content": f"old answer {i} " + "a" * 200})
    msgs.append({"role": "user", "content": "GOAL: summarise both files"})
    for k in range(2):
        msgs.append({"role": "assistant", "content": "", "tool_calls": [{"id": str(k), "function": {"name": "file_read", "arguments": "{}"}}]})
        msgs.append({"role": "tool", "content": f"RESULT{k} " + "r" * 6000, "tool_call_id": str(k)})
    return msgs


def test_goal_survives_when_tool_results_overflow():
    tools = [{"type": "function", "function": {"name": "t", "description": "d" * 33000}}]
    out = models.limit_messages(_convo(), 16384, tools)
    assert any(m["role"] == "user" and "GOAL: summarise" in m["content"] for m in out)
    assert out[0]["role"] == "system"


def test_old_tool_results_trimmed_before_goal_or_newest_result():
    out = models.limit_messages(_convo(), 16384, [{"x": "y" * 28000}])
    goal = next(m for m in out if m["content"].startswith("GOAL"))
    assert goal["content"] == "GOAL: summarise both files"
    newest = [m for m in out if m["role"] == "tool"][-1]
    assert newest["content"].startswith("RESULT1")
    assert len(newest["content"]) > 1500


def test_goal_pinned_under_huge_budget_pressure():
    msgs = [{"role": "system", "content": "S" * 30000},
            {"role": "user", "content": "do the thing"},
            {"role": "assistant", "content": "", "tool_calls": [{"id": "1", "function": {"name": "a", "arguments": "{}"}}]},
            {"role": "tool", "content": "t" * 15000, "tool_call_id": "1"}]
    out = models.limit_messages(msgs, 8192, [{"x": "y" * 20000}])
    assert any(m["role"] == "user" and m["content"] == "do the thing" for m in out)


def test_agent_prompt_is_compact(monkeypatch):
    # The environment block quotes the host's OS release, home and temp paths (longer on a CI runner than on a dev PC),
    # so pin it to a representative one: this test budgets the prompt TEXT, not the machine it runs on.
    bs = chr(92)
    monkeypatch.setattr(prompts, "_environment", lambda compact=False: chr(10).join([
        "## Hub environment",
        "- OS: Windows 11; shell for execute_command on the hub: cmd.exe",
        f"- Home folder: C:{bs}Users{bs}owner (file_* paths are relative to it)",
        f"- Temp dir (scratch space for throwaway files): C:{bs}Users{bs}owner{bs}AppData{bs}Local{bs}Temp (file_* path: 'AppData/Local/Temp')",
    ]))
    assert len(prompts.agent_system_prompt()) <= 9000


def test_bounded_values_elide_the_middle_and_stay_on_one_line():
    assert prompts._bounded("short") == "short"
    out = prompts._bounded("a" * 200, 20)
    assert len(out) == 20 and "..." in out and out.startswith("a") and out.endswith("a")
    assert "\n" not in prompts._bounded("x\ny\r\nz" * 30, 25)


@pytest.mark.parametrize("name", ["u" * 300, "ü中\U0001f600" * 120])
def test_full_real_prompt_stays_in_budget_in_a_hostile_environment(monkeypatch, tmp_path, name):
    """A very long user name / home / temp path / OS release (and non-ASCII) must never push the REAL prompt over 9000."""
    import platform
    import tempfile

    from hub.tools import file_system

    home = tmp_path / name
    monkeypatch.setattr(file_system, "_ALLOWED_ROOT", home)
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(home / "AppData" / "Local" / "Temp" / name))
    monkeypatch.setattr(platform, "system", lambda: name)
    monkeypatch.setattr(platform, "release", lambda: name)
    env = prompts._environment()
    assert len(env) <= prompts._ENV_BLOCK_MAX and "\n\n" not in env
    assert len(prompts.agent_system_prompt()) <= 9000


@pytest.mark.skipif(sys.platform != "win32", reason="measures the longer Windows prompt")
def test_ordinary_windows_host_keeps_full_environment_block(monkeypatch, temp_db):
    """The fit must not depend on whose machine runs the suite: pin a long but ordinary Windows host (server release,
    11-letter user name, long time-zone name, search key set) and keep some headroom under the budget."""
    import platform
    import tempfile

    from hub.tools import file_system

    bs = chr(92)
    home = bs.join(["C:", "Users", "runneradmin"])
    monkeypatch.setattr(file_system, "_ALLOWED_ROOT", Path(home))
    monkeypatch.setattr(tempfile, "gettempdir", lambda: bs.join([home, "AppData", "Local", "Temp"]))
    monkeypatch.setattr(platform, "system", lambda: "Windows")
    monkeypatch.setattr(platform, "release", lambda: "2025Server")
    monkeypatch.setattr(prompts, "_clock", lambda: "Current local time: Wednesday 2026-11-25 00:23 Central European "
                                                   "Summer Time (night). Mention it only if asked.")
    monkeypatch.setenv("TAVILY_API_KEY", "x")
    text = prompts.agent_system_prompt()
    assert "- Home folder:" in text
    assert len(text) <= prompts.AGENT_PROMPT_BUDGET - 40, len(text)


def test_human_voice_prompt_keeps_full_environment_block_in_both_tavily_states(monkeypatch):
    """V-02: the softer CLARIFY / persona wording must not push the agent prompt into the compact fallback."""
    from hub.agent import prompts as _p
    from hub import persona as _persona
    for tavily in (None, "x"):
        if tavily:
            monkeypatch.setenv("TAVILY_API_KEY", tavily)
        else:
            monkeypatch.delenv("TAVILY_API_KEY", raising=False)
        text = _p.agent_system_prompt()
        assert len(text) <= 9000, len(text)
        assert "- Home folder:" in text
    # learned humour / verbosity compile by exact-string replacement: the lines must still be present
    assert _persona.persona._REPLY_HUMOR_LINE in _p.PERSONA
    assert _persona.persona._AGENT_HUMOR_FRAGMENT in _p.PERSONA_AGENT
