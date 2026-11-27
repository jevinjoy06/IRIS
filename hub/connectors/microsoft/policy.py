"""Risk policy for every Microsoft tool: which are read-only, which always ask, and the approval card text.

Rules (user decision: writes are wanted, every write ASKS first):
  * READ tools never ask, but their results are third-party text and taint the session ('private'/strict).
  * Every WRITE tool returns a non-'none' risk, so the confirmation card appears whether or not the
    session is tainted. Outbound sends (mail send/reply/forward, invitations, responses, sharing) are
    'outbound'; changes/deletes are 'destructive'.
  * The card is built from ``inputs.*`` (the same normalizers the executor uses). It starts with a
    VERIFIED PREVIEW block (what IRIS itself checked: action, recipients, attendees, audience, sanitized
    single-line subject/title/path), then ``UNVERIFIED_MARK`` and the model-supplied free text (body, notes,
    file content) labelled as such. Single-line fields have control/bidi characters stripped so model text
    cannot pose as the verified block. If the card cannot show it all (registry card limit) the call is refused.
  * Persisted sinks (activity, confirm log, hub.log) get the redacted ``reason`` (counts, never addresses)
    and ``log_summary`` (counts and lengths only). Full addresses appear on the LIVE card only.
  * Any ``ms_*`` tool not listed here fails closed: outbound + asks.
"""
from __future__ import annotations

import hashlib
import json
import time

from hub import text_safety
from hub.connectors.microsoft import inputs as inp

PREFIX = "ms_"
VERIFIED_HEAD = "VERIFIED PREVIEW (checked by IRIS)"
UNVERIFIED_MARK = "--- Text written by the assistant (not verified by IRIS) ---"

READ_TOOLS = frozenset({
    "ms_mail_search", "ms_mail_read",
    "ms_cal_list", "ms_cal_find_times", "ms_cal_free_busy",
    "ms_todo_lists", "ms_todo_tasks",
    "ms_drive_list", "ms_drive_search", "ms_drive_read",
    "ms_contacts_search",
})
WRITE_TOOLS = frozenset({
    "ms_mail_draft", "ms_mail_send", "ms_mail_reply", "ms_mail_forward", "ms_mail_update", "ms_mail_delete",
    "ms_cal_create", "ms_cal_update", "ms_cal_delete", "ms_cal_respond",
    "ms_todo_create", "ms_todo_update", "ms_todo_delete",
    "ms_drive_write", "ms_drive_share",
})
ALL_TOOLS = READ_TOOLS | WRITE_TOOLS

# Approval record: what the card showed / what the user approved for ONE exact call (keyed by a hash of the
# tool + its arguments, so two different replies to the same message never share a record). Filled by
# tools.prepare_card BEFORE the card is built; consumed (pop) by the executor. Bounded, short-lived.
_CTX: dict[str, tuple[float, dict]] = {}
_CTX_TTL = 300.0
_CTX_MAX = 64


def ctx_key(tool: str, args: dict) -> str:
    raw = json.dumps(args, sort_keys=True, default=str)
    return f"{tool}:{hashlib.sha256(raw.encode()).hexdigest()[:32]}"


def set_ctx(tool: str, args: dict, ctx: dict) -> None:
    now = time.monotonic()
    for k in [k for k, (t, _) in _CTX.items() if now - t > _CTX_TTL]:
        _CTX.pop(k, None)
    while len(_CTX) >= _CTX_MAX:
        _CTX.pop(next(iter(_CTX)))
    _CTX[ctx_key(tool, args)] = (now, ctx)


def get_ctx(tool: str, args: dict) -> dict | None:
    hit = _CTX.get(ctx_key(tool, args))
    if hit and time.monotonic() - hit[0] <= _CTX_TTL:
        return hit[1]
    return None


def pop_ctx(tool: str, args: dict) -> dict | None:
    hit = _CTX.pop(ctx_key(tool, args), None)
    if hit and time.monotonic() - hit[0] <= _CTX_TTL:
        return hit[1]
    return None


def clear_ctx() -> None:
    _CTX.clear()


def is_ms_tool(tool: str) -> bool:
    return tool.startswith(PREFIX)


# ------------------------------------------------------------------ card building

def _card(action: str, verified: list[str], free: list[tuple[str, str]] | None = None) -> str:
    out = [VERIFIED_HEAD, f"Action: {action}", *[v for v in verified if v]]
    free = [(k, v) for k, v in (free or []) if v]
    if free:
        out.append(UNVERIFIED_MARK)
        out += [f"{label}:\n{text}" if "\n" in text else f"{label}: {text}" for label, text in free]
    return text_safety.escape("\n".join(out))     # hidden/bidi/control characters show as <U+XXXX>, never raw


def _list(label: str, values: list[str]) -> str:
    return f"{label}: {', '.join(values)}" if values else ""


