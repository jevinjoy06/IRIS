"""R2-03 M2 tools: mail drafts and ONE batched approval for bulk push/send.

* ``mail_draft_create`` / ``mail_draft_reply`` / ``mail_drafts_list`` / ``mail_draft_discard``: local draft store.
  Nothing leaves the machine except the (read-only) inbox lookup the reply/verification needs.
* ``mail_drafts_push`` (saves Gmail drafts, NOT sent) and ``mail_batch_send`` (SENDS): each is gated by
  ``hub.agent.risk`` (always asks: outbound / destructive class) and shows ONE card listing every row in full with
  its hash. ``prepare`` freezes ``[{id, hash}]`` into the args before the card is built (the registry hashes the
  args too), ``run`` refuses to do anything without that frozen list, re-checks every row hash, and sends only the
  rows the owner left ticked (``risk.approved_rows()``). Egress: create/list/discard local; reply/push/send cloud.
"""
from __future__ import annotations

import logging

from hub.connectors.google import util
from hub.mail import drafts, unify

log = logging.getLogger("iris.mail")

_PROVIDER = {"type": "string", "enum": ["gmail", "graph"], "description": "Mailbox (default gmail)"}
TOOL_DEFINITIONS = [
    {"type": "function", "function": {
        "name": "mail_draft_create",
        "description": "Write an email draft for the user to review. Stores it locally; nothing is sent. Recipients who "
                       "have not emailed the user recently make it 'unverified' (it can only be sent on its own).",
        "parameters": {"type": "object", "properties": {
            "to": {"type": "array", "items": {"type": "string"}}, "cc": {"type": "array", "items": {"type": "string"}},
            "subject": {"type": "string"}, "body": {"type": "string"}, "provider": _PROVIDER},
            "required": ["to", "subject", "body"]}}},
    {"type": "function", "function": {
        "name": "mail_draft_reply",
        "description": "Write a reply draft to an inbox thread (thread_key from the unified inbox, e.g. 'gmail:abc'). The "
                       "recipient is the person who wrote the thread; nothing is sent.",
        "parameters": {"type": "object", "properties": {
            "thread_key": {"type": "string"}, "body": {"type": "string"}}, "required": ["thread_key", "body"]}}},
    {"type": "function", "function": {
        "name": "mail_drafts_list",
        "description": "List the user's stored mail drafts (status draft/pushed/sent/failed).",
        "parameters": {"type": "object", "properties": {
            "status": {"type": "string", "enum": list(("draft", "pushed", "sending", "sent", "failed", "discarded"))}},
            "required": []}}},
    {"type": "function", "function": {
        "name": "mail_draft_discard",
        "description": "Throw away an unsent draft by id ('discard that draft'); sent mail is never touched. Use mail_drafts_list to find the id.",
        "parameters": {"type": "object", "properties": {"id": {"type": "string"}}, "required": ["id"]}}},
    {"type": "function", "function": {
        "name": "mail_drafts_push",
        "description": "Save drafts into the user's Gmail Drafts folder (NOT sent). ONE approval card lists every draft "
                       "in full; up to 10 per call.",
        "parameters": {"type": "object", "properties": {
            "draft_ids": {"type": "array", "items": {"type": "string"}}}, "required": ["draft_ids"]}}},
    {"type": "function", "function": {
        "name": "mail_batch_send",
        "description": "SEND several verified drafts as the user. ONE approval card lists every email in full with a "
                       "tick box per row; only ticked rows go. A sent email cannot be unsent. Up to 10 per call.",
        "parameters": {"type": "object", "properties": {
            "draft_ids": {"type": "array", "items": {"type": "string"}}}, "required": ["draft_ids"]}}},
]
MAIL_TOOL_NAMES = frozenset(d["function"]["name"] for d in TOOL_DEFINITIONS)
BATCH_TOOLS = frozenset({"mail_drafts_push", "mail_batch_send"})

FETCH = unify.fetch_unified           # tests swap this for a fake inbox


async def _inbox() -> dict:
    try:
        return await FETCH(limit=60)
    except Exception as e:  # noqa: BLE001 - no inbox means "nobody is verified", not a failure
        log.info("inbox lookup failed: %s", type(e).__name__)
        return {"threads": [], "notes": [type(e).__name__]}


def _tainted(out: dict) -> dict:
    return {**out, "untrusted": True, "untrusted_source": "private"}


async def _create(a: dict) -> dict:
    provider = a.get("provider") or "gmail"
    inbox = await _inbox()
    r = drafts.create(provider=provider, to=a.get("to"), cc=a.get("cc"), subject=a.get("subject"), body=a.get("body"),
                      known=drafts.known_addresses(inbox.get("threads") or []), source="model")
    return r


async def _reply(a: dict) -> dict:
    key = str(a.get("thread_key") or "")[:120]
    inbox = await _inbox()
    t = next((x for x in inbox.get("threads") or [] if x.key == key), None)
    if t is None:
        return {"ok": False, "error": "that thread is not in the recent inbox"}
    if t.last_from_me:
        return {"ok": False, "error": "you sent the last message on that thread; nothing to reply to"}
    if not t.newest_message_id:
        return {"ok": False, "error": "could not tell which message to reply to"}
    subj = t.subject if t.subject.lower().startswith("re:") else f"Re: {t.subject}"
    r = drafts.create(provider=t.provider, to=[t.sender_addr], subject=subj, body=a.get("body"), kind="reply",
                      reply_to_message=t.newest_message_id, thread_key=key,
                      known=drafts.known_addresses([t]), source="model")
    return _tainted(r) if r.get("ok") else r


