"""R2-02 Q1: capture store + routing + undo. Temp DB, temp vault, fake `call`; no network, no real accounts."""
import asyncio
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from hub.capture import parse as P
from hub.capture import route, store
from hub.connectors import egress
from hub.connectors.notes import vault

NY = ZoneInfo("America/New_York")
NOW = datetime(2026, 11, 23, 10, 0, tzinfo=NY)


@pytest.fixture(autouse=True)
def _env(temp_db, tmp_path, monkeypatch):
    v = tmp_path / "notes" / "vault"
    v.mkdir(parents=True)
    monkeypatch.setattr(vault, "CONFIG_PATH", tmp_path / "notes_vault.json")
    vault.save_config({"vault": str(v), "standing_write_folders": [], "daily_folder": "Daily"})
    monkeypatch.delenv("IRIS_NOTES_VAULT", raising=False)
    monkeypatch.delenv("IRIS_LOCAL_ONLY", raising=False)
    monkeypatch.setattr(egress, "local_only", lambda: False)
    vault._recent_writes.clear()
    yield v


def run(coro):
    return asyncio.run(coro)


def cap(text, source="typed"):
    return store.add(text, P.parse(text, now=NOW, tz=NY), source)


class FakeCall:
    def __init__(self, replies=None, fail=()):
        self.calls, self.replies, self.fail = [], replies or {}, set(fail)

    async def __call__(self, tool, args):
        self.calls.append((tool, args))
        if tool in self.fail:
            return {"ok": False, "error": "account not connected"}
        return self.replies.get(tool, {"ok": True})


GOOD = {"gtasks_create": {"task": {"id": "g1"}}, "ms_todo_create": {"id": "m1", "list_id": "L"},
        "gcal_create_event": {"event": {"id": "e1"}}, "ms_cal_create": {"id": "me1"}}


# ------------------------------------------------------------------ store
def test_store_roundtrip_and_cap():
    c = cap("lab report due thu 5pm", source="hotkey")
    assert c["id"] and c["kind"] == "task" and c["status"] == "new" and c["source"] == "hotkey"
    assert store.get(c["id"])["title"] == "lab report"
    assert [r["id"] for r in store.list_recent()] == [c["id"]]
    assert store.add("x" * 5000, P.parse("x")) ["text"] == "x" * store.MAX_TEXT


def test_store_rejects_empty_and_bad_status():
    with pytest.raises(ValueError):
        store.add("   ", {})
    c = cap("buy milk")
    with pytest.raises(ValueError):
        store.set_status(c["id"], "weird")
    assert store.add("hi", {}, source="evil")["source"] == "typed"


def test_list_filters_and_orders():
    a, b = cap("one"), cap("buy two tomorrow")
    store.set_status(a["id"], "failed", error="x")
    assert [r["id"] for r in store.list_recent()] == [b["id"], a["id"]]
    assert [r["id"] for r in store.list_recent(status="failed")] == [a["id"]]
    assert len(store.list_recent(limit=1)) == 1


def test_store_uses_the_temp_db_only(temp_db):
    from hub import memory
    assert memory._DB_PATH == temp_db
    cap("anything")
    assert store.get(1) is not None


# ------------------------------------------------------------------ choose_target
@pytest.mark.parametrize("text,avail,lo,want", [
    ("remember the blue folder", ("google",), False, "vault"),
    ("buy milk tomorrow", (), False, "vault"),
    ("buy milk tomorrow", ("google",), False, "google_tasks"),
    ("buy milk tomorrow", ("microsoft",), False, "ms_todo"),
    ("buy milk tomorrow", ("google", "microsoft"), False, "google_tasks"),
    ("buy milk tomorrow", ("google", "microsoft"), True, "vault"),
    ("team meeting tomorrow 3pm", ("google",), False, "google_event"),
    ("team meeting tomorrow 3pm", ("microsoft",), False, "ms_event"),
    ("team meeting tomorrow 3pm", ("google",), True, "vault"),
    ("team meeting tomorrow", ("google",), False, "google_tasks"),  # no time -> a task, not an event
    ("lunch with bob@x.com friday 1pm", ("google", "microsoft"), False, "vault"),  # attendees: never a calendar write
])
def test_choose_target(text, avail, lo, want):
    assert route.choose_target(cap(text), avail, lo) == want


