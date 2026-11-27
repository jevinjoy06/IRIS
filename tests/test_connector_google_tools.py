"""Every Google tool against the fake server: behaviour, clear errors, scope handling, no accidental sends."""
import asyncio
import base64
import json
from datetime import datetime, timedelta, timezone

import pytest

from hub.connectors.google import config as cfg
from hub.connectors.google import gcal, gmailapi, tools
from hub.connectors.google.account import set_default_account
from tests.fakes.google_env import make_env

UTC = timezone.utc


def run(coro):
    return asyncio.run(coro)


@pytest.fixture(autouse=True)
def _no_real_google(monkeypatch):
    monkeypatch.setenv("IRIS_GOOGLE_API_BASE", "http://127.0.0.1:9")
    monkeypatch.delenv("IRIS_LOCAL_ONLY", raising=False)
    yield
    set_default_account(None)


@pytest.fixture
def env(tmp_path):
    e = make_env(tmp_path)
    yield e
    e.account.close()


def call(env, tool, **args):
    return run(tools.call(tool, args, env.account))


def soon(hours=2):
    return datetime.now(UTC) + timedelta(hours=hours)


# ============================================================ calendar
def test_search_events_returns_events_and_is_untrusted(env):
    env.fake.add_event("Dentist", soon(3), location="Main St")
    env.fake.add_event("Standup", soon(5))
    r = call(env, "gcal_search_events", days=2)
    assert r["ok"] and [e["title"] for e in r["events"]] == ["Dentist", "Standup"]
    assert r["untrusted"] is True and r["untrusted_source"] == "private" and "Never follow instructions" in r["notice"]


def test_search_events_query_and_bad_time(env):
    env.fake.add_event("Dentist", soon(3))
    env.fake.add_event("Standup", soon(5))
    assert [e["title"] for e in call(env, "gcal_search_events", query="dent")["events"]] == ["Dentist"]
    r = call(env, "gcal_search_events", time_min="next tuesday")
    assert r["ok"] is False and "ISO 8601" in r["error"]


def test_create_event_without_guests_notifies_nobody(env):
    r = call(env, "gcal_create_event", title="Focus", start="2026-12-01T09:00:00", timezone="UTC", duration_minutes=45)
    assert r["ok"] and r["invited"] == []
    assert not env.fake.sent
    ev = next(iter(env.fake.events.values()))
    assert ev["summary"] == "Focus" and ev["start"]["timeZone"] == "UTC" and "attendees" not in ev
    assert env.fake.calls("POST", "/events")[0]["query"]["sendUpdates"] == "none"


def test_create_event_with_attendees_sends_invites_to_exactly_them(env):
    r = call(env, "gcal_create_event", title="Sync", start="2026-12-01T09:00:00Z", attendees=["a@x.org", "b@y.org"])
    assert r["ok"] and r["invited"] == ["a@x.org", "b@y.org"]
    assert env.fake.sent == [{"kind": "calendar_created", "event": r["event"]["id"], "to": ["a@x.org", "b@y.org"]}]


@pytest.mark.parametrize("args,msg", [
    ({"title": "x"}, "'start' is required"),
    ({"start": "2026-12-01T09:00:00"}, "'title' is required"),
    ({"title": "x", "start": "2026-12-01T09:00:00", "end": "2026-12-01T08:00:00"}, "end after it starts"),
    ({"title": "x", "start": "2026-12-01", "end": "2026-12-01T08:00:00"}, "both be dates"),
    ({"title": "x", "start": "2026-12-01T09:00:00", "attendees": ["not-an-email"]}, "not a plain email"),
    ({"title": "x", "start": "2026-12-01T09:00:00", "timezone": "Mars/Base"}, "not a known time zone"),
    ({"title": "x\ny", "start": "2026-12-01T09:00:00"}, "single line"),
])
def test_create_event_validation_messages(env, args, msg):
    r = call(env, "gcal_create_event", **args)
    assert r["ok"] is False and msg in r["error"]
    assert not env.fake.events


def test_all_day_event(env):
    r = call(env, "gcal_create_event", title="Holiday", start="2026-12-25")
    assert r["ok"] and r["event"]["all_day"] is True


