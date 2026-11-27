"""Gmail: search/read (untrusted text), drafts, send, reply, label/archive/mark-read, trash."""
from __future__ import annotations

import re
from datetime import datetime, timezone
from email.utils import getaddresses

from hub.connectors.google import config as cfg
from hub.connectors.google import mailspec, util
from hub.connectors.google.account import GoogleAccount
from hub.connectors.google.errors import ApiFailure, ToolInputError
from hub.integrations import gmail as _legacy      # snippet/body helpers shared with the read-only integration

_MID = re.compile(r"^[A-Za-z0-9_\-]{1,64}$")
BASE = "/users/me"
ACTIONS = {
    "archive": ([], ["INBOX"]), "mark_read": ([], ["UNREAD"]), "mark_unread": (["UNREAD"], []),
    "star": (["STARRED"], []), "unstar": ([], ["STARRED"]),
}


def check_id(message_id: object) -> str:
    if not isinstance(message_id, str) or not _MID.match(message_id):
        raise ToolInputError("'message_id' is required (take it from gmail_search or email_search).")
    return message_id


def search(acct: GoogleAccount, query: str, limit: int) -> list[dict]:
    refs = acct.paged("gmail", f"{BASE}/messages", params={"q": query, "maxResults": min(100, limit)},
                      items_key="messages", limit=limit, capability="gmail_read")
    out = []
    for r in refs:
        m = acct.request("gmail", "GET", f"{BASE}/messages/{r['id']}",
                         params={"format": "metadata", "metadataHeaders": ["From", "Subject", "Date"]},
                         capability="gmail_read")
        out.append(_legacy.normalize_message(m))
    return out


def read(acct: GoogleAccount, message_id: str) -> dict:
    m = acct.request("gmail", "GET", f"{BASE}/messages/{check_id(message_id)}", params={"format": "full"},
                     capability="gmail_read")
    out = _legacy.normalize_message(m, include_body=True)
    h = _legacy._headers(m)
    out["to"], out["cc"] = h.get("to", ""), h.get("cc", "")
    out["body"] = util.cap(out.get("body", ""), cfg.MAX_TEXT_CHARS)
    return out


def _headers(acct: GoogleAccount, message_id: str) -> dict:
    m = acct.request("gmail", "GET", f"{BASE}/messages/{check_id(message_id)}",
                     params={"format": "metadata",
                             "metadataHeaders": ["From", "To", "Cc", "Reply-To", "Subject", "Message-ID", "References", "Date"]},
                     capability="gmail_read")
    return {"h": _legacy._headers(m), "thread": m.get("threadId", ""), "id": m.get("id", message_id)}


def _addrs(*values: str) -> list[str]:
    return [a for _, a in getaddresses([v for v in values if v]) if a]


def reply_plan(acct: GoogleAccount, args: dict, *, my_email: str = "") -> tuple[mailspec.Mail, dict]:
    """Work out who a reply goes to (only people already on the original message) and its text."""
    info = _headers(acct, args.get("message_id"))
    h = info["h"]
    reply_all = args.get("reply_all") in (True, "true", "yes")
    from email.utils import parseaddr
    f_name, f_addr = parseaddr(h.get("from", ""))
    rt_addr = parseaddr(h.get("reply-to", ""))[1]
    warnings: list[str] = []
    # Default: reply to the From address. A different Reply-To is attacker-controllable, so it is never
    # followed silently: only on explicit ``use_reply_to`` (and then the card says so loudly).
    if rt_addr and rt_addr.lower() != f_addr.lower():
        if args.get("use_reply_to") in (True, "true", "yes"):
            f_addr = rt_addr
            warnings.append(f"REPLY GOES TO a different address than the sender: the message was sent from "
                            f"{parseaddr(h.get('from', ''))[1]} but asks for replies at {rt_addr}.")
        else:
            warnings.append(f"This message asks for replies at {rt_addr}, which differs from its sender "
                            f"{f_addr}. IRIS replies to the sender and ignores that Reply-To.")
    if "@" in f_name and f_name.strip().lower() != parseaddr(h.get("from", ""))[1].lower():
        warnings.append(f"WARNING: the sender's display name looks like an address ({util.oneline(f_name, 80)}) "
                        f"but the real address is {parseaddr(h.get('from', ''))[1]}. Possible spoofing.")
    to = [f_addr] if f_addr else []
    cc: list[str] = []
    if reply_all:
        mine = my_email.lower()
        for a in _addrs(h.get("to", ""), h.get("cc", "")):
            if a.lower() != mine and a.lower() not in [x.lower() for x in to + cc]:
                cc.append(a)
    if not to:
        raise ToolInputError("The original message has no sender address to reply to.")
    if len(to) + len(cc) > cfg.MAX_SEND_RECIPIENTS:
        raise ToolInputError(f"Replying to everyone would address {len(to) + len(cc)} people (limit "
                             f"{cfg.MAX_SEND_RECIPIENTS}). Reply to the sender only, or write a new message.")
    subj = h.get("subject", "") or "(no subject)"
    subj = subj if re.match(r"(?i)^re:", subj) else "Re: " + subj
    subj = re.sub(r"[\r\n]+", " ", subj)[:300]
    mail = mailspec.parse({"to": to, "cc": cc, "subject": subj, "body": args.get("body")})
    return mail, {"warnings": warnings, "thread": info["thread"], "message_id": h.get("message-id", ""), "references": h.get("references", ""),
                  "original_from": h.get("from", ""), "original_subject": h.get("subject", "")}


