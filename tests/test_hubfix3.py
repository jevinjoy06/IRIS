"""BUG-13 (warm race), BUG-14 (fallback mid-task), BUG-15 (look device id), BUG-17 (reason dedupe)."""
import asyncio
import json

import httpx
import pytest

from hub import events, models


@pytest.fixture(autouse=True)
def _reset(temp_db, monkeypatch):
    events.reset_for_tests()
    models._ps_cache = None
    models._warm_gate = None
    models._last_served.clear()
    monkeypatch.setenv("IRIS_MODEL_BACKOFF_S", "0")
    monkeypatch.setenv("IRIS_RESIDENCY_ROUTING", "1")
    monkeypatch.setattr(models, "load_roles", lambda: {
        "fast": ["small", "mid"], "agent": ["big", "mid"], "code": [], "vision": ["eyes"]})
    yield
    models._ps_cache = None
    models._warm_gate = None
    events.reset_for_tests()


def _fake_ollama(monkeypatch, state: dict):
    """Mock Ollama: loading a model (generate/chat) evicts the others, like a 16 GB
    card. Records load order."""
    loads: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/ps":
            return httpx.Response(200, json={"models": [
                {"name": n, "context_length": c} for n, c in state["resident"].items()]})
        body = json.loads(request.content)
        if body["model"] not in state["resident"]:
            loads.append(body["model"])
        state["resident"] = {body["model"]: body.get("options", {}).get("num_ctx", 0)}
        if request.url.path == "/api/chat":
            return httpx.Response(200, json={"message": {"content": "ok"}, "done": True})
        return httpx.Response(200, json={})

    transport = httpx.MockTransport(handler)
    monkeypatch.setattr(models, "_client",
                        lambda t: httpx.AsyncClient(transport=transport, base_url="http://x"))
    return loads


@pytest.mark.asyncio
async def test_low_stakes_call_during_warm_waits_and_does_not_evict_agent(monkeypatch):
    state = {"resident": {}}
    loads = _fake_ollama(monkeypatch, state)
    fast_done = asyncio.Event()
    orig_warm = models._warm

    async def slow_warm(roles, status, seen):
        await orig_warm(roles[:1], status, seen)   # fast only
        fast_done.set()
        await asyncio.sleep(0.2)                    # agent still "loading"
        return await orig_warm(roles[1:], status, seen)

    monkeypatch.setattr(models, "_warm", slow_warm)
    warm_task = asyncio.create_task(models.warm())
    await fast_done.wait()
    # 'small' is resident now; without the gate this call would use it and evict 'big'.
    res = await models.chat("fast", [{"role": "user", "content": "hi"}])
    await warm_task
    assert loads == ["small", "big"], loads
    assert list(state["resident"]) == ["big"]
    assert res.served_by == "big" and res.routed


@pytest.mark.asyncio
async def test_warm_releases_gate_even_when_it_fails(monkeypatch):
    async def boom(*a, **k):
        raise RuntimeError("x")

    monkeypatch.setattr(models, "_warm", boom)
    with pytest.raises(RuntimeError):
        await models.warm()
    assert models._warm_gate.is_set()


@pytest.mark.asyncio
async def test_routing_switch_off_does_not_wait_for_warm(monkeypatch):
    monkeypatch.setenv("IRIS_RESIDENCY_ROUTING", "0")
    models._warm_gate = asyncio.Event()  # warm "in progress", never finishes
    _fake_ollama(monkeypatch, {"resident": {}})
    res = await asyncio.wait_for(models.chat("fast", [{"role": "user", "content": "hi"}]), 2)
    assert res.served_by == "small"


# ------------------------------------------------------------------ BUG-17

def test_merge_reasons_dedupes_preserving_order():
    from hub.agent import risk
    r = risk.UNTRUSTED_REASON
    assert risk.merge_reasons(r, r) == r
    assert risk.merge_reasons(f"{r}; flagged by IRIS as destructive", r.upper() + " ") == \
        f"{r}; flagged by IRIS as destructive"
    assert risk.merge_reasons("a  b", None, "A B; c", "") == "a b; c"


