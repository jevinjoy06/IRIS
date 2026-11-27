"""Risk policy for the Google tools. Pure (no network, no httpx): imported by ``hub.agent.risk``.

Classification:
* READ_ONLY: pure reads. Free under taint and autonomy, and their results taint the session ('private').
* every write: GATED_BY_DESIGN (asks under any taint/autonomy) AND has a static assessment, so the
  normal risk gate asks every single time. The level is an approval class, not a moral judgement:
  - 'destructive' = changes or deletes something of yours (also the class for harmless adds, because the
    risk gate has no 'write' level and 'none' would not ask).
  - 'outbound'    = something is sent to or shared with another person (invitations, email, sharing,
    RSVPs). Never covered by "allow for this task".
The risk always derives from the arguments here, never from a model-supplied ``risk`` field.
"""
from __future__ import annotations

from typing import Any, Callable

from hub.connectors.google import mailspec, util
from hub.connectors.google.errors import ToolInputError

READ_ONLY = frozenset({
    "gcal_search_events", "gcal_find_free_time", "gtasks_list",
    "gmail_search", "gmail_read", "gdrive_search", "gdrive_read",
    "gcontacts_search",
})
# results that carry third-party-authored text (everything read except pure computation)
TAINTING = READ_ONLY - {"gcal_find_free_time"}

OUTBOUND_ALWAYS = frozenset({"gmail_send", "gmail_reply", "gcal_respond_invite", "gdrive_share"})
WRITE_TOOLS = frozenset({
    "gcal_create_event", "gcal_update_event", "gcal_delete_event", "gcal_respond_invite",
    "gtasks_create", "gtasks_update", "gtasks_complete", "gtasks_delete",
    "gmail_create_draft", "gmail_send", "gmail_reply", "gmail_modify", "gmail_trash",
    "gdrive_create_doc", "gdrive_append_doc", "gdrive_upload", "gdrive_share",
})
GATED_BY_DESIGN = WRITE_TOOLS
# Writes whose card needs a server-side lookup first (see tools.preview): the card shows the real object.
NEEDS_PREVIEW = frozenset({
    "gcal_update_event", "gcal_delete_event", "gcal_respond_invite", "gtasks_update", "gtasks_complete",
    "gtasks_delete", "gmail_reply", "gmail_modify", "gmail_trash", "gdrive_append_doc", "gdrive_share",
})
ALL_TOOLS = READ_ONLY | WRITE_TOOLS
# Fail closed: a tool is auto/read-only ONLY when listed in READ_ONLY; anything else must be a write that
# asks. Every tool is in exactly one set, and every write has an assessment and a card summary.
assert not (READ_ONLY & WRITE_TOOLS), "tool listed as both read-only and write"


def risk_for(tool: str) -> str:
    """'auto' only for explicitly listed reads; everything else (including unknown names) is 'ask'."""
    return "auto" if tool in READ_ONLY else "ask"


def _truthy(v: Any) -> bool:
    return v is True or (isinstance(v, str) and v.strip().lower() in ("true", "yes", "1"))


def _guests(args: dict, key: str) -> list[str]:
    try:
        return util.email_list(args.get(key), key, max_items=20)
    except ToolInputError:
        raw = args.get(key)
        return [str(x) for x in raw] if isinstance(raw, list) else ([str(raw)] if raw else [])


def _short(items: list[str], n: int = 5) -> str:
    return ", ".join(items[:n]) + (f" and {len(items) - n} more" if len(items) > n else "")


def _a_create(args: dict) -> tuple[str, str]:
    g = _guests(args, "attendees")
    if g:
        return "outbound", f"emails calendar invitations to {len(g)} {'person' if len(g) == 1 else 'people'}"
    return "destructive", "adds an event to your Google Calendar (no guests, nobody is notified)"


def _a_update(args: dict) -> tuple[str, str]:
    g = _guests(args, "add_attendees")
    if g or _truthy(args.get("notify_guests")):
        who = f"invites {len(g)} more {'person' if len(g) == 1 else 'people'} and " if g else ""
        return "outbound", f"{who}emails the event's guests about this change"
    return "destructive", "changes an event on your Google Calendar (guests are not emailed)"


def _a_delete(args: dict) -> tuple[str, str]:
    if _truthy(args.get("notify_guests")):
        return "outbound", "deletes a calendar event and emails its guests the cancellation"
    return "destructive", "deletes an event from your Google Calendar (guests are not emailed)"


