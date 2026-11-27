"""C08: tool -> domain map, dial parsing/defaults, legacy migration."""
import json

import pytest

from hub.agent import risk
from hub.autonomy import domains
from hub.tools import registry


def test_every_registered_tool_has_a_domain():
    missing = [t["function"]["name"] for t in registry.TOOL_DEFINITIONS
               if not domains.is_classified(t["function"]["name"])]
    assert not missing, f"tools with no autonomy domain: {missing}. Add them to hub/autonomy/domains.TOOL_DOMAINS"


def test_every_table_entry_names_a_real_domain():
    assert set(domains.TOOL_DOMAINS.values()) <= domains.BASE_DOMAINS


def test_read_only_tools_are_observe():
    for tool in sorted(risk.READ_ONLY_TOOLS):
        assert domains.domain_of(tool, {}) == "observe", tool


def test_unknown_tool_is_exec_and_unclassified():
    assert domains.domain_of("brand_new_tool", {}) == "exec"
    assert not domains.is_classified("brand_new_tool")


@pytest.mark.parametrize("level", ["destructive", "outbound", "spend"])
def test_risk_overrides_the_tools_domain(level):
    assert domains.domain_of("file_read", {}, level) == level
    assert domains.domain_of("notify", {}, level) == level


def test_execute_command_splits_read_only_from_mutating():
    assert domains.domain_of("execute_command", {"command": "dir"}) == "observe"
    assert domains.domain_of("execute_command", {"command": "del x.txt"}) == "exec"
    assert domains.domain_of("execute_command", {"command": "dir && del x"}) == "exec"
    assert domains.domain_of("execute_command", {}) == "exec"


def test_file_write_is_files_user_unless_provably_scratch():
    assert domains.domain_of("file_write", {"path": "notes/todo.txt"}) == "files_user"
    assert domains.domain_of("file_write", {}) == "files_user"
    assert domains.domain_of("file_write", {"path": "../escape.txt"}) == "files_user"


def test_mcp_tools_are_per_server():
    assert domains.domain_of("mcp__github__create_issue", {}) == "mcp:github"
    assert domains.domain_of("mcp____x", {}) == "exec"
    assert domains.is_classified("mcp__github__list")


def test_connector_write_prefixes_are_exec_unless_risky():
    assert domains.domain_of("gmail_send", {}) == "exec"
    assert domains.domain_of("gmail_send", {}, "outbound") == "outbound"


# --------------------------------------------------------------------------------------------- the dial
def test_defaults_match_the_design_table():
    d = {}
    assert [domains.effective_level(d, x) for x in
            ("observe", "notify", "desktop", "files_scratch", "files_user", "exec", "web", "memory", "automation")] \
        == [3, 3, 2, 3, 2, 2, 3, 2, 1]
    assert all(domains.effective_level(d, r) == 1 for r in domains.RISKY_DOMAINS)
    assert domains.effective_level(d, "mcp:github") == 2


def test_device_override_beats_domain_beats_default():
    dial = domains.parse_dial({"desktop": "L3", "desktop@laptop": "L1"})
    assert domains.effective_level(dial, "desktop", "laptop") == 1
    assert domains.effective_level(dial, "desktop", "hub") == 3
    assert domains.effective_level(dial, "desktop") == 3
    assert domains.effective_level(dial, "exec", "laptop") == 2


def test_parse_dial_accepts_json_and_ints():
    assert domains.parse_dial('{"exec":"l3","web":0}') == {"exec": 3, "web": 0}
    assert domains.parse_dial("") == {} and domains.parse_dial(None) == {}
    assert domains.dump_dial({"exec": 3, "web": 0}) == '{"exec":"L3","web":"L0"}'


@pytest.mark.parametrize("bad", ['{"destructive":"L3"}', '{"spend":3}', '{"unknown":"L1"}', '{"exec":"L4"}',
                                 '{"exec":true}', '{"exec":null}', '{"desktop@":"L1"}', '{"desktop@a b":"L1"}',
                                 '["exec"]', "not json", '{"mcp:":"L1"}', '{"mcp:bad server":"L1"}'])
def test_parse_dial_rejects_bad_input(bad):
    with pytest.raises(ValueError):
        domains.parse_dial(bad)


def test_risky_can_be_lowered_and_capped_at_l2():
    assert domains.parse_dial({"destructive": "L2", "outbound": "L0"}) == {"destructive": 2, "outbound": 0}


def test_corrupt_dial_values_fail_closed_never_upward():
    assert domains.effective_level({"exec": "garbage"}, "exec") == 1
    assert domains.effective_level({"exec": 99}, "exec") <= 3


def test_legacy_migration_raises_only_unset_domains():
    dial, changed = domains.migrate_legacy(True, "{}")
    assert changed and dial == {"exec": 3, "files_user": 3, "desktop": 3}
    dial, changed = domains.migrate_legacy(True, '{"exec":"L1"}')
    assert dial["exec"] == 1 and dial["desktop"] == 3                         # the user's choice stands
    dial, changed = domains.migrate_legacy(False, '{"exec":"L1"}')
    assert not changed and dial == {"exec": 1}


def test_migrate_legacy_setting_runs_once(temp_db):
    from hub import settings
    from hub.autonomy import gate
    settings.update({"allow_autonomous_exec": True})
    assert gate.migrate_legacy_setting() is True
    conf = settings.get_all()
    assert conf["allow_autonomous_exec"] is False
    assert json.loads(conf["autonomy_dial"]) == {"desktop": "L3", "exec": "L3", "files_user": "L3"}
    assert gate.migrate_legacy_setting() is False


# ----------------------------------------------------------------------------- R01: home domains
@pytest.mark.parametrize("tool", sorted(domains.HOME_SECURITY_TOOLS))
def test_home_security_tools(tool):
    assert domains.domain_of(tool, {}) == "home_security"
    assert domains.is_classified(tool)


@pytest.mark.parametrize("tool", ["home_new_thing", "home_", "home_siren", "home_gate_open", "home_x_y_z"])
def test_any_unknown_home_tool_is_home_security(tool):
    assert domains.domain_of(tool, {}) == "home_security"
    assert domains.domain_of(tool, {}, "outbound") == "home_security"   # the stricter domain wins over a risk level


@pytest.mark.parametrize("tool", sorted(domains.HOME_CONTROL_TOOLS))
def test_home_control_tools(tool):
    assert domains.domain_of(tool, {}) == "home_control"


def test_home_domains_are_base_domains_with_defaults_and_cap():
    assert {"home_control", "home_security"} <= domains.BASE_DOMAINS
    assert domains.effective_level({}, "home_control") == 2 and domains.effective_level({}, "home_security") == 1
    assert domains.parse_dial({"home_security": "L2"}) == {"home_security": 2}
    with pytest.raises(ValueError):
        domains.parse_dial({"home_security": "L3"})        # no dial level lets security act alone
    assert domains.parse_dial({"home_control": "L3"}) == {"home_control": 3}


def test_always_confirm_domains_are_risky_plus_home_security():
    assert domains.ALWAYS_CONFIRM_DOMAINS == domains.RISKY_DOMAINS | {"home_security", "forge"}  # forge: Tool Forge F1-d (FG-I14)