@pytest.mark.asyncio
async def test_with_reason_does_not_repeat_the_taint_phrase():
    from hub.agent import risk
    seen = []

    async def base(req):
        seen.append(req["reason"])
        return True

    conf = risk.with_reason(base, risk.UNTRUSTED_REASON)
    await conf({"reason": f"{risk.UNTRUSTED_REASON}; flagged by IRIS as outbound"})
    await conf({"reason": ""})
    assert seen[0].count(risk.UNTRUSTED_REASON) == 1
    assert seen[0].startswith(risk.UNTRUSTED_REASON) and seen[0].endswith("outbound")
    assert seen[1] == risk.UNTRUSTED_REASON


# ------------------------------------------------------------------ BUG-15

@pytest.fixture
def hub_devices(monkeypatch):
    from hub import devices
    devices.reset_for_tests()
    monkeypatch.setattr(devices.socket, "gethostname", lambda: "Hub_Box2")
    devices.register_hub_self()
    yield devices
    devices.reset_for_tests()


@pytest.mark.asyncio
@pytest.mark.parametrize("ref", ["Hub_Box2", "HUB_BOX2", "hub_box2", "hub", " HUB "])
async def test_look_accepts_hub_ref_any_case(hub_devices, monkeypatch, ref):
    from hub.tools import look
    monkeypatch.setattr(look.models, "has", lambda role: True)
    monkeypatch.setattr(look, "_grab_png_b64", lambda: "AAAA")

    async def fake_chat(role, messages, **kw):
        return models.ChatResult(model="eyes", content="a desktop")

    monkeypatch.setattr(look.models, "chat", fake_chat)
    res = await look.look(device=ref)
    assert res.get("ok") is True, res


@pytest.mark.asyncio
async def test_look_accepts_upper_case_client_entry_on_hub_machine(hub_devices, monkeypatch):
    """A local client registers COMPUTERNAME ('HUB_BOX2'): resolve_device returns
    that non-hub entry. look must still treat it as the hub machine."""
    from unittest.mock import MagicMock
    from hub.tools import look
    hub_devices.register_chat("HUB_BOX2", "laptop", MagicMock())
    assert not hub_devices.is_hub_device("HUB_BOX2")   # exec gate stays strict
    monkeypatch.setattr(look.models, "has", lambda role: True)
    monkeypatch.setattr(look, "_grab_png_b64", lambda: "AAAA")

    async def fake_chat(role, messages, **kw):
        return models.ChatResult(model="eyes", content="a desktop")

    monkeypatch.setattr(look.models, "chat", fake_chat)
    assert (await look.look(device="HUB_BOX2")).get("ok") is True


@pytest.mark.asyncio
async def test_look_other_device_gets_clear_message(hub_devices, monkeypatch):
    from unittest.mock import MagicMock
    from hub.tools import look
    hub_devices.register_chat("phone-1", "Phone", MagicMock())
    monkeypatch.setattr(look.models, "has", lambda role: True)
    res = await look.look(device="Phone")
    assert res["ok"] is False and "hub's screen" in res["error"] and "Phone" in res["error"]


# ------------------------------------------------------------------ BUG-14

def _parse_500():
    req = httpx.Request("POST", "http://x/api/chat")
    return httpx.HTTPStatusError(
        "500: error parsing tool call: raw='{\"command\":\"dir ?????\"}', err=invalid character",
        request=req, response=httpx.Response(500, request=req, text="parse"))


def _ctx(sent):
    from hub.agent import runner

    async def sink(m):
        sent.append(m)

    return runner.TaskContext(sink=sink, send_done=True, learn=False, use_procedures=False,
                              confirmer=lambda *a, **k: None)