def _check_send_budget(acct: GoogleAccount) -> str:
    today = datetime.fromtimestamp(acct.clock(), tz=timezone.utc).date().isoformat()
    if acct.state.sends_today(today) >= cfg.MAX_SENDS_PER_DAY:
        raise ApiFailure(f"Daily send limit reached ({cfg.MAX_SENDS_PER_DAY} messages per day). Try again tomorrow.")
    return today


def send(acct: GoogleAccount, args: dict) -> dict:
    mail = mailspec.parse(args)
    today = _check_send_budget(acct)
    raw = mailspec.build_raw(mail)
    mailspec.verify(raw, mail)
    res = acct.request("gmail", "POST", f"{BASE}/messages/send", json_body={"raw": raw}, capability="gmail_send")
    acct.state.record_send(today)
    return {"sent": True, "id": res.get("id"), "to": list(mail.to), "cc": list(mail.cc), "subject": mail.subject}


def reply(acct: GoogleAccount, args: dict) -> dict:
    my = (acct.status().get("account") or "")
    mail, meta = reply_plan(acct, args, my_email=my)
    today = _check_send_budget(acct)
    raw = mailspec.build_raw(mail, in_reply_to=meta["message_id"], references=meta["references"])
    mailspec.verify(raw, mail)
    body: dict = {"raw": raw}
    if meta["thread"]:
        body["threadId"] = meta["thread"]
    res = acct.request("gmail", "POST", f"{BASE}/messages/send", json_body=body, capability="gmail_send")
    acct.state.record_send(today)
    return {"sent": True, "id": res.get("id"), "to": list(mail.to), "cc": list(mail.cc), "subject": mail.subject}


def create_draft(acct: GoogleAccount, args: dict) -> dict:
    mail = mailspec.parse(args, for_send=False, require_recipients=False)
    raw = mailspec.build_raw(mail)
    res = acct.request("gmail", "POST", f"{BASE}/drafts", json_body={"message": {"raw": raw}}, capability="gmail_draft")
    return {"draft_id": res.get("id"), "saved": True, "sent": False, "to": list(mail.to), "subject": mail.subject}


def modify(acct: GoogleAccount, args: dict) -> dict:
    action = str(args.get("action") or "").strip().lower()
    if action not in ACTIONS:
        raise ToolInputError(f"'action' must be one of: {', '.join(ACTIONS)}.")
    add, remove = ACTIONS[action]
    acct.request("gmail", "POST", f"{BASE}/messages/{check_id(args.get('message_id'))}/modify",
                 json_body={"addLabelIds": add, "removeLabelIds": remove}, capability="gmail_modify")
    return {"message_id": args["message_id"], "action": action}


def trash(acct: GoogleAccount, args: dict) -> dict:
    acct.request("gmail", "POST", f"{BASE}/messages/{check_id(args.get('message_id'))}/trash", capability="gmail_modify")
    return {"message_id": args["message_id"], "trashed": True, "note": "It stays in Trash for 30 days."}


def describe(acct: GoogleAccount, message_id: str) -> str:
    h = _headers(acct, message_id)["h"]
    return f"Message from {util.oneline(h.get('from', '?'))}, subject \"{util.oneline(h.get('subject', '(no subject)'))}\""
