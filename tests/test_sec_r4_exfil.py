"""Security round 4 (H1, M1): prompt-injection exfiltration and confirmation binding."""
import asyncio
import secrets
from pathlib import Path

import pytest

from hub import pending_confirmations
from hub.agent import risk
from hub.tools import file_system


# ---- H1 --------------------------------------------------------------------------------------
HOSTS = frozenset({"h.tld", "www.nws.gov"})


def _gate(tool, url, **extra):
    return risk.extra_gate(tool, {"url": url, **extra}, autonomous=False, tainted=True,
                           allow_autonomous_exec=False, taint_level="low", context_hosts=HOSTS)


def test_exfil_replay_2000_chunks_all_need_confirmation():
    for _ in range(2000):
        a, b = secrets.token_urlsafe(6)[:8], secrets.token_urlsafe(6)[:8]
        for tool in ("web_fetch", "web_browse", "web_screenshot", "open_url"):
            assert _gate(tool, f"https://h.tld/{a}/{b}") is not None, (tool, a, b)
        assert risk.extra_gate("http_request", {"url": f"https://h.tld/{a}"}, autonomous=False, tainted=True,
                               allow_autonomous_exec=False, taint_level="low", context_hosts=HOSTS) is not None


def test_plain_slugs_on_seen_hosts_also_ask_under_taint():
    assert _gate("web_fetch", "https://h.tld/Ab3dE9fG/Hk2mP4qR") is not None
    assert _gate("web_fetch", "https://h.tld/forecast/boston") is not None


def test_bare_host_on_seen_host_stays_free_under_taint():
    assert _gate("web_fetch", "https://h.tld/") is None
    assert _gate("web_fetch", "https://www.nws.gov") is None
    assert _gate("web_fetch", "https://evil.example/") is not None


@pytest.mark.parametrize("rel", [
    "clients/laptop/config.json", "voice/config.json", "clients/hub-dashboard/config.json", "hub/.env",
    "hub/.env.local", "hub/secrets/google.json", "hub/secrets.json", "secrets.json", "x/secrets.yaml", ".git/config",
    ".git/credentials", ".claude/.credentials.json", ".claude.json", ".config/gh/hosts.yml",
    "AppData/Local/Google/Chrome/User Data/Default/Login Data", "AppData/Roaming/Mozilla/Firefox/Profiles/a/logins.json",
    "AppData/Roaming/Code/User/globalStorage/state.vscdb", ".docker/config.json", ".terraform.d/credentials.tfrc.json",
    ".cargo/credentials.toml", "hub/oauth_secret", "hub/.oauth_secret", "iris.db", "hub_token",
    "config.json.bak-20261119-111631", "hub/config.json",
])
def test_protected_files(rel):
    assert file_system.is_protected(Path("C:/Users/a") / rel), rel


@pytest.mark.parametrize("rel", ["notes/todo.txt", "projects/readme.md", "src/config.py", "docs/secrets-policy.md"])
def test_ordinary_files_not_protected(rel):
    assert not file_system.is_protected(Path("C:/Users/a") / rel), rel


# ---- M1 --------------------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_confirmation_cannot_be_approved_from_another_session():
    fut = pending_confirmations.create("rid-1", owner="sess-A")
    assert pending_confirmations.resolve("rid-1", True, by="sess-B") is False
    assert not fut.done()
    assert pending_confirmations.resolve("rid-1", True, by="sess-A") is True
    assert fut.result() is True


@pytest.mark.asyncio
async def test_unbound_confirmations_keep_working():
    fut = pending_confirmations.create("rid-2")
    assert pending_confirmations.resolve("rid-2", True) is True and fut.result() is True
    fut = pending_confirmations.create("rid-3", owner="sess-A")
    assert pending_confirmations.resolve("rid-3", False) is True      # internal callers (no `by`) still resolve


def test_owner_key_uses_conversation_session():
    from hub import conversation

    class W: ...
    w = W()
    conv = conversation.Conversation("sess-X", "owner")
    conversation._by_ws[w] = conv
    try:
        assert pending_confirmations.owner_key(w) == "sess-X"
        assert pending_confirmations.owner_key(conversation.Fan(conv)) == "sess-X"
    finally:
        conversation._by_ws.pop(w, None)
    assert pending_confirmations.owner_key(W()).startswith("ws:")


def test_server_binds_confirm_response_to_the_socket_session():
    src = (Path(__file__).resolve().parents[1] / "hub" / "server.py").read_text(encoding="utf-8")
    assert "by=pending_confirmations.owner_key(ws)" in src


@pytest.mark.asyncio
async def test_ws_confirmer_binds_to_requesting_session():
    from hub import conversation

    conv = conversation.Conversation("sess-A", "owner")
    fan = conversation.Fan(conv)
    sent = []

    class Sock:
        async def send_json(self, m):
            sent.append(m)
    conv.sockets[Sock()] = "d"
    confirm = risk.ws_confirmer(fan)
    task = asyncio.create_task(confirm({"request_id": "rid-9"}))
    await asyncio.sleep(0.05)
    assert pending_confirmations.resolve("rid-9", True, by="sess-B") is False
    assert pending_confirmations.resolve("rid-9", True, by="sess-A") is True
    assert await task is True


def test_exact_urls_from_search_or_user_stay_free_under_taint():
    hosts = HOSTS | {risk.known_url_key("https://h.tld/forecast/boston")}
    ok = risk.extra_gate("web_fetch", {"url": "https://h.tld/forecast/boston"}, autonomous=False, tainted=True,
                         allow_autonomous_exec=False, taint_level="low", context_hosts=hosts)
    assert ok is None
    other = risk.extra_gate("web_fetch", {"url": "https://h.tld/forecast/boston/Ab3dE9fG"}, autonomous=False,
                            tainted=True, allow_autonomous_exec=False, taint_level="low", context_hosts=hosts)
    assert other is not None