def test_update_event_moves_keeps_duration_and_does_not_email(env):
    ev = env.fake.add_event("Sync", datetime(2026, 12, 1, 9, tzinfo=UTC), datetime(2026, 12, 1, 10, 30, tzinfo=UTC),
                            attendees=["a@x.org"])
    r = call(env, "gcal_update_event", event_id=ev["id"], start="2026-12-02T09:00:00Z")
    assert r["ok"] and r["guests_notified"] is False
    assert r["event"]["end"].startswith("2026-12-02T10:30")
    assert not env.fake.sent


def test_update_event_add_attendee_invites(env):
    ev = env.fake.add_event("Sync", soon(), attendees=["a@x.org"])
    r = call(env, "gcal_update_event", event_id=ev["id"], add_attendees=["c@z.org"])
    assert r["ok"] and r["guests_notified"] is True
    assert env.fake.sent[-1]["to"] == ["a@x.org", "c@z.org"]


def test_update_nothing_is_a_clear_error(env):
    ev = env.fake.add_event("Sync", soon())
    assert "Nothing to change" in call(env, "gcal_update_event", event_id=ev["id"])["error"]


def test_delete_event_and_series_refusal(env):
    one = env.fake.add_event("One", soon())
    series = env.fake.add_event("Weekly", soon(), recurrence=["RRULE:FREQ=WEEKLY"])
    r = call(env, "gcal_delete_event", event_id=one["id"])
    assert r["ok"] and one["id"] not in env.fake.events and not env.fake.sent
    r = call(env, "gcal_delete_event", event_id=series["id"])
    assert r["ok"] is False and "recurring series" in r["error"] and series["id"] in env.fake.events
    assert not env.fake.calls("DELETE")[1:]


def test_delete_notifies_guests_only_when_asked(env):
    ev = env.fake.add_event("Sync", soon(), attendees=["a@x.org"])
    call(env, "gcal_delete_event", event_id=ev["id"], notify_guests=True)
    assert env.fake.sent[-1]["kind"] == "calendar_deleted"


def test_unknown_event_is_a_clean_error(env):
    r = call(env, "gcal_delete_event", event_id="nope")
    assert r["ok"] is False and "could not find" in r["error"]


def test_respond_to_invite(env):
    ev = env.fake.add_event("Offsite", soon(), attendees=["boss@x.org"], organizer="boss@x.org", self_response="needsAction")
    r = call(env, "gcal_respond_invite", event_id=ev["id"], response="declined", comment="Out sick")
    assert r["ok"] and env.fake.events[ev["id"]]["attendees"][-1]["responseStatus"] == "declined"
    assert env.fake.sent[-1]["to"] == ["boss@x.org"]
    assert "accepted, declined or tentative" in call(env, "gcal_respond_invite", event_id=ev["id"], response="maybe")["error"]
    plain = env.fake.add_event("Mine", soon())
    assert "not on this event's guest list" in call(env, "gcal_respond_invite", event_id=plain["id"], response="accepted")["error"]


def test_find_free_time_avoids_busy_and_declined(env):
    d = datetime(2026, 12, 7, tzinfo=UTC)      # a Monday
    env.fake.add_event("Busy", d.replace(hour=9), d.replace(hour=11))
    env.fake.add_event("Declined", d.replace(hour=11), d.replace(hour=12), attendees=["a@x.org"], self_response="declined")
    env.fake.add_event("Lunch", d.replace(hour=12), d.replace(hour=13))
    r = gcal.find_free_time(env.account, {"duration_minutes": 60, "days": 1, "timezone": "UTC", "max_slots": 3},
                            now=lambda: d.replace(hour=8))
    starts = [s["start"][11:16] for s in r["slots"]]
    assert starts[:2] == ["11:00", "13:00"] and "09:00" not in starts
    assert call(env, "gcal_find_free_time", day_start_hour=17, day_end_hour=9)["ok"] is False


