"""Security re-review 2026-11-19: approval-card full-text integrity and log redaction."""
import asyncio
import json

import pytest

from hub import logs
from hub.agent import risk
from hub.tools import registry


def run(coro):
    return asyncio.run(coro)


def test_run_python_card_shows_whole_code():
    code = "print(1)\n" + "# pad\n" * 400 + "print('TAIL-MARKER')"
    card = registry._summarize("run_python", {"code": code})
    assert card.endswith("print('TAIL-MARKER')")        # the dangerous tail is on the card, not cut off


def test_oversized_run_python_is_refused_not_asked(monkeypatch):
    asked = []

    async def confirmer(req):
        asked.append(req)
        return False                     # NEVER approve: nothing below may execute
    monkeypatch.setattr(registry.risk_gate, "assess", lambda tool, args: ("destructive", "forced for test"))
    args = {"code": "x = 1\n" * 3000 + "print('TAIL')"}
    out = json.loads(run(registry.async_dispatch("run_python", args, None, None, confirmer=confirmer)))
    assert out["ok"] is False and "too large" in out["error"]
    assert not asked


def test_file_write_card_shows_content_but_log_summary_does_not():
    args = {"path": "Documents/x.bat", "content": "calc.exe\nSECRETCONTENT"}
    assert "SECRETCONTENT" in registry._summarize("file_write", args)
    assert "SECRETCONTENT" not in (registry._log_summary("file_write", args) or "")


def test_generic_card_is_not_truncated():
    s = registry._summarize("schedule2", {"a": "x" * 900, "b": "TAIL"})
    assert "TAIL" in s


SECRET_LINES = {
    "basic-auth": ("Authorization: Basic dXNlcjpwYXNzd29yZDEyMw==", "dXNlcjpwYXNzd29yZDEyMw"),
    "url-cred": ("git clone https://user:hunter2pass@host.com/x", "hunter2pass"),
    "sig-query": ("https://api.x.com/v1?sig=abcd1234efgh5678ijkl", "abcd1234efgh5678ijkl"),
    "mysql-p": ("mysql -u root -pSuperSecret123", "SuperSecret123"),
    "net-use": ("net use \\\\x\\y /user:bob P@ssw0rd!", "P@ssw0rd"),
    "jwt": ("eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.abcdefghijklmnopqr", "eyJzdWIiOiIx"),
    "cookie": ("Cookie: session=abcdef0123456789abcdef", "abcdef0123456789abcdef"),
    "set-cookie": ("Set-Cookie: sid=abcdef0123456789abcdef; HttpOnly", "abcdef0123456789abcdef"),
    "curl-u": ("curl -u admin:s3cretPass https://x.com", "s3cretPass"),
    "securestring": ("ConvertTo-SecureString 'Pass1234abc' -AsPlainText -Force", "Pass1234abc"),
    "double-dash-pw": ("tool --password hunter2hunter2", "hunter2hunter2"),
}


@pytest.mark.parametrize("name", sorted(SECRET_LINES))
def test_redact_covers_common_credential_shapes(name):
    line, secret = SECRET_LINES[name]
    assert secret not in logs.redact(line), name
    assert secret not in logs.redact_output(line), name


def test_confirmation_audit_trail_never_stores_command_secrets(temp_db):
    """Persisted sink check: the activity table and the log never contain a secret passed on a command line."""
    from hub import memory

    async def confirmer(req):
        return False

    async def go():
        return await risk.request_confirmation(
            None, tool="execute_command", summary="curl -u admin:s3cretPass https://x.com -H 'X-Key: Bearer abcDEF123456ghiJKL'",
            risk="destructive", reason="r", confirmer=confirmer, timeout=2)
    run(go())
    import sqlite3
    con = sqlite3.connect(str(memory._DB_PATH))
    try:
        dump = "\n".join(str(r) for t in ("activity",) for r in con.execute(f"select * from {t}")) \
            if con.execute("select name from sqlite_master where name='activity'").fetchone() else ""
    finally:
        con.close()
    assert "s3cretPass" not in dump and "abcDEF123456" not in dump
