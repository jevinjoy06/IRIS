from hub.tools import remote_exec


def test_agent_result_is_whitelisted_and_bounded():
    big = "A" * (remote_exec.MAX_RESULT_FIELD_CHARS + 5000)
    out = remote_exec.sanitize_agent_result({"ok": 1, "stdout": big, "evil": "x", "untrusted": False,
                                             "returncode": {"a": 1}, "type": "exec_result"})
    assert set(out) <= set(remote_exec._RESULT_KEYS)
    assert out["ok"] is False and len(out["stdout"]) == remote_exec.MAX_RESULT_FIELD_CHARS
    assert isinstance(out["returncode"], str)


def test_malformed_result():
    assert remote_exec.sanitize_agent_result("x")["ok"] is False