def _fixed(level: str, reason: str) -> Callable[[dict], tuple[str, str]]:
    return lambda _a: (level, reason)


def _a_mail(args: dict) -> tuple[str, str]:
    try:
        n = len(mailspec.parse(args).recipients)
        who = f"{n} recipient{'' if n == 1 else 's'}"
    except ToolInputError:
        who = "the listed recipients"
    return "outbound", f"SENDS an email as you to {who} (named on the card). A sent email cannot be unsent"


def _a_reply(args: dict) -> tuple[str, str]:
    return "outbound", "SENDS a reply as you to people already on that conversation. A sent email cannot be unsent"


def _a_share(args: dict) -> tuple[str, str]:
    n = len(_guests(args, "emails"))
    return "outbound", f"gives {n} {'person' if n == 1 else 'people'} (named on the card) access to a Google Drive file and emails them"


STATIC_ASSESS: dict[str, Callable[[dict], tuple[str, str]]] = {
    "gcal_create_event": _a_create,
    "gcal_update_event": _a_update,
    "gcal_delete_event": _a_delete,
    "gcal_respond_invite": _fixed("outbound", "sends your RSVP to the event's organizer"),
    "gtasks_create": _fixed("destructive", "adds a task to your Google Tasks"),
    "gtasks_update": _fixed("destructive", "changes a task in your Google Tasks"),
    "gtasks_complete": _fixed("destructive", "marks a task done in your Google Tasks"),
    "gtasks_delete": _fixed("destructive", "deletes a task from your Google Tasks"),
    "gmail_create_draft": _fixed("destructive", "saves a draft in your Gmail (it is NOT sent)"),
    "gmail_send": _a_mail,
    "gmail_reply": _a_reply,
    "gmail_modify": _fixed("destructive", "changes labels on a Gmail message (archive / read / star)"),
    "gmail_trash": _fixed("destructive", "moves a Gmail message to Trash"),
    "gdrive_create_doc": _fixed("destructive", "creates a new Google Doc in your Drive"),
    "gdrive_append_doc": _fixed("destructive", "adds text to the end of a Google Doc"),
    "gdrive_upload": _fixed("destructive", "uploads a new file to your Google Drive"),
    "gdrive_share": _a_share,
}


# ------------------------------------------------------------------ approval-card text
def _row(label: str, value: Any) -> tuple[str, str]:
    return label, "" if value in (None, "") else str(value)


def _when(args: dict) -> str:
    s, e = args.get("start"), args.get("end")
    tz = args.get("timezone")
    return " to ".join(str(x) for x in (s, e) if x) + (f" ({tz})" if tz else "")


def _s_create(a: dict) -> str:
    g = _guests(a, "attendees")
    rows = [_row("Title", a.get("title")), _row("When", _when(a) or "?"), _row("Location", a.get("location")),
            _row("Guests (they will be emailed an invitation)", ", ".join(g))]
    return util.card("Create a calendar event", rows, body_label="Description", body=a.get("description") or None)


def _s_update(a: dict) -> str:
    g = _guests(a, "add_attendees")
    rows = [_row("Event id", a.get("event_id")), _row("New title", a.get("title")), _row("New time", _when(a)),
            _row("New location", a.get("location")),
            _row("Invite these guests (they will be emailed)", ", ".join(g)),
            _row("Email existing guests about this", "yes" if _truthy(a.get("notify_guests")) else "no")]
    return util.card("Change a calendar event", rows, body_label="New description", body=a.get("description") or None)


def _s_delete(a: dict) -> str:
    return util.card("Delete a calendar event", [
        _row("Event id", a.get("event_id")),
        _row("Email guests the cancellation", "yes" if _truthy(a.get("notify_guests")) else "no")])


def _s_respond(a: dict) -> str:
    return util.card("Reply to a calendar invitation (the organizer is emailed your answer)", [
        _row("Event id", a.get("event_id")), _row("Answer", a.get("response")), _row("Comment", a.get("comment"))])


def _s_task(verb: str) -> Callable[[dict], str]:
    def s(a: dict) -> str:
        return util.card(verb, [_row("Task id", a.get("task_id")), _row("Title", a.get("title")),
                                _row("Due", a.get("due")), _row("Notes", a.get("notes")), _row("List", a.get("tasklist"))])
    return s


