"""Security round 4 (B3): secret denylist must cover credential stores of common tools."""
import pytest
from hub.agent.shellclass import is_read_only, secret_reason
from tests._platform import winp

U = r"C:\Users\a"
CASES = [
    rf"type {U}\.claude\.credentials.json", rf"type {U}\.claude.json", rf"type {U}\.git\config",
    rf"type {U}\AppData\Roaming\GitHub CLI\hosts.yml", rf"type {U}\.config\gh\hosts.yml",
    rf"type {U}\.npmrc", rf"type {U}\.pypirc", rf"dir {U}\.aws", rf"dir {U}\.ssh", rf"type {U}\.docker\config.json",
    rf"type {U}\.cargo\credentials.toml", rf"type {U}\.terraform.d\credentials.tfrc.json",
    rf"type {U}\AppData\Roaming\Code\User\globalStorage\state.vscdb",
    rf"type {U}\AppData\Local\Google\Chrome\User Data\Default\Login Data",
    rf"type {U}\AppData\Roaming\Mozilla\Firefox\Profiles\x.default\cookies.sqlite",
    rf"TYPE {U}\.CLAUDE\.CREDENTIALS.JSON", f"type {U}/.claude/.credentials.json", rf"type {U}\.git\\config",
    "type .git/config", r"type .\.git\config", "gc ~/.claude/.credentials.json",
]


@pytest.mark.parametrize("cmd", CASES)
def test_secret_paths_not_read_only(cmd):
    assert is_read_only(cmd) is False, cmd
    assert secret_reason(cmd), cmd


@pytest.mark.parametrize("cmd", [winp(c) for c in [r"dir C:\Users\a\Documents", r"type C:\proj\README.md", "dir", r"type notes.txt"]])
def test_plain_reads_still_read_only(cmd):
    assert is_read_only(cmd) is True, cmd