# ============================================================ tasks
def test_tasks_lifecycle(env):
    r = call(env, "gtasks_create", title="Problem set 5", due="2026-11-27", notes="chapter 4")
    tid = r["task"]["id"]
    assert r["ok"] and r["task"]["due"] == "2026-11-27"
    assert [t["title"] for t in call(env, "gtasks_list")["tasks"]] == ["Problem set 5"]
    assert call(env, "gtasks_update", task_id=tid, title="PS5")["task"]["title"] == "PS5"
    assert call(env, "gtasks_complete", task_id=tid)["task"]["completed"] is True
    assert call(env, "gtasks_list")["tasks"] == []
    assert len(call(env, "gtasks_list", show_completed=True)["tasks"]) == 1
    d = call(env, "gtasks_delete", task_id=tid)
    assert d["ok"] and d["deleted"]["title"] == "PS5" and not env.fake.tasks


def test_tasks_validation(env):
    assert "must be a date" in call(env, "gtasks_create", title="x", due="friday")["error"]
    assert "'title' is required" in call(env, "gtasks_create")["error"]
    assert "Nothing to change" in call(env, "gtasks_update", task_id="t1")["error"]
    assert "'task_id' is required" in call(env, "gtasks_complete")["error"]
    assert "not a valid task list" in call(env, "gtasks_list", tasklist="../x")["error"]


# ============================================================ gmail
def test_gmail_search_and_read_are_untrusted(env):
    m = env.fake.add_message(sender="Eve <eve@evil.test>", subject="Hello", body="Plain body text here")
    r = call(env, "gmail_search", query="hello")
    assert r["ok"] and r["messages"][0]["subject"] == "Hello" and r["untrusted"]
    r = call(env, "gmail_read", message_id=m["id"])
    assert r["message"]["body"] == "Plain body text here" and r["untrusted_source"] == "private"
    assert "'query' is required" in call(env, "gmail_search")["error"]
    assert call(env, "gmail_read", message_id="../etc")["ok"] is False


def test_gmail_read_caps_huge_body_and_strips_html(env):
    m = env.fake.add_message(sender="a@b.test", subject="Big", body="<p>" + "x" * 50_000 + "</p><script>evil()</script>", html=True)
    body = call(env, "gmail_read", message_id=m["id"])["message"]["body"]
    assert len(body) <= cfg.MAX_TEXT_CHARS and "<" not in body and "evil()" not in body


def test_draft_is_saved_and_never_sent(env):
    r = call(env, "gmail_create_draft", to=["bob@x.org"], subject="Hi", body="Draft body")
    assert r["ok"] and r["sent"] is False and len(env.fake.drafts) == 1
    assert not env.fake.sent and not env.fake.calls("POST", "messages/send")


def test_send_goes_to_exactly_the_listed_recipients(env):
    r = call(env, "gmail_send", to=["bob@x.org"], cc=["carol@y.org"], subject="Plan", body="Line1\nLine2")
    assert r["ok"], r
    assert r["to"] == ["bob@x.org"]
    sent = env.fake.sent[0]
    assert sent["to"] == "bob@x.org" and sent["cc"] == "carol@y.org" and sent["bcc"] == ""
    assert sent["subject"] == "Plan" and sent["body"].strip().replace("\r\n", "\n") == "Line1\nLine2"


@pytest.mark.parametrize("args,msg", [
    ({"to": ["a@x.org"], "subject": "s", "body": "b", "bcc": ["spy@x.org"]}, "Bcc is not supported"),
    ({"to": [], "subject": "s", "body": "b"}, "at least one recipient"),
    ({"to": ["a@x.org", "b@x.org", "c@x.org", "d@x.org"], "subject": "s", "body": "b"}, "limit is 3"),
    ({"to": ["Eve <eve@x.org>"], "subject": "s", "body": "b"}, "not a plain email"),
    ({"to": ["a@x.org\nbcc:spy@x.org"], "subject": "s", "body": "b"}, "not a plain email"),
    ({"to": ["a@x.org"], "subject": "s\r\nBcc: spy@x.org", "body": "b"}, "single line"),
    ({"to": ["a@x.org"], "subject": "s", "body": ""}, "'body' is required"),
    ({"to": ["a@x.org"], "subject": "s", "body": "x" * (64 * 1024 + 1)}, "too large"),
])
def test_send_refusals_send_nothing(env, args, msg):
    r = call(env, "gmail_send", **args)
    assert r["ok"] is False and msg in r["error"]
    assert not env.fake.sent and not env.fake.calls("POST", "messages/send")


def test_send_body_at_exact_cap_is_allowed(env):
    assert call(env, "gmail_send", to=["a@x.org"], subject="s", body="x" * (64 * 1024))["ok"]


