"""R2-03 M2: mail drafts, verified recipients, and the batched send/push.

Drafts live in the ``mail_drafts`` table (owner data, hub DB via ``memory._connect``). Nothing here sends by itself:
``run_batch`` is called only by the gated tools in ``hub/tools/mail_tools.py`` AFTER the owner approved a batch
card, and each row is checked against the hash that card showed.

Rules (the plan's "connector contract" for bulk mail):
* Recipient verification. A reply goes only to the person who wrote the thread (taken from the provider's thread,
  never from model text). A NEW message is "verified" only when every recipient has written to the owner recently
  (``known`` addresses from the unified inbox). Unverified rows are never part of a batch; they stay drafts for the
  normal one-message send card.
* Args frozen and hashed: ``row_hash`` is SHA-256 over provider, kind, reply target, recipients, subject and body.
  The card shows it; at execution a changed row is refused.
* Exactly once: a row moves ``draft -> sending`` atomically before the provider call, so a replayed approval finds
  nothing left to send. A provider failure marks the row ``failed``; it is never retried silently.
* Per-task write cap (``TASK_SEND_CAP``) and per-batch cap (``MAX_BATCH_ROWS``); unticked rows are never sent.
* Model-written text is untrusted data: sanitised and length-capped on the way in.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import sqlite3
import time
import uuid
from typing import Any, Awaitable, Callable

from hub import memory
from hub.mail.unify import Thread, clean

log = logging.getLogger("iris.mail")

MAX_BATCH_ROWS = 10
TASK_SEND_CAP = 10
MAX_BODY = 20000
MAX_RECIPIENTS = 10
_EMAIL = re.compile(r"^[^@\s<>,;\"']{1,64}@[A-Za-z0-9.-]{1,190}\.[A-Za-z]{2,24}$")
_BIDI = re.compile("[​-‏‪-‮⁦-⁩﻿  ]")

_SCHEMA = """CREATE TABLE IF NOT EXISTS mail_drafts (
    id TEXT PRIMARY KEY, provider TEXT NOT NULL, kind TEXT NOT NULL, reply_to_message TEXT NOT NULL DEFAULT '',
    thread_key TEXT NOT NULL DEFAULT '', to_json TEXT NOT NULL, cc_json TEXT NOT NULL DEFAULT '[]',
    subject TEXT NOT NULL, body TEXT NOT NULL, verified INTEGER NOT NULL DEFAULT 0, note TEXT NOT NULL DEFAULT '',
    source TEXT NOT NULL DEFAULT 'owner', status TEXT NOT NULL DEFAULT 'draft', provider_ref TEXT NOT NULL DEFAULT '',
    error TEXT NOT NULL DEFAULT '', created REAL NOT NULL, updated REAL NOT NULL)"""

_task_sent: dict[str, int] = {}          # task id -> rows sent in this process (cap per task)


def _conn() -> sqlite3.Connection:
    c = memory._connect()
    c.execute(_SCHEMA)
    return c


def addr(raw: Any) -> str | None:
    """One normalised email address, or None. No display names, no lists, no control/bidi characters."""
    s = _BIDI.sub("", str(raw or "")).strip().lower()
    return s if _EMAIL.match(s) and not re.search(r"[\x00-\x1f\x7f]", s) else None


def _addrs(raw: Any) -> tuple[list[str], list[str]]:
    """(valid unique addresses, rejected inputs) from a list or a comma-separated string."""
    items = raw if isinstance(raw, list) else [p for p in str(raw or "").split(",") if p.strip()]
    ok: list[str] = []
    bad: list[str] = []
    for it in items[:MAX_RECIPIENTS * 2]:
        a = addr(it)
        if a is None:
            bad.append(clean(it, 60))
        elif a not in ok:
            ok.append(a)
    return ok, bad


def row_hash(d: dict) -> str:
    """SHA-256 of everything that would be sent. The card shows it and execution re-checks it."""
    blob = json.dumps([d["provider"], d["kind"], d["reply_to_message"], list(d["to"]), list(d["cc"]),
                       d["subject"], d["body"]], ensure_ascii=True, separators=(",", ":"))
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def _row(r: sqlite3.Row | None) -> dict | None:
    if r is None:
        return None
    d = dict(r)
    d["to"], d["cc"] = json.loads(d.pop("to_json")), json.loads(d.pop("cc_json"))
    d["verified"] = bool(d["verified"])
    d["hash"] = row_hash(d)
    return d


def public(d: dict) -> dict:
    """What lists and the model see (a short preview; cards show the whole body)."""
    return {"id": d["id"], "provider": d["provider"], "kind": d["kind"], "to": d["to"], "cc": d["cc"],
            "subject": d["subject"], "preview": d["body"][:200], "verified": d["verified"], "status": d["status"],
            "note": d["note"], "hash": d["hash"][:12], "source": d["source"]}


# --------------------------------------------------------------------------- create / read
def known_addresses(threads: list[Thread], owner: tuple[str, ...] = ()) -> set[str]:
    """Addresses of people who wrote to the owner (from the unified inbox); the owner's own are never 'known'."""
    mine = {a for a in (addr(x) for x in owner) if a}
    return {a for t in threads if (a := addr(t.sender_addr)) and a not in mine}