def _target(tool: str, args: dict) -> str:
    ctx = get_ctx(tool, args) or {}
    desc = ctx.get("describe")
    if desc:
        return f"Target: {inp.clean_line(desc, 400)}"
    return f"Target id: {inp.clean_line(args.get('id') or args.get('path') or '?', 80)} (details unavailable)"


def _msg_card(action: str, m: dict) -> str:
    return _card(action, [_list("To", m["to"]), _list("Cc", m["cc"]), _list("Bcc", m["bcc"]),
                          f"Subject: {inp.clean_line(m['subject'], inp.MAX_SUBJECT)}"],
                 [(f"Body ({len(m['body'])} chars)", m["body"])])


def _card_reply(a: dict) -> str:
    oid = inp.object_id(a.get("id"))
    body = inp.body_text(a.get("body"), "body", required=True)
    ctx = get_ctx("ms_mail_reply", a) or {}
    every = bool(a.get("reply_all"))
    to = ctx.get("reply_all_to" if every else "reply_to")
    bad = False
    if to:
        try:
            to = [inp.email(x, "recipient") for x in to]
        except inp.InputError:
            to, bad = None, True
    to_line = (f"To: {', '.join(inp.clean_line(x, 254) for x in to)}" if to else
               "To: UNVERIFIABLE - a recipient on the original thread is not a plain valid address; "
               "this will be refused" if bad else
               "To: UNKNOWN - could not look up the recipients; this will be refused")
    return _card(f"SEND {'REPLY-ALL' if every else 'REPLY'} from your Microsoft account (cannot be unsent)",
                 [to_line,
                  f"In reply to: {inp.clean_line(ctx['describe'], 400)}" if ctx.get("describe") else f"Message id: {oid[:60]}"],
                 [(f"Body ({len(body)} chars)", body)])


def _card_forward(a: dict) -> str:
    oid = inp.object_id(a.get("id"))
    to = inp.emails(a.get("to"), "to", required=True)
    comment = inp.body_text(a.get("comment"), "comment")
    ctx = get_ctx("ms_mail_forward", a) or {}
    return _card("FORWARD EMAIL (the whole original message, with attachments, goes to these people; cannot be unsent)",
                 [_list("To", to),
                  f"Forwarding: {inp.clean_line(ctx['describe'], 400)}" if ctx.get("describe") else f"Message id: {oid[:60]}"],
                 [(f"Your note ({len(comment)} chars)", comment)])


def _card_mail_update(a: dict) -> str:
    action = inp.clean_line(a.get("action"), 30)
    extra = f" to folder {inp.clean_line(a.get('folder'), 60)}" if action == "move" else ""
    return _card(f"CHANGE EMAIL: {action}{extra}", [_target("ms_mail_update", a)])


def _card_cal_create(a: dict) -> str:
    tz = inp.tzname(a.get("timezone"))
    s, e = inp.when(a.get("start"), "start", tz), inp.when(a.get("end"), "end", tz)
    att = inp.emails(a.get("attendees"), "attendees")
    return _card("CREATE CALENDAR EVENT" + (" and EMAIL INVITATIONS" if att else ""),
                 [f"Title: {inp.clean_line(inp.text(a.get('subject'), 'subject', required=True, limit=inp.MAX_TITLE), 255)}",
                  f"When: {s['dateTime']} to {e['dateTime']} ({s['timeZone']}/{e['timeZone']})",
                  f"Where: {inp.clean_line(inp.text(a.get('location'), 'location', limit=200), 200)}" if a.get("location") else "",
                  f"Invitations will be EMAILED to: {', '.join(att)}" if att else "",
                  "Online meeting: yes" if a.get("online_meeting") else ""],
                 [("Notes", inp.body_text(a.get("body")))])


def _card_cal_update(a: dict) -> str:
    tz = inp.tzname(a.get("timezone"))
    ver = [_target("ms_cal_update", a)]
    if a.get("subject") is not None:
        ver.append(f"New title: {inp.clean_line(inp.text(a.get('subject'), 'subject', limit=inp.MAX_TITLE), 255)}")
    if a.get("start") is not None:
        ver.append(f"New start: {inp.when(a.get('start'), 'start', tz)['dateTime']} ({tz})")
    if a.get("end") is not None:
        ver.append(f"New end: {inp.when(a.get('end'), 'end', tz)['dateTime']} ({tz})")
    if a.get("location") is not None:
        ver.append(f"New location: {inp.clean_line(inp.text(a.get('location'), 'location', limit=200), 200)}")
    if a.get("attendees") is not None:
        ver.append("Attendee list becomes: " + (", ".join(inp.emails(a.get("attendees"), "attendees")) or "(nobody)"))
    notify = "and EMAIL UPDATES to attendees" if a.get("attendees") is not None else "(existing attendees are notified)"
    return _card(f"CHANGE CALENDAR EVENT {notify}", ver,
                 [("New notes", inp.body_text(a.get("body")) if a.get("body") is not None else "")])