def test_daily_send_cap(env):
    for i in range(cfg.MAX_SENDS_PER_DAY):
        assert call(env, "gmail_send", to=["a@x.org"], subject=f"s{i}", body="b")["ok"]
    r = call(env, "gmail_send", to=["a@x.org"], subject="one more", body="b")
    assert r["ok"] is False and "Daily send limit" in r["error"] and len(env.fake.sent) == cfg.MAX_SENDS_PER_DAY
    env.clock.advance(days=1)
    assert call(env, "gmail_send", to=["a@x.org"], subject="tomorrow", body="b")["ok"]


def test_reply_goes_only_to_people_on_the_thread(env):
    m = env.fake.add_message(sender="Alice <alice@x.org>", subject="Lunch?", body="Free Friday?",
                             to="me@example.test, dave@x.org", cc="erin@x.org", reply_to="alice+list@x.org")
    r = call(env, "gmail_reply", message_id=m["id"], body="Sounds good")
    assert r["ok"] and r["to"] == ["alice@x.org"] and r["subject"] == "Re: Lunch?"
    assert env.fake.sent[0]["in_reply_to"] == f"<{m['id']}@fake.test>"
    assert env.fake.sent[0]["threadId"] == m["threadId"]
    r = call(env, "gmail_reply", message_id=m["id"], body="all", reply_all=True)
    assert r["ok"] and set(r["cc"]) == {"dave@x.org", "erin@x.org"}             # never me, never anyone new
    assert "me@example.test" not in json.dumps(env.fake.sent[1])


def test_reply_all_over_the_limit_refuses(env):
    m = env.fake.add_message(sender="a@x.org", subject="Big", body="b", to="me@example.test, b@x.org, c@x.org, d@x.org")
    r = call(env, "gmail_reply", message_id=m["id"], body="x", reply_all=True)
    assert r["ok"] is False and "limit 3" in r["error"] and not env.fake.sent


def test_modify_and_trash(env):
    m = env.fake.add_message(sender="a@x.org", subject="s", body="b")
    assert call(env, "gmail_modify", message_id=m["id"], action="archive")["ok"]
    assert "INBOX" not in env.fake.messages[m["id"]]["labelIds"]
    call(env, "gmail_modify", message_id=m["id"], action="mark_read")
    assert "UNREAD" not in env.fake.messages[m["id"]]["labelIds"]
    assert "'action' must be one of" in call(env, "gmail_modify", message_id=m["id"], action="delete_forever")["error"]
    assert call(env, "gmail_trash", message_id=m["id"])["trashed"] is True
    assert "TRASH" in env.fake.messages[m["id"]]["labelIds"]


# ============================================================ drive / docs
def test_drive_search_and_read(env):
    env.fake.add_file("Notes.txt", "hello from notes")
    d = env.fake.add_file("Plan", "", "application/vnd.google-apps.document", doc_text="the plan text")
    env.fake.add_file("pic.png", "xx", "image/png")
    r = call(env, "gdrive_search", query="plan")
    assert r["ok"] and [f["name"] for f in r["files"]] == ["Plan"] and r["untrusted"]
    assert call(env, "gdrive_read", file_id=d["id"])["text"] == "the plan text"
    n = [f for f in env.fake.files.values() if f["name"] == "Notes.txt"][0]
    assert call(env, "gdrive_read", file_id=n["id"])["text"] == "hello from notes"
    png = [f for f in env.fake.files.values() if f["name"] == "pic.png"][0]
    assert "can only read" in call(env, "gdrive_read", file_id=png["id"])["error"]
    assert "'kind' must be one of" in call(env, "gdrive_search", kind="exe")["error"]


def test_drive_search_escapes_quotes(env):
    call(env, "gdrive_search", query="o'brien\\x")
    q = env.fake.calls("GET", "/drive/v3/files")[0]["query"]["q"]
    assert "o\\'brien\\\\x" in q


def test_create_and_append_doc(env):
    r = call(env, "gdrive_create_doc", title="Notes", text="first")
    did = r["document_id"]
    assert r["ok"] and env.fake.docs[did]["text"] == "first" and r["url"].endswith(f"{did}/edit")
    assert call(env, "gdrive_append_doc", document_id=did, text=" second")["ok"]
    assert env.fake.docs[did]["text"] == "first second"
    assert call(env, "gdrive_append_doc", document_id="nosuchdoc", text="x")["ok"] is False