def create(*, provider: str, to: Any, subject: Any, body: Any, cc: Any = None, kind: str = "new",
           reply_to_message: str = "", thread_key: str = "", known: set[str] | None = None,
           source: str = "owner", now: float | None = None) -> dict:
    """Store a draft. ``known``: addresses that have written to the owner (None -> nobody, so unverified)."""
    if provider not in ("gmail", "graph") or kind not in ("new", "reply"):
        return {"ok": False, "error": "provider must be gmail or graph, kind new or reply"}
    tos, bad = _addrs(to)
    ccs, bad_cc = _addrs(cc)
    if bad or bad_cc:
        return {"ok": False, "error": "not valid email addresses: " + ", ".join((bad + bad_cc)[:5])}
    if not tos:
        return {"ok": False, "error": "a draft needs at least one recipient in 'to'"}
    ccs = [c for c in ccs if c not in tos]
    if len(tos) + len(ccs) > MAX_RECIPIENTS:
        return {"ok": False, "error": f"at most {MAX_RECIPIENTS} recipients per message"}
    subj = clean(subject, 300)
    text = _BIDI.sub("", str(body or "")).replace("\r\n", "\n").replace("\r", "\n")
    text = re.sub(r"[\x00-\x08\x0b-\x1f\x7f]", "", text).strip()
    if not subj or not text:
        return {"ok": False, "error": "a draft needs a subject and a body"}
    if len(text) > MAX_BODY:
        return {"ok": False, "error": f"the body is too long ({len(text)} characters; the limit is {MAX_BODY})"}
    known = known or set()
    verified = (kind == "reply" and not ccs) or (kind == "new" and all(a in known for a in tos + ccs))
    note = "" if verified else "a recipient has not written to you recently; read it and send it on its own"
    now = time.time() if now is None else now
    did = uuid.uuid4().hex[:12]
    with _conn() as c:
        c.execute("INSERT INTO mail_drafts (id,provider,kind,reply_to_message,thread_key,to_json,cc_json,subject,body,"
                  "verified,note,source,created,updated) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                  (did, provider, kind, clean(reply_to_message, 120), clean(thread_key, 120), json.dumps(tos),
                   json.dumps(ccs), subj, text, int(verified), note, "model" if source == "model" else "owner",
                   now, now))
    return {"ok": True, "id": did, "verified": verified, "note": note}


def get(did: str) -> dict | None:
    with _conn() as c:
        return _row(c.execute("SELECT * FROM mail_drafts WHERE id=?", (str(did)[:40],)).fetchone())


def list_drafts(status: str | None = None, limit: int = 50) -> list[dict]:
    sql, args = "SELECT * FROM mail_drafts", []
    if status:
        sql += " WHERE status=?"
        args.append(status)
    with _conn() as c:
        rows = c.execute(sql + " ORDER BY created DESC, rowid DESC LIMIT ?",
                         args + [max(1, min(int(limit), 200))]).fetchall()
    return [_row(r) for r in rows]


def discard(did: str, now: float | None = None) -> dict:
    with _conn() as c:
        cur = c.execute("UPDATE mail_drafts SET status='discarded', updated=? "
                        "WHERE id=? AND status IN ('draft','pushed','failed')",
                        (time.time() if now is None else now, str(did)[:40]))
    return {"ok": True} if cur.rowcount else {"ok": False, "error": "no such draft, or it was already sent"}


def _set(did: str, status: str, *, ref: str = "", error: str = "", only_from: tuple[str, ...] | None = None) -> bool:
    sql, args = "UPDATE mail_drafts SET status=?, provider_ref=?, error=?, updated=? WHERE id=?", [
        status, ref[:200], error[:200], time.time(), did]
    if only_from:
        sql += " AND status IN (%s)" % ",".join("?" * len(only_from))
        args += list(only_from)
    with _conn() as c:
        return c.execute(sql, args).rowcount == 1


