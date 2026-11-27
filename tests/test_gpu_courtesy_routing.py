"""R3-03b: light mode routing + proactive pause. Fake backend and fake publish: no GPU, model or network."""
import pytest

from hub import gpu_courtesy as g
from hub import models
from hub.proactive.engine import ProactiveRuntime


class Backend:
    def __init__(self):
        self.calls = []

    async def chat(self, role, messages, **kw):
        self.calls.append((role, kw.get("options")))
        return models.ChatResult(model="stub", content="ok")


@pytest.fixture(autouse=True)
def _clean():
    prev = models.set_backend(None)
    models.set_courtesy_light(False)
    yield
    models.set_backend(prev)
    models.set_courtesy_light(False)


def _backend():
    b = Backend()
    models.set_backend(b)
    return b


@pytest.mark.asyncio
async def test_normal_mode_untouched():
    b = _backend()
    await models.chat("agent", [{"role": "user", "content": "x"}])
    assert b.calls == [("agent", None)]


@pytest.mark.asyncio
async def test_light_mode_never_calls_a_gpu_role():
    b = _backend()
    models.set_courtesy_light(True)
    for role in ("fast", "agent", "code"):
        await models.chat(role, [{"role": "user", "content": "x"}])
    assert {r for r, _ in b.calls} == {"cpu"}
    assert all(o["num_gpu"] == 0 for _, o in b.calls)
    assert models.models_for("cpu") == ["qwen3:4b-instruct"]


@pytest.mark.asyncio
async def test_light_mode_refuses_vision_and_background():
    b = _backend()
    models.set_courtesy_light(True)
    with pytest.raises(models.CourtesyRefused):
        await models.chat("vision", [])
    with pytest.raises(models.CourtesyRefused):
        await models.chat("fast", [], background=True)
    assert b.calls == []


def test_prefix_once_per_episode():
    assert models.courtesy_prefix() == ""
    models.set_courtesy_light(True)
    assert "light mode" in models.courtesy_prefix()
    assert models.courtesy_prefix() == ""
    models.set_courtesy_light(False)
    models.set_courtesy_light(True)
    assert models.courtesy_prefix() != ""


@pytest.mark.asyncio
async def test_exactly_two_cards_and_lane_pause():
    rt = ProactiveRuntime(decide_fn=None)
    cards = []

    async def pub(card):
        cards.append(card)

    rt.publish_card = pub
    c = g.Courtesy()
    big = [g.GpuProc(1, "game.exe", 6000)]
    paused_mid = False
    for t in range(0, 400, 10):
        await rt.on_courtesy(c.observe(big if t < 100 else [], float(t)))
        if t == 50:
            paused_mid = rt.lane_paused
    assert paused_mid
    assert [x["id"] for x in cards] == ["gpu-courtesy-enter", "gpu-courtesy-exit"]
    assert not rt.lane_paused and not models.courtesy_light()


@pytest.mark.asyncio
async def test_decide_skipped_while_paused():
    called = []

    async def decide(s, c):
        called.append(1)
        return {}

    rt = ProactiveRuntime(decide_fn=decide)
    fn = rt._pausable(decide)
    rt.lane_paused = True
    with pytest.raises(RuntimeError):
        await fn([], {})
    assert called == []
    rt.lane_paused = False
    await fn([], {})
    assert called == [1]