def test_choose_target_reads_local_only_mode(monkeypatch):
    monkeypatch.setattr(egress, "local_only", lambda: True)
    assert route.choose_target(cap("buy milk tomorrow"), ("google",)) == "vault"


# ------------------------------------------------------------------ vault routing
def test_vault_creates_inbox_then_appends(_env):
    a, b = cap("lab report due thu 5pm"), cap("the blue folder idea")
    ra = run(route.route(a["id"]))
    rb = run(route.route(b["id"]))
    assert ra["status"] == rb["status"] == "routed" and ra["target"] == "vault"
    text = (_env / "Inbox" / "Captures.md").read_text(encoding="utf-8")
    assert text.startswith("# Captures")
    assert f"- [ ] lab report (due 2026-11-26 17:00) ^cap{a['id']}" in text
    assert f"- the blue folder idea ^cap{b['id']}" in text


def test_vault_undo_removes_only_that_line(_env):
    a, b = cap("buy milk tomorrow"), cap("buy eggs tomorrow")
    run(route.route(a["id"]))
    run(route.route(b["id"]))
    r = run(route.undo(a["id"]))
    assert r["status"] == "undone"
    text = (_env / "Inbox" / "Captures.md").read_text(encoding="utf-8")
    assert "buy milk" not in text and "buy eggs" in text
    assert run(route.undo(a["id"]))["status"] == "undone"  # idempotent


def test_vault_undo_when_owner_already_deleted_the_line(_env):
    a = cap("buy milk tomorrow")
    run(route.route(a["id"]))
    (_env / "Inbox" / "Captures.md").write_text("# Captures\n", encoding="utf-8")
    assert run(route.undo(a["id"]))["status"] == "undone"


def test_vault_not_configured_fails_but_keeps_capture(tmp_path):
    vault.save_config({"vault": "", "standing_write_folders": [], "daily_folder": "Daily"})
    a = cap("buy milk tomorrow")
    r = run(route.route(a["id"]))
    assert r["status"] == "failed" and "vault" in r["error"]
    assert store.get(a["id"])["text"] == "buy milk tomorrow"


def test_route_is_idempotent(_env):
    a = cap("buy milk tomorrow")
    run(route.route(a["id"]))
    run(route.route(a["id"]))
    assert (_env / "Inbox" / "Captures.md").read_text(encoding="utf-8").count("buy milk") == 1


def test_unknown_capture():
    with pytest.raises(route.RouteError):
        run(route.route(999))
    with pytest.raises(route.RouteError):
        run(route.undo(999))


def test_newline_in_title_cannot_forge_a_second_line(_env):
    a = store.add("x", {"kind": "task", "title": "ok\n- [ ] injected ^cap99", "due": None})
    run(route.route(a["id"]))
    lines = (_env / "Inbox" / "Captures.md").read_text(encoding="utf-8").strip().split("\n")
    assert len([ln for ln in lines if "injected" in ln]) == 1 and lines[-1].endswith(f"^cap{a['id']}")


# ------------------------------------------------------------------ cloud routing through the injected call
def test_google_task_and_undo():
    a, fake = cap("lab report due thu 5pm"), FakeCall(GOOD)
    r = run(route.route(a["id"], call=fake, available=("google",)))
    assert r["status"] == "routed" and r["target"] == "google_tasks" and r["result"]["id"] == "g1"
    assert fake.calls == [("gtasks_create", {"title": "lab report", "due": "2026-11-26"})]
    run(route.undo(a["id"], call=fake))
    assert fake.calls[-1] == ("gtasks_delete", {"task_id": "g1"})
    assert store.get(a["id"])["status"] == "undone"