def _card_cal_delete(a: dict) -> str:
    return _card("DELETE CALENDAR EVENT (attendees, if any, get a cancellation)", [_target("ms_cal_delete", a)],
                 [("Cancellation note", inp.text(a.get("comment"), "comment", limit=500, multiline=True))])


def _card_cal_respond(a: dict) -> str:
    resp = inp.clean_line(a.get("response"), 30)
    send = a.get("send_response", True) is not False
    return _card(f"RESPOND TO CALENDAR INVITE: {resp}" + (" (the organizer is emailed your answer)" if send else " (no email sent)"),
                 [_target("ms_cal_respond", a)],
                 [("Comment", inp.text(a.get("comment"), "comment", limit=1000, multiline=True))])


def _card_todo_create(a: dict) -> str:
    return _card("CREATE TO DO TASK",
                 [f"Title: {inp.clean_line(inp.text(a.get('title'), 'title', required=True, limit=inp.MAX_TITLE), 255)}",
                  f"Due: {inp.clean_line(a.get('due'), 40)}" if a.get("due") else ""],
                 [("Notes", inp.body_text(a.get("body")))])


def _card_todo_update(a: dict) -> str:
    ver = [_target("ms_todo_update", a)]
    for k in ("title", "status", "due", "importance"):
        if a.get(k) is not None:
            ver.append(f"{k}: {inp.clean_line(inp.text(a.get(k), k, limit=inp.MAX_TITLE), 255)}")
    return _card("CHANGE TO DO TASK", ver, [("Notes", inp.body_text(a.get("body")) if a.get("body") is not None else "")])


def _card_drive_write(a: dict) -> str:
    path = inp.drive_path(a.get("path"))
    mode = str(a.get("mode") or "create")
    content = a.get("content")
    if not isinstance(content, str):
        raise inp.InputError("content must be text")
    n = len(content.encode("utf-8"))
    if n > inp.MAX_FILE_WRITE_BYTES:
        raise inp.InputError(f"content is {n} bytes; max {inp.MAX_FILE_WRITE_BYTES // 1024} KB")
    verb = {"create": "CREATE NEW FILE (fails if it exists)", "overwrite": "REPLACE EXISTING FILE CONTENT",
            "append": "APPEND TO FILE"}.get(mode)
    if verb is None:
        raise inp.InputError("mode must be create, overwrite or append")
    return _card(f"{verb} in your OneDrive", [f"Path: /{inp.clean_line(path, 400)}"],
                 [(f"Content ({len(content)} chars)", content)])


def _card_drive_share(a: dict) -> str:
    aud = a.get("audience")
    role = inp.clean_line(a.get("role") or "view", 10)
    if aud == "organization":
        who = "EVERYONE IN YOUR ORGANIZATION who has the link (not anonymous)"
    else:
        who = ", ".join(inp.emails(aud, "audience", required=True)) + " (named people; they are emailed)"
    ctx = get_ctx("ms_drive_share", a) or {}
    item = ctx.get("describe") or a.get("id") or a.get("path")          # id wins over path, like the executor
    return _card(f"SHARE ONEDRIVE ITEM ({role} access)",
                 [f"Item: {inp.clean_line(item, 400)}", f"Audience: {who}"],
                 [("Message", inp.text(a.get("message"), "message", limit=500, multiline=True))])


def summarize(tool: str, args: dict) -> str:
    """The LIVE approval card text. Verified preview first; model-supplied text after, labelled."""
    args = args if isinstance(args, dict) else {}
    builders = {
        "ms_mail_send": lambda a: _msg_card("SEND EMAIL from your Microsoft account (cannot be unsent)", inp.message(a)),
        "ms_mail_draft": lambda a: _msg_card("SAVE DRAFT in Outlook (not sent)",
                                             inp.message(a, need_to=False, need_subject=False, need_body=False)),
        "ms_mail_reply": _card_reply,
        "ms_mail_forward": _card_forward,
        "ms_mail_update": _card_mail_update,
        "ms_mail_delete": lambda a: _card("MOVE EMAIL TO DELETED ITEMS", [_target("ms_mail_delete", a)]),
        "ms_cal_create": _card_cal_create,
        "ms_cal_update": _card_cal_update,
        "ms_cal_delete": _card_cal_delete,
        "ms_cal_respond": _card_cal_respond,
        "ms_todo_create": _card_todo_create,
        "ms_todo_update": _card_todo_update,
        "ms_todo_delete": lambda a: _card("DELETE TO DO TASK", [_target("ms_todo_delete", a)]),
        "ms_drive_write": _card_drive_write,
        "ms_drive_share": _card_drive_share,
    }
    fn = builders.get(tool)
    try:
        if fn is None:
            return f"{tool} {json.dumps(args, default=str, ensure_ascii=True)}"
        return fn(args)
    except inp.InputError as e:
        return f"INVALID REQUEST ({inp.clean_line(e, 200)}) - nothing will be sent"
    except Exception:  # noqa: BLE001 - a card builder must never raise into the gate
        return f"{tool} (details unavailable)"