def _list(a: dict) -> dict:
    status = a.get("status")
    return _tainted({"ok": True, "drafts": [drafts.public(d) for d in drafts.list_drafts(status, 50)]})


def _discard(a: dict) -> dict:
    return drafts.discard(str(a.get("id") or ""))


# --------------------------------------------------------------------------- batch gate hooks (used by the registry)
async def prepare(tool: str, args: dict) -> str | None:
    """Freeze the rows the card will show into ``args['frozen']`` (replacing anything the model sent). Returns an
    error text to refuse BEFORE asking, or None."""
    if tool not in BATCH_TOOLS:
        return None
    rows, err, extra = await drafts.freeze_checked(args.get("draft_ids"), send=(tool == "mail_batch_send"))
    if rows is None:
        return err
    args["frozen"] = [{"id": d["id"], "hash": d["hash"], **(extra.get(d["id"]) or {})} for d in rows]
    args["draft_ids"] = [d["id"] for d in rows]
    return None


def _rows_for_card(args: dict) -> list[dict]:
    out = []
    for f in args.get("frozen") or []:
        d = drafts.get(str(f.get("id")))
        if d is not None:
            out.append(d)
    return out


def summarize(tool: str, args: dict) -> str:
    """The WHOLE batch as card text: every recipient, subject and body, with the row hash."""
    send = tool == "mail_batch_send"
    rows = _rows_for_card(args)
    fz = {f.get("id"): f for f in args.get("frozen") or [] if isinstance(f, dict)}
    head = (f"SEND {len(rows)} email{'s' if len(rows) != 1 else ''} as you. One approval; untick any you do not want. "
            "A sent email cannot be unsent." if send else
            f"Save {len(rows)} draft{'s' if len(rows) != 1 else ''} in your Gmail (NOT sent)")
    parts = [head]
    for i, d in enumerate(rows, 1):
        parts.append(f"--- [{i}] id {d['id']}  hash {d['hash'][:12]}  ({d['kind']}, {d['provider']}"
                     f"{'' if d['verified'] else ', UNVERIFIED recipient'})")
        ex = fz.get(d["id"]) or {}
        subject = ex.get("plan_subject") or d["subject"]
        to = ex.get("plan_to") or d["to"]
        extra_rows = [("Note", w) for w in ex.get("warnings", [])]
        parts.append(util.card("", [("To", ", ".join(to)), ("Cc", ", ".join(d["cc"])),
                                    ("Subject (as it will be sent)", subject)] + extra_rows,
                               body_label="Message", body=d["body"]).lstrip("\n"))
    return "\n".join(parts)


def preview(tool: str, args: dict) -> dict | None:
    rows = _rows_for_card(args)
    fz = {f.get("id"): f for f in args.get("frozen") or [] if isinstance(f, dict)}
    return {"verified": True, "kind": "mail_batch", "action": "send" if tool == "mail_batch_send" else "push",
            "rows": drafts.card_rows(rows, fz)} if rows else None


def log_summary(tool: str, args: dict) -> str:
    return f"{tool} {len(args.get('frozen') or args.get('draft_ids') or [])} draft(s)"


def assess(tool: str, args: dict) -> tuple[str, str]:
    n = len(args.get("draft_ids") or []) if isinstance(args.get("draft_ids"), list) else 0
    if tool == "mail_batch_send":
        return "outbound", f"SENDS {n} email{'s' if n != 1 else ''} as you (every one is shown in full). Cannot be unsent"
    return "destructive", f"saves {n} draft{'s' if n != 1 else ''} in your Gmail (they are NOT sent)"


async def _batch(tool: str, a: dict) -> dict:
    from hub.agent import risk
    frozen = a.get("frozen")
    if not isinstance(frozen, list) or not frozen:
        return {"ok": False, "error": f"{tool} runs only after the approval card; nothing was done"}
    scope = risk.current_scope()
    return await drafts.run_batch(frozen, risk.approved_rows(), send=(tool == "mail_batch_send"),
                                  task_id=getattr(scope, "task_id", None))


async def run(name: str, args: dict, origin_device_id: str | None = None) -> dict:
    a = args if isinstance(args, dict) else {}
    try:
        if name == "mail_draft_create":
            return await _create(a)
        if name == "mail_draft_reply":
            return await _reply(a)
        if name == "mail_drafts_list":
            return _list(a)
        if name == "mail_draft_discard":
            return _discard(a)
        if name in BATCH_TOOLS:
            return await _batch(name, a)
    except Exception as e:  # noqa: BLE001 - a clean error for the model, never a crash
        log.warning("%s failed: %s", name, type(e).__name__)
        return {"ok": False, "error": f"{name} failed ({type(e).__name__})"}
    return {"ok": False, "error": f"unknown tool: {name}"}