# --------------------------------------------------------------------------- batch freeze (card + execution)
def freeze(ids: Any, *, send: bool) -> tuple[list[dict] | None, str | None]:
    """Rows for a batch card, straight from the DB, or ``(None, why)``. For a SEND every row must be a verified
    draft of a supported provider; a push accepts any unsent draft."""
    if not isinstance(ids, list) or not ids:
        return None, "give the ids of the drafts to include"
    if len(ids) > MAX_BATCH_ROWS:
        return None, f"at most {MAX_BATCH_ROWS} drafts per batch; split it"
    seen: list[str] = []
    rows: list[dict] = []
    for raw in ids:
        did = str(raw)[:40]
        if did in seen:
            continue
        seen.append(did)
        d = get(did)
        if d is None:
            return None, f"no draft {did}"
        if d["status"] not in (("draft", "failed") if send else ("draft",)):
            return None, f"draft {did} is {d['status']}, not waiting to be {'sent' if send else 'pushed'}"
        if send and not d["verified"]:
            return None, (f"draft {did} has a recipient who has not written to you; it cannot go in a batch - "
                          "review it and send it on its own")
        if d["provider"] != "gmail" or (d["kind"] == "reply" and not d["reply_to_message"]):
            return None, f"draft {did}: {'sending' if send else 'saving'} through {d['provider']} is not supported yet"
        rows.append(d)
    return rows, None


# --------------------------------------------------------------------------- reply plans (what the provider WILL send)
ReplyPlan = Callable[[dict], Awaitable[dict]]


async def _gmail_plan(d: dict) -> dict:
    from hub.connectors.google import gmailapi
    from hub.connectors.google.account import get_default_account
    acct = get_default_account()
    my = acct.status().get("account") or ""
    mail, meta = await asyncio.to_thread(gmailapi.reply_plan, acct,
                                         {"message_id": d["reply_to_message"], "body": d["body"]}, my_email=my)
    return {"to": list(mail.to), "cc": list(mail.cc), "subject": mail.subject, "warnings": list(meta.get("warnings") or [])}


REPLY_PLAN: ReplyPlan = _gmail_plan       # tests swap this for a fake provider


def plan_hash(plan: dict) -> str:
    blob = json.dumps([sorted(a.lower() for a in plan.get("to", [])), sorted(a.lower() for a in plan.get("cc", [])),
                       plan.get("subject", "")], ensure_ascii=True, separators=(",", ":"))
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


async def check_reply(d: dict) -> tuple[dict | None, str | None]:
    """Ask the provider who this reply would REALLY go to. Refuse unless that is exactly the draft's recipients with
    nobody on cc (reply-all surprise, Reply-To games, a thread whose author changed) and nothing looks spoofed.
    Returns (plan, None) or (None, why)."""
    try:
        plan = await REPLY_PLAN(d)
    except Exception as e:  # noqa: BLE001 - cannot verify means do not send
        log.info("reply plan failed: %s", type(e).__name__)
        return None, "could not check who that reply would go to; not sent"
    to = sorted(a.lower() for a in plan.get("to", []))
    if to != sorted(d["to"]) or plan.get("cc"):
        return None, (f"that reply would really go to {', '.join(plan.get('to', []) + plan.get('cc', []))}, not "
                      f"to {', '.join(d['to'])} as shown; refused")
    if any("WARNING" in str(w) for w in plan.get("warnings", [])):
        return None, "the original message looks spoofed (display name vs address); reply to it yourself"
    return plan, None


async def freeze_checked(ids: Any, *, send: bool) -> tuple[list[dict] | None, str | None, dict]:
    """``freeze`` plus, for reply rows being sent, the provider's reply plan. ``extra[id]`` holds what the card must
    show (the real recipients and subject) and the plan fingerprint that is frozen into the approval."""
    rows, err = freeze(ids, send=send)
    extra: dict = {}
    if rows is None or not send:
        return rows, err, extra
    for d in rows:
        if d["kind"] != "reply":
            continue
        plan, why = await check_reply(d)
        if plan is None:
            return None, f"draft {d['id']}: {why}", {}
        extra[d["id"]] = {"plan_to": list(plan["to"]), "plan_subject": plan["subject"], "plan": plan_hash(plan),
                          "warnings": [str(w)[:200] for w in plan.get("warnings", [])]}
    return rows, None, extra


def card_rows(rows: list[dict], extra: dict | None = None) -> list[dict]:
    extra = extra or {}
    return [{"id": d["id"], "hash": d["hash"], "to": d["to"], "cc": d["cc"], "subject": d["subject"],
             "body": d["body"], "kind": d["kind"], "provider": d["provider"], "verified": d["verified"],
             **{k: v for k, v in (extra.get(d["id"]) or {}).items() if k != "plan"}} for d in rows]


def pick(frozen: list[dict], ticked: list[str] | None) -> list[dict]:
    """The frozen rows the owner left ticked. ``ticked`` None = no per-row answer = every row on the card; a list
    can only narrow it (unknown ids are ignored), so an unticked row is never sent."""
    if ticked is None:
        return list(frozen)
    keep = set(ticked)
    return [f for f in frozen if f["id"] in keep]


# --------------------------------------------------------------------------- execution
Sender = Callable[[dict], Awaitable[dict]]


