"""NF-17 E2: exactly one progress line per slow voice turn, none for typed turns or fast tools."""
import asyncio

from hub.agent import progress, runner


def test_phrase_map():
    assert progress.phrase_for("gcal_search_events") == "Checking your calendar."
    assert progress.phrase_for("email_unread") == "Checking your email."
    assert progress.phrase_for("web_search") == "Searching the web."
    assert progress.phrase_for("mystery_tool") == progress.DEFAULT_LINE


def _drive(voice, durations, delay=0.05):
    sent = []

    async def send(m):
        sent.append(m)

    async def go():
        p = progress.ProgressLines(send, voice=voice, delay=delay)
        for tool, d in durations:
            p.tool_started(tool)
            await asyncio.sleep(d)
            p.tool_finished()
        await asyncio.sleep(0.02)

    asyncio.run(go())
    return sent


def test_slow_tool_one_line_on_voice():
    assert _drive(True, [("gcal_search_events", 0.2)]) == [{"type": "progress", "text": "Checking your calendar."}]


def test_two_slow_tools_still_one_line_per_turn():
    assert len(_drive(True, [("gcal_search_events", 0.15), ("email_unread", 0.15)])) == 1


def test_fast_tool_no_line():
    assert _drive(True, [("web_search", 0.01)]) == []


def test_typed_turn_never_speaks():
    assert _drive(False, [("web_search", 0.2)]) == []


def test_runner_step_emits_one_line_for_slow_stub_tool(monkeypatch):
    """Through runner._run_step: a stubbed 0.3 s tool on a voice ctx yields one progress frame."""
    sent = []

    async def sink(m):
        sent.append(m)

    async def slow_dispatch(name, args, ws, device, confirmer=None):
        await asyncio.sleep(0.3)
        return '{"ok": true, "content": "x"}'

    monkeypatch.setattr(runner.registry, "async_dispatch", slow_dispatch)
    monkeypatch.setattr(progress, "DELAY_S", 0.05)
    for voice, expected in ((True, 1), (False, 0)):
        sent.clear()
        ctx = runner.TaskContext(ws=None, sink=sink, voice=voice)
        res = runner.TaskResult(task_id="t1", goal="g", ok=False, answer="")

        async def go():
            for _ in range(2):
                await runner._run_step(ctx, "t1", "web_search", {"query": "q"}, {"web_search"}, {}, res)

        asyncio.run(go())
        assert sum(1 for m in sent if m.get("type") == "progress") == expected