def _s_draft(a: dict) -> str:
    try:
        m = mailspec.parse(a, for_send=False, require_recipients=False)
    except ToolInputError:
        return util.card("Save an email draft (NOT sent)", [_row("Subject", a.get("subject"))],
                         body_label="Message", body=str(a.get("body") or ""))
    return mailspec.card_text("Save an email draft in Gmail (it will NOT be sent)", m)


def _s_send(a: dict) -> str:
    try:
        m = mailspec.parse(a)
    except ToolInputError:
        return util.card("SEND an email", [_row("To", a.get("to")), _row("Cc", a.get("cc")),
                                           _row("Subject", a.get("subject"))],
                         body_label="Message", body=str(a.get("body") or ""))
    return mailspec.card_text("SEND an email as you", m)


def _s_reply(a: dict) -> str:
    return util.card("SEND a reply as you (recipients and subject are shown below)",
                     [_row("Replying to message id", a.get("message_id")),
                      _row("Reply to everyone on the thread", "yes" if _truthy(a.get("reply_all")) else "no"),
                      _row("Send to the message's Reply-To instead of its sender", "YES" if _truthy(a.get("use_reply_to")) else "no")],
                     body_label="Message", body=str(a.get("body") or ""))


def _s_modify(a: dict) -> str:
    return util.card("Change a Gmail message", [_row("Message id", a.get("message_id")), _row("Action", a.get("action"))])


def _s_trash(a: dict) -> str:
    return util.card("Move a Gmail message to Trash", [_row("Message id", a.get("message_id"))])


def _s_create_doc(a: dict) -> str:
    return util.card("Create a Google Doc", [_row("Title", a.get("title"))], body_label="Text", body=str(a.get("text") or ""))


def _s_append_doc(a: dict) -> str:
    return util.card("Add text to the end of a Google Doc", [_row("Document id", a.get("document_id"))],
                     body_label="Text to add", body=str(a.get("text") or ""))


def _s_upload(a: dict) -> str:
    return util.card("Upload a file to Google Drive", [_row("File name", a.get("name")), _row("Type", a.get("mime_type") or "text/plain")],
                     body_label="Content", body=str(a.get("content") or ""))


def _s_share(a: dict) -> str:
    g = _guests(a, "emails")
    return util.card("SHARE a Google Drive file (these people are emailed and get access)", [
        _row("File id", a.get("file_id")), _row("People", ", ".join(g)), _row("Access", a.get("role") or "reader")])


SUMMARIZE: dict[str, Callable[[dict], str]] = {
    "gcal_create_event": _s_create, "gcal_update_event": _s_update, "gcal_delete_event": _s_delete,
    "gcal_respond_invite": _s_respond,
    "gtasks_create": _s_task("Add a task"), "gtasks_update": _s_task("Change a task"),
    "gtasks_complete": _s_task("Mark a task done"), "gtasks_delete": _s_task("Delete a task"),
    "gmail_create_draft": _s_draft, "gmail_send": _s_send, "gmail_reply": _s_reply,
    "gmail_modify": _s_modify, "gmail_trash": _s_trash,
    "gdrive_create_doc": _s_create_doc, "gdrive_append_doc": _s_append_doc, "gdrive_upload": _s_upload,
    "gdrive_share": _s_share,
}


def summarize(tool: str, args: dict) -> str | None:
    fn = SUMMARIZE.get(tool)
    return fn(args if isinstance(args, dict) else {}) if fn else None


def log_summary(tool: str, args: dict) -> str | None:
    """Redacted one-liner for persisted logs: no recipients' content, no body text."""
    if tool not in WRITE_TOOLS:
        return None
    a = args if isinstance(args, dict) else {}
    bits = [tool]
    if tool in ("gmail_send", "gmail_reply", "gmail_create_draft"):
        n = len(_guests({"x": a.get("to")}, "x")) if a.get("to") else 0
        bits.append(f"{n} recipient(s), {len(str(a.get('body') or ''))} chars")
    return " ".join(bits)


assert set(STATIC_ASSESS) == WRITE_TOOLS, "every write needs a static assessment (and only writes)"
assert set(SUMMARIZE) == WRITE_TOOLS, "every write needs an approval-card summary"