def log_summary(tool: str, args: dict) -> str:
    """What may be persisted/logged: no bodies, no content, no addresses; counts and lengths only."""
    args = args if isinstance(args, dict) else {}
    parts = [tool]
    for k in ("to", "cc", "bcc", "attendees"):
        if args.get(k):
            parts.append(f"{k}={_count(args, k)}")
    if args.get("audience"):
        parts.append("audience=organization" if args.get("audience") == "organization" else f"audience={_count(args, 'audience')}")
    for k in ("subject", "title", "body", "content", "comment", "message", "path"):
        v = args.get(k)
        if isinstance(v, str) and v:
            parts.append(f"{k}_chars={len(v)}")
    return " ".join(parts)


def _count(args: dict, k: str) -> str:
    try:
        return str(len(inp.emails(args.get(k), k)))
    except inp.InputError:
        return "?"


def loggable_args(args: dict) -> dict:
    """Arguments safe for activity records: free text and addresses are replaced by lengths/counts."""
    out = {}
    for k, v in (args if isinstance(args, dict) else {}).items():
        if k in ("to", "cc", "bcc", "attendees", "audience", "emails") and v != "organization":
            out[k] = f"[{_count(args, k)} addresses]"
        elif k in ("body", "content", "comment", "message", "notes", "subject", "title") and isinstance(v, str):
            out[k] = f"[{len(v)} chars]"
        else:
            out[k] = v
    return out


# ------------------------------------------------------------------ risk

def _n(args: dict, *keys: str) -> int:
    total = 0
    for k in keys:
        try:
            total += len(inp.emails(args.get(k), k))
        except inp.InputError:
            pass
    return total


def _people(n: int) -> str:
    return f"{n} recipient{'s' if n != 1 else ''}"


def assess(tool: str, args: dict) -> tuple[str, str]:
    """(risk, reason). Reads: ('none', ''). Every write asks; anything unknown fails closed. Reasons are
    persisted, so they carry counts, never addresses."""
    args = args if isinstance(args, dict) else {}
    if tool in READ_TOOLS:
        return "none", ""
    if tool not in WRITE_TOOLS:
        return "outbound", "unclassified Microsoft tool - needs your approval"
    if tool == "ms_mail_send":
        return "outbound", f"sends an email as you to {_people(_n(args, 'to', 'cc', 'bcc'))} through Microsoft 365"
    if tool == "ms_mail_reply":
        return "outbound", "sends a reply as you through Microsoft 365" + (" to everyone on the thread" if args.get("reply_all") else "")
    if tool == "ms_mail_forward":
        return "outbound", f"forwards an email (with attachments) to {_people(_n(args, 'to'))}, as you"
    if tool == "ms_mail_draft":
        return "outbound", "saves a new draft in your Outlook (nothing is sent)"
    if tool == "ms_mail_update":
        return "destructive", "changes an email in your mailbox"
    if tool == "ms_mail_delete":
        return "destructive", "moves an email to Deleted Items"
    if tool == "ms_cal_create":
        n = _n(args, "attendees")
        if n:
            return "outbound", f"creates an event and emails invitations to {n} attendee{'s' if n != 1 else ''}"
        return "outbound", "adds an event to your Microsoft calendar"
    if tool == "ms_cal_update":
        return "destructive", "changes a calendar event (attendees are notified)"
    if tool == "ms_cal_delete":
        return "destructive", "deletes a calendar event (attendees get a cancellation)"
    if tool == "ms_cal_respond":
        if args.get("send_response", True) is False:
            return "destructive", "changes your answer to a calendar invite"
        return "outbound", "emails your answer to the meeting organizer"
    if tool == "ms_todo_create":
        return "outbound", "adds a task to Microsoft To Do"
    if tool in ("ms_todo_update", "ms_todo_delete"):
        return "destructive", "changes your Microsoft To Do tasks"
    if tool == "ms_drive_write":
        mode = str(args.get("mode") or "create")
        if mode in ("overwrite", "append"):
            return "destructive", f"{mode}s the content of a OneDrive file"
        return "outbound", "creates a new file in your OneDrive"
    if tool == "ms_drive_share":
        if args.get("audience") == "organization":
            return "outbound", "gives everyone in your organization access to a OneDrive item"
        return "outbound", f"gives {_people(_n(args, 'audience'))} access to a OneDrive item"
    return "outbound", "writes to your Microsoft account"        # unreachable; fail closed


TAINT_SOURCE = "private"