async def _gmail_send(d: dict) -> dict:
    from hub.connectors.google import tools as gt
    if d["kind"] == "reply":
        return await gt.call("gmail_reply", {"message_id": d["reply_to_message"], "body": d["body"]})
    return await gt.call("gmail_send", {"to": d["to"], "cc": d["cc"], "subject": d["subject"], "body": d["body"]})


async def _gmail_draft(d: dict) -> dict:
    from hub.connectors.google import tools as gt
    return await gt.call("gmail_create_draft", {"to": d["to"], "cc": d["cc"], "subject": d["subject"],
                                                "body": d["body"]})


SENDER: Sender = _gmail_send          # tests swap these for fakes
PUSHER: Sender = _gmail_draft


async def run_batch(frozen: list[dict], ticked: list[str] | None, *, send: bool, task_id: str | None) -> dict:
    """Execute the approved rows. Per row: hash re-check, atomic claim, provider call, outcome. Never raises."""
    chosen = pick(frozen, ticked)
    chosen_ids = {f["id"] for f in chosen}
    skipped = [f["id"] for f in frozen if f["id"] not in chosen_ids]
    results: list[dict] = []
    key = task_id or "-"
    for f in chosen:
        d = get(f["id"])
        if d is None or d["hash"] != f["hash"]:
            results.append({"id": f["id"], "ok": False, "error": "the draft changed after you approved it; not sent"})
            continue
        if send and d["kind"] == "reply":
            plan, why = await check_reply(d)         # every row is re-verified right before it goes
            if plan is None or (f.get("plan") and plan_hash(plan) != f["plan"]):
                results.append({"id": f["id"], "ok": False, "error": why or "the reply's recipients or subject changed "
                                "after you approved it; not sent"})
                continue
        if send and _task_sent.get(key, 0) >= TASK_SEND_CAP:
            results.append({"id": f["id"], "ok": False,
                            "error": f"this task already sent {TASK_SEND_CAP} emails (a safety cap)"})
            continue
        if not _set(d["id"], "sending", only_from=("draft", "failed") if send else ("draft",)):
            results.append({"id": f["id"], "ok": False, "error": "already handled (not sent twice)"})
            continue
        if send:
            if len(_task_sent) > 500:
                _task_sent.clear()
            _task_sent[key] = _task_sent.get(key, 0) + 1
        try:
            r = await (SENDER if send else PUSHER)(d)
        except Exception as e:  # noqa: BLE001 - one row failing must not stop the others
            r = {"ok": False, "error": type(e).__name__}
        if r.get("ok"):
            _set(d["id"], "sent" if send else "pushed", ref=str(r.get("id") or r.get("draft_id") or ""))
            results.append({"id": d["id"], "ok": True})
        else:
            err = clean(r.get("error") or "the provider refused it", 160)
            _set(d["id"], "failed", error=err)
            results.append({"id": d["id"], "ok": False, "error": err})
    done = sum(1 for x in results if x["ok"])
    return {"ok": all(x["ok"] for x in results), "results": results, "not_ticked": skipped,
            "sent" if send else "pushed": done}


# --------------------------------------------------------------------------- lane job: suggested reply drafts
Generator = Callable[[Thread], Awaitable[str | None]]


async def suggest_reply_drafts(threads: list[Thread], generate: Generator, *, known: set[str] | None = None,
                               limit: int = 5, now: float | None = None) -> dict:
    """Lane job: for ``needs_reply`` Gmail threads ask the (fast, tool-less) model for a reply body and store it as
    a model draft. It only ever creates DRAFTS (source model); sending needs the batch card. A thread with an open
    draft is never drafted twice."""
    from hub.mail import triage
    open_keys = {d["thread_key"] for d in list_drafts("draft", 200)}
    made: list[str] = []
    skipped = 0
    for t in threads:
        if len(made) >= limit:
            break
        if (t.provider != "gmail" or t.key in open_keys or t.last_from_me or not t.newest_message_id
                or triage.bucket_of(t) != "needs_reply" or not addr(t.sender_addr)):
            skipped += 1
            continue
        try:
            body = await generate(t)
        except Exception as e:  # noqa: BLE001 - a model failure skips one thread
            log.info("reply suggestion failed: %s", type(e).__name__)
            skipped += 1
            continue
        if not isinstance(body, str) or not body.strip():
            skipped += 1
            continue
        subj = t.subject if re.match(r"(?i)^\s*re\s*:", t.subject) else f"Re: {t.subject}"
        r = create(provider="gmail", to=[t.sender_addr], subject=subj, body=body[:MAX_BODY], kind="reply",
                   reply_to_message=t.newest_message_id, thread_key=t.key, known=known, source="model", now=now)
        if r.get("ok"):
            made.append(r["id"])
        else:
            skipped += 1
    return {"ok": True, "drafts": made, "skipped": skipped, "untrusted": True}
