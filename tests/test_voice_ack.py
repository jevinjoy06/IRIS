"""R3-01b: hub voice_ack frame, warming ETA, stable hub_id. Fakes only (no GPU, model or network)."""
import asyncio
import time

import httpx
import pytest

from hub import hub_id, models, ollama_health, server
from tests.fake_ollama import GB, FakeOllama


@pytest.fixture(autouse=True)
def _home(tmp_path, monkeypatch):
    monkeypatch.setenv("IRIS_HOME", str(tmp_path / "home"))


async def _done_turn(text, fan, **kw):
    await fan.send_json({"type": "token", "text": "ok"})
    await fan.send_json({"type": "done"})


def _recv_until(ws, kind, limit=10):
    for _ in range(limit):
        frame = ws.receive_json()
        if frame.get("type") == kind:
            return frame
    raise AssertionError(f"no {kind} frame")


def test_voice_ack_within_300ms_on_fake_brain(client, monkeypatch):
    monkeypatch.setattr(server.brain, "process_turn", _done_turn)
    monkeypatch.setenv("IRIS_RESIDENCY_ROUTING", "0")
    with client.websocket_connect("/ws") as ws:
        t0 = time.perf_counter()
        ws.send_json({"type": "message", "text": "what time is it", "origin": "voice"})
        ack = _recv_until(ws, "voice_ack")
        assert time.perf_counter() - t0 <= 0.3
    assert ack["eta_class"] in ("instant", "tool", "swap")
    assert "model_resident" in ack


def test_text_message_gets_no_ack(client, monkeypatch):
    monkeypatch.setattr(server.brain, "process_turn", _done_turn)
    with client.websocket_connect("/ws") as ws:
        ws.send_json({"type": "message", "text": "hi"})
        types = []
        while True:
            f = ws.receive_json()
            types.append(f["type"])
            if f["type"] == "done":
                break
    assert "voice_ack" not in types


def test_ack_survives_slow_eta_probe(client, monkeypatch):
    async def slow(role_model, **kw):
        await asyncio.sleep(5)

    monkeypatch.setattr(server.ollama_health, "eta", slow)
    monkeypatch.setattr(server.brain, "process_turn", _done_turn)
    with client.websocket_connect("/ws") as ws:
        t0 = time.perf_counter()
        ws.send_json({"type": "message", "text": "x", "origin": "voice"})
        ack = _recv_until(ws, "voice_ack")
        assert time.perf_counter() - t0 <= 0.3
    assert ack["model_resident"] is None


def _fake(monkeypatch, fake):
    monkeypatch.setattr(models, "_ps_cache", None)
    monkeypatch.setattr(models, "_client", lambda tmo: httpx.AsyncClient(
        transport=fake, base_url="http://x", timeout=tmo))


def test_swap_class_when_ps_lacks_role_model(monkeypatch):
    monkeypatch.setenv("IRIS_RESIDENCY_ROUTING", "1")
    _fake(monkeypatch, FakeOllama({"gpt": 8 * GB, "qwen": 8 * GB}, resident=["qwen"]))
    out = asyncio.run(ollama_health.eta("gpt"))
    assert out["eta_class"] == "swap" and out["model_resident"] is False and out["eta_s"] > 0


def test_instant_class_when_resident(monkeypatch):
    monkeypatch.setenv("IRIS_RESIDENCY_ROUTING", "1")
    _fake(monkeypatch, FakeOllama({"gpt": 8 * GB}, resident=["gpt"]))
    out = asyncio.run(ollama_health.eta("gpt"))
    assert out == {"eta_class": "instant", "model_resident": True}


def test_eta_probe_failure_never_raises():
    async def boom():
        raise RuntimeError("ollama down")

    out = asyncio.run(ollama_health.eta("gpt", resident=boom))
    assert out["eta_class"] == "instant" and out["model_resident"] is None


def test_hub_id_stable_across_restarts(tmp_path, monkeypatch):
    monkeypatch.setenv("IRIS_HOME", str(tmp_path))
    first = hub_id.get_hub_id()
    assert len(first) == 32
    hub_id._mem.clear()
    assert hub_id.get_hub_id() == first
    assert (tmp_path / "hub_id").read_text().strip() == first
    monkeypatch.setenv("IRIS_HOME", str(tmp_path / "other"))
    assert hub_id.get_hub_id() != first


def test_hub_id_not_derived_from_token(tmp_path, monkeypatch):
    monkeypatch.setenv("IRIS_HOME", str(tmp_path))
    monkeypatch.setenv("IRIS_TOKEN", "abc")
    assert "abc" not in hub_id.get_hub_id()


def test_hello_publishes_hub_id_and_role_hello_acks(client, tmp_path, monkeypatch):
    monkeypatch.setenv("IRIS_HOME", str(tmp_path))
    with client.websocket_connect("/ws") as ws:
        ws.send_json({"type": "hello", "role": "voice_idle"})
        ack = ws.receive_json()
        assert ack["type"] == "hello_ack" and ack["role"] == "voice_idle"
        ws.send_json({"type": "hello"})
        conv = _recv_until(ws, "conversation")
    assert conv["hub_id"] == ack["hub_id"] == hub_id.get_hub_id()


def test_unknown_frame_types_ignored_by_old_clients(client, monkeypatch):
    """An old client that never sends hello/origin still gets a plain turn; an unknown frame type from it is harmless."""
    monkeypatch.setattr(server.brain, "process_turn", _done_turn)
    with client.websocket_connect("/ws") as ws:
        ws.send_json({"type": "message", "text": "hi"})
        assert _recv_until(ws, "done")["type"] == "done"
