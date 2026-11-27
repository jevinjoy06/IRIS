"""One num_ctx per model, no reload churn, canary context, persistent restart log."""
import json
import time

import pytest

from hub import models, ollama_health as health
from tests.test_ollama_reliability import MSGS, SIZES, env  # noqa: F401 - fixture reuse
from tests.fake_ollama import FakeOllama


def test_smaller_request_reuses_larger_resident_context(env, capsys):
    models._ps_cache = (time.monotonic(), {"gpt": 16384, "qwen": 4096})
    assert models.effective_num_ctx("gpt", 8192) == 16384      # no reload for a smaller ask
    assert models.effective_num_ctx("qwen", 8192) == 8192      # larger ask honoured...
    assert "resident at context 4096" in capsys.readouterr().out   # ...and logged (forces a reload)
    body = models._payload("gpt", "fast", MSGS, None, True, None, None, None)
    assert body["options"]["num_ctx"] == 16384
    body = models._payload("gpt", "fast", MSGS, None, True, None, None, {"num_ctx": 2048})
    assert body["options"]["num_ctx"] == 2048                  # explicit caller choice wins


def test_models_json_num_ctx_override(env, monkeypatch, tmp_path):
    cfg = tmp_path / "models.json"
    cfg.write_text('{"roles": {"agent": ["gpt"]}, "num_ctx": {"gpt": 12288}}')
    monkeypatch.setattr(models, "_CONFIG_PATH", cfg)
    assert models.num_ctx_for("gpt", "agent") == 12288 == models.num_ctx_for("gpt", "fast")


@pytest.mark.asyncio
async def test_canary_uses_the_loaded_context_so_it_cannot_cause_a_reload(env):
    fake = env(FakeOllama(SIZES, resident=["gpt"]))
    sent = []
    orig = fake._handle

    async def spy(request):
        if request.url.path == "/api/generate":
            sent.append(json.loads(request.content))
        return await orig(request)

    fake._handle = spy
    ok, _ = await health.canary()
    assert ok and sent[-1]["options"]["num_ctx"] == 4096       # the fake reports context_length 4096


def test_restart_logs_ollama_serve_output_persistently(env, monkeypatch, tmp_path):
    monkeypatch.setattr(health.sys, "platform", "win32")
    monkeypatch.setenv("IRIS_LOG_DIR", str(tmp_path))
    spawned = []
    monkeypatch.setattr(health, "_run_cmd", lambda *a, **k: None)
    monkeypatch.setattr(health, "_spawn", lambda cmd, **k: spawned.append((cmd, k)))
    monkeypatch.setattr(health.shutil, "which", lambda n: "ollama-fake.exe")
    monkeypatch.setattr(health.time, "sleep", lambda s: None)
    out = health.restart_ollama()
    assert spawned[0][0] == ["ollama-fake.exe", "serve"]
    assert spawned[0][1]["stdout"].name.endswith("ollama.log")
    assert "ollama.log" in out and (tmp_path / "ollama.log").exists()