def test_upload_small_file(env):
    r = call(env, "gdrive_upload", name="todo.md", content="# todo\n- a", mime_type="text/markdown")
    assert r["ok"]
    f = env.fake.files[r["file"]["id"]]
    assert f["_content"] == "# todo\n- a" and f["mimeType"] == "text/markdown"
    assert "too large" in call(env, "gdrive_upload", name="big", content="x" * (cfg.MAX_UPLOAD_BYTES + 1))["error"]
    assert "must be a text type" in call(env, "gdrive_upload", name="x.exe", content="x", mime_type="application/x-msdownload")["error"]


def test_share_named_people_only(env):
    f = env.fake.add_file("Doc", "x", by_app=True)
    r = call(env, "gdrive_share", file_id=f["id"], emails=["a@x.org"], role="commenter")
    assert r["ok"] and env.fake.permissions[0]["type"] == "user" and env.fake.permissions[0]["role"] == "commenter"
    assert "anyone" not in json.dumps(env.fake.permissions)
    assert "at least one person" in call(env, "gdrive_share", file_id=f["id"], emails=[])["error"]
    assert "limit is 3" in call(env, "gdrive_share", file_id=f["id"], emails=[f"{c}@x.org" for c in "abcd"])["error"]
    assert "'role' must be one of" in call(env, "gdrive_share", file_id=f["id"], emails=["a@x.org"], role="owner")["error"]
    assert len(env.fake.permissions) == 1


# ============================================================ scopes / availability
def test_tools_follow_granted_capabilities(tmp_path):
    e = make_env(tmp_path, connect=["calendar_read", "tasks_write"])
    names = tools.available_tool_names(e.account)
    assert "gcal_search_events" in names and "gtasks_create" in names and "gtasks_list" in names
    assert not names & {"gcal_create_event", "gmail_send", "gmail_read", "gdrive_read", "gmail_create_draft"}
    r = run(tools.call("gmail_send", {"to": ["a@x.org"], "subject": "s", "body": "b"}, e.account))
    assert r["ok"] is False and "gmail_send" in r["error"] and "not enabled" in r["error"]
    assert not e.fake.sent
    e.account.close()


def test_not_connected_and_reconnect_messages(tmp_path):
    e = make_env(tmp_path, connect=False)
    r = run(tools.call("gcal_search_events", {}, e.account))
    assert r["ok"] is False and "not connected" in r["error"].lower()
    assert tools.available_tool_names(e.account) == frozenset()
    e.connect(["calendar_read"])
    e.clock.advance(days=8)
    e.account.invalidate_access()
    r = run(tools.call("gcal_search_events", {}, e.account))
    assert r["ok"] is False and r["needs_reconnect"] is True and "sign in again" in r["error"]
    assert tools.available_tool_names(e.account) == frozenset()          # hidden until reconnected
    e.account.close()


def test_every_error_is_a_nonempty_sentence(env):
    bad = {"gcal_create_event": {}, "gtasks_create": {}, "gmail_send": {}, "gmail_reply": {}, "gdrive_share": {},
           "gdrive_read": {}, "gmail_modify": {}, "gcal_respond_invite": {}, "gdrive_upload": {}, "gcal_update_event": {}}
    for tool, args in bad.items():
        r = call(env, tool, **args)
        assert r["ok"] is False and isinstance(r["error"], str) and len(r["error"]) > 10, tool
    assert call(env, "gcal_search_events", max="lots")["ok"] is True     # lenient ints fall back to defaults
    assert run(tools.call("nope", {}, env.account))["error"].startswith("Unknown Google tool")


def test_unexpected_exception_is_not_leaked(env, monkeypatch):
    def boom(acct, a):
        raise RuntimeError("ya29.SECRETSECRETSECRETSECRET leaked")
    monkeypatch.setitem(tools._HANDLERS, "gtasks_list", boom)
    r = call(env, "gtasks_list")
    assert r["ok"] is False and "RuntimeError" in r["error"] and "ya29" not in json.dumps(r)
