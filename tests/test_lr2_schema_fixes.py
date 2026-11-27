"""Schema fixes from the logic review: unknown-argument rejection, honest execute_command shell text,
scratch dir hint. Pure functions; no models, no DB, no tools executed."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from hub.agent import prompts  # noqa: E402
from hub.tools import registry  # noqa: E402


def test_unknown_argument_is_rejected_with_suggestion():
    _args, err = registry.validate_args("file_read", {"filepath": "a.txt", "path": "a.txt"})
    assert err and "filepath" in err and "file_read" in err
    _args, err = registry.validate_args("file_read", {"pth": "a.txt"})
    assert err and "path" in err           # suggestion / list of valid arguments


def test_known_and_control_arguments_still_pass():
    out, err = registry.validate_args("file_read", {"path": "a.txt"})
    assert err is None and out == {"path": "a.txt"}
    _o, err = registry.validate_args("execute_command", {"command": "dir", "risk": "none", "timeout": 5,
                                                        "target_device": "laptop"})
    assert err is None


def test_unregistered_tools_unaffected():
    _o, err = registry.validate_args("mcp__x__thing", {"anything": 1})
    assert err is None


def test_every_tool_accepts_target_device():
    for d in registry.TOOL_DEFINITIONS:
        name = d["function"]["name"]
        req = {k: "x" for k in (d["function"]["parameters"].get("required") or [])}
        _o, err = registry.validate_args(name, {**req, "target_device": "laptop"})
        assert not err or "target_device" not in err, name


def test_execute_command_description_is_truthful_about_the_shell():
    desc = next(d["function"]["description"] for d in registry.TOOL_DEFINITIONS
                if d["function"]["name"] == "execute_command")
    assert "PowerShell on Windows" not in desc
    assert "cmd" in desc.lower() and "powershell -NoProfile" in desc


def test_environment_block_has_scratch_hint():
    env = prompts._environment()
    assert "Temp dir" in env and "scratch" in env.lower()
