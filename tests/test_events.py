import pytest

from hub import events, memory


@pytest.fixture(autouse=True)
def _reset():
    events.reset_for_tests()
    yield
    events.reset_for_tests()


@pytest.mark.asyncio
async def test_publish_only_reaches_subscribed_topics():
    a = events.subscribe(["state"])
    b = events.subscribe(["devices"])
    events.set_state("thinking")
    assert (await a.get())[1] == {"type": "state", "state": "thinking"}
    assert b.queue.empty()


@pytest.mark.asyncio
async def test_unsubscribe_stops_delivery():
    s = events.subscribe(["state"])
    events.unsubscribe(s)
    events.set_state("acting")
    assert s.queue.empty() and events.subscriber_count() == 0


def test_state_is_deduplicated_and_validated():
    s = events.subscribe(["state"])
    events.set_state("thinking")
    events.set_state("thinking")
    assert s.queue.qsize() == 1
    with pytest.raises(ValueError):
        events.set_state("dancing")


def test_full_queue_drops_oldest_not_producer():
    s = events.subscribe(["state"], maxsize=2)
    for st in ("thinking", "acting", "speaking"):
        events.set_state(st)
    assert s.queue.qsize() == 2 and s.dropped == 1


def test_activity_has_contract_shape_and_persists(temp_db):
    s = events.subscribe(["activity"])
    ev = events.emit_activity("step_result", "ok", task_id="t1", tool="file_read", ok=True,
                              data={"n": 1})
    msg = s.queue.get_nowait()[1]
    assert msg["type"] == "activity" and msg["event"] == ev
    assert set(ev) == {"id", "task_id", "ts", "kind", "title", "detail", "device", "tool",
                       "ok", "data"}
    rows = memory.list_activity(limit=10)
    assert rows[0]["task_id"] == "t1" and rows[0]["data"] == {"n": 1} and rows[0]["ok"] is True


def test_unknown_activity_kind_rejected():
    with pytest.raises(ValueError):
        events.emit_activity("nonsense", "x")


def test_publish_devices_shape():
    s = events.subscribe(["devices"])
    events.publish_devices([{"device_id": "a", "device_name": "A", "can_execute": 1,
                             "context": "x", "secret": "no"}])
    d = s.queue.get_nowait()[1]["devices"][0]
    assert d == {"device_id": "a", "device_name": "A", "can_execute": True, "context": "x"}
