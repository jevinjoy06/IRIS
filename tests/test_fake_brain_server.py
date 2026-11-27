"""The standalone fake Ollama: protocol shape, determinism, loopback/11434 safety."""
import json
import sys
import urllib.request
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
import fake_ollama_server as fos  # noqa: E402


@pytest.fixture
def srv():
    s = fos.serve(0, seed=42)
    yield s
    s.shutdown()
    s.server_close()


def call(srv, path, body=None):
    url = f"http://127.0.0.1:{srv.server_address[1]}{path}"
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=10) as r:
        return r.read().decode()


def test_native_endpoints(srv):
    assert json.loads(call(srv, "/api/tags"))["models"][0]["name"] == "fake-model"
    assert json.loads(call(srv, "/api/ps"))["models"]
    assert json.loads(call(srv, "/v1/models"))["data"][0]["id"] == "fake-model"
    out = json.loads(call(srv, "/api/generate", {"prompt": "hi"}))
    assert out["done"] and "hi" in out["response"]


def test_chat_plain_is_deterministic_per_seed(srv):
    body = {"messages": [{"role": "user", "content": "hello"}]}
    a = json.loads(call(srv, "/v1/chat/completions", body))["choices"][0]["message"]["content"]
    b = json.loads(call(srv, "/v1/chat/completions", body))["choices"][0]["message"]["content"]
    assert a == b and "hello" in a
    assert fos.decide(1, body["messages"]) != fos.decide(2, body["messages"])


def test_chat_stream_sse(srv):
    raw = call(srv, "/v1/chat/completions", {"stream": True, "messages": [{"role": "user", "content": "one two"}]})
    events = [ln[6:] for ln in raw.splitlines() if ln.startswith("data: ")]
    assert events[-1] == "[DONE]"
    text = "".join(json.loads(e)["choices"][0]["delta"].get("content") or "" for e in events[:-1])
    assert "one two" in text
    assert json.loads(events[-2])["choices"][0]["finish_reason"] == "stop"


def test_scripted_tool_turn_then_final_text(srv):
    tools = [{"type": "function", "function": {"name": "create_reminder", "parameters": {}}}]
    msgs = [{"role": "user", "content": 'tool:create_reminder {"text": "x"}'}]
    first = json.loads(call(srv, "/v1/chat/completions", {"messages": msgs, "tools": tools}))["choices"][0]
    assert first["finish_reason"] == "tool_calls"
    tc = first["message"]["tool_calls"][0]
    assert tc["function"]["name"] == "create_reminder" and json.loads(tc["function"]["arguments"]) == {"text": "x"}
    msgs += [first["message"], {"role": "tool", "tool_call_id": tc["id"], "content": "ok"}]
    second = json.loads(call(srv, "/v1/chat/completions", {"messages": msgs, "tools": tools}))["choices"][0]
    assert second["message"]["content"] == "done"


def test_streamed_tool_call(srv):
    tools = [{"type": "function", "function": {"name": "t", "parameters": {}}}]
    raw = call(srv, "/v1/chat/completions", {"stream": True, "tools": tools, "messages": [{"role": "user", "content": "tool:t"}]})
    deltas = [json.loads(ln[6:])["choices"][0]["delta"] for ln in raw.splitlines() if ln.startswith("data: {")]
    assert any("tool_calls" in d for d in deltas)


def test_refuses_real_ollama_port_and_binds_loopback_only(srv):
    with pytest.raises(ValueError):
        fos.serve(11434)
    assert fos.main(["--port", "11434"]) == 2
    assert srv.server_address[0] == "127.0.0.1"