@pytest.mark.asyncio
async def test_task_switches_to_next_model_after_persistent_parse_500(monkeypatch):
    """Parse 500 on 'big' every time: the task must finish on 'mid' and must not go
    back to 'big' (no ping-pong reloads)."""
    from hub.agent import runner
    monkeypatch.setattr(models, "load_roles", lambda: {
        "fast": ["small"], "agent": ["big", "mid"], "code": [], "vision": []})
    calls = []

    async def fake(model, role, messages, tools, think, fmt, options, timeout):
        calls.append(model)
        if model == "big":
            raise _parse_500()
        return models.ChatResult(model=model, content="All done on the fallback.")

    monkeypatch.setattr(models, "_chat_one", fake)
    res = await runner.run_task("say hi", _ctx([]))
    assert res.model == "mid" and res.fell_back_from == "big", (res.model, res.error)
    assert "fallback" in res.answer
    assert calls.count("big") == 2          # chat()'s own retry only; never retried after pin
    assert res.to_dict()["fell_back_from"] == "big"


@pytest.mark.asyncio
async def test_runner_simplified_retry_then_explicit_switch(monkeypatch):
    """When models.chat raises a chain error: retry 1 uses think=low + core tools,
    retry 2 skips the failed model and keeps the full tool list."""
    from hub.agent import runner
    monkeypatch.setattr(models, "load_roles", lambda: {
        "fast": ["small"], "agent": ["big", "mid"], "code": [], "vision": []})
    seen = []

    async def fake_chat(role, messages, *, tools=None, think=False, skip=(), options=None, **kw):
        seen.append({"n_tools": len(tools or []), "think": think, "skip": tuple(skip),
                     "temp": (options or {}).get("temperature")})
        if len(seen) <= 2:
            raise models.ModelChainError("no model available for role 'agent': 500 parse", ["big"])
        return models.ChatResult(model="mid", content="Finished.")

    monkeypatch.setattr(models, "chat", fake_chat)
    monkeypatch.setenv("IRIS_AGENT_THINK", "medium")
    res = await runner.run_task("say hi", _ctx([]))
    assert len(seen) >= 3   # (a 4th is the "ground it in a tool" nudge)
    assert seen[1]["n_tools"] < seen[0]["n_tools"] and seen[1]["think"] == "low"
    assert seen[1]["temp"] == 0.5
    assert seen[2]["skip"] == ("big",) and seen[2]["n_tools"] == seen[0]["n_tools"]
    assert res.fell_back_from == "big" and res.model == "mid" and "Finished" in res.answer


@pytest.mark.asyncio
async def test_failed_task_ending_on_narrated_intent_gets_honest_tail(monkeypatch):
    from hub.agent import runner
    monkeypatch.setattr(models, "load_roles", lambda: {
        "fast": ["small"], "agent": ["big"], "code": [], "vision": []})
    script = [
        models.ChatResult(model="big", tool_calls=[{"name": "app_open", "arguments": {"name": "zzz"}}]),
        models.ChatResult(model="big", content="Let's try searching the Start Menu instead."),
        models.ChatResult(model="big", content="Let's try searching the Start Menu instead."),
        models.ChatResult(model="big", content="Let's try searching the Start Menu instead."),
    ]

    async def fake_chat(role, messages, **kw):
        return script.pop(0) if len(script) > 1 else script[0]

    monkeypatch.setattr(models, "chat", fake_chat)
    res = await runner.run_task("open the app called zzz", _ctx([]))
    assert res.outcome == "failed"
    assert any(w in res.answer for w in ("wasn't able to get that done", "couldn't get it to work", "couldn't get that done")), res.answer   # human-voice variants


def test_sanitize_history_cleans_args_and_orphans():
    hist = [
        {"role": "tool", "tool_name": "x", "content": "orphan"},
        {"role": "assistant", "content": "", "thinking": "hmm", "tool_calls": [
            {"function": {"name": "execute_command",
                          "arguments": '{"command": "dir ??????????????.. ok"}'}}]},
        {"role": "tool", "tool_name": "execute_command", "content": "out"},
        {"role": "assistant", "content": "", "tool_calls": [
            {"function": {"name": "a", "arguments": {"x": "aaaaaaaaaaaaaaaaaaaaaaaa"}}}]},
        {"role": "user", "content": "next"},
    ]
    out = models.sanitize_history(hist)
    assert [m["role"] for m in out] == ["assistant", "tool", "user"]
    assert "thinking" not in out[0]
    assert out[0]["tool_calls"][0]["function"]["arguments"] == {"command": "dir .. ok"}
    assert hist[1]["thinking"] == "hmm"      # input not mutated