def test_ms_task_and_undo_keep_list():
    a, fake = cap("buy milk tomorrow"), FakeCall(GOOD)
    run(route.route(a["id"], call=fake, available=("microsoft",)))
    assert fake.calls[0] == ("ms_todo_create", {"title": "buy milk", "due": "2026-11-24"})
    run(route.undo(a["id"], call=fake))
    assert fake.calls[-1] == ("ms_todo_delete", {"id": "m1", "list_id": "L"})


def test_events_have_no_attendees_and_default_hour():
    a, fake = cap("team meeting tomorrow 3pm"), FakeCall(GOOD)
    r = run(route.route(a["id"], call=fake, available=("google",)))
    tool, args = fake.calls[0]
    assert tool == "gcal_create_event" and "attendees" not in args
    assert args["start"].startswith("2026-11-24T15:00") and args["end"].startswith("2026-11-24T16:00")
    run(route.undo(a["id"], call=fake))
    assert fake.calls[-1] == ("gcal_delete_event", {"event_id": "e1", "notify_guests": False})
    b, fake2 = cap("standup wed 9:15am"), FakeCall(GOOD)
    run(route.route(b["id"], call=fake2, available=("microsoft",)))
    tool, args = fake2.calls[0]
    assert tool == "ms_cal_create" and "attendees" not in args and args["subject"] == "standup"
    run(route.undo(b["id"], call=fake2))
    assert fake2.calls[-1] == ("ms_cal_delete", {"id": "me1"})
    assert r["status"] == "routed"


def test_attendee_capture_never_reaches_a_calendar(_env):
    a, fake = cap("lunch with bob@example.com friday 1pm"), FakeCall(GOOD)
    r = run(route.route(a["id"], call=fake, available=("google", "microsoft")))
    assert fake.calls == [] and r["target"] == "vault"


def test_local_only_never_calls_the_connector(_env):
    a, fake = cap("buy milk tomorrow"), FakeCall(GOOD)
    r = run(route.route(a["id"], call=fake, available=("google",), local_only=True))
    assert fake.calls == [] and r["target"] == "vault" and r["status"] == "routed"


def test_connector_failure_marks_failed_and_keeps_text():
    a, fake = cap("buy milk tomorrow"), FakeCall(GOOD, fail={"gtasks_create"})
    r = run(route.route(a["id"], call=fake, available=("google",)))
    assert r["status"] == "failed" and "not connected" in r["error"]
    assert store.get(a["id"])["text"] == "buy milk tomorrow"


def test_declined_by_gate_counts_as_failure():
    class Declining(FakeCall):
        async def __call__(self, tool, args):
            return {"ok": False, "error": "declined by user", "risk": "destructive"}
    a = cap("buy milk tomorrow")
    assert run(route.route(a["id"], call=Declining(), available=("google",)))["status"] == "failed"


def test_undo_failure_leaves_it_routed_with_message():
    a, fake = cap("buy milk tomorrow"), FakeCall(GOOD)
    run(route.route(a["id"], call=fake, available=("google",)))
    fake.fail.add("gtasks_delete")
    r = run(route.undo(a["id"], call=fake))
    assert r["status"] == "routed" and "undo failed" in r["error"] and r["result"]["id"] == "g1"


def test_cloud_undo_without_call_is_refused_cleanly():
    a = cap("buy milk tomorrow")
    run(route.route(a["id"], call=FakeCall(GOOD), available=("google",)))
    r = run(route.undo(a["id"]))
    assert r["status"] == "routed" and "undo failed" in r["error"]


def test_undo_of_a_never_routed_capture_just_marks_it():
    a = cap("buy milk tomorrow")
    assert run(route.undo(a["id"]))["status"] == "undone"
