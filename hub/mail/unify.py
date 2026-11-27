"""R2-03 M1: a common ``Thread`` over Gmail and Microsoft Graph messages. Read-only, owner's own mailboxes.

The adapters take the dicts the existing connector tools already return (Gmail: ``gmail_search`` messages; Graph:
``ms_mail_search`` items) so they are pure and testable. ``fetch_unified`` pulls both through injectable fetchers
(default: the connector read tools), honours local-only mode, and never raises: a provider that is not connected or
fails is reported in ``notes`` and the other one still shows. Every text field is third-party content: stripped of
invisible/control characters and capped, and the result is flagged untrusted for the taint machinery.
"""
from __future__ import annotations

import logging
import re
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from email.utils import parseaddr
from typing import Any, Awaitable, Callable

from hub import text_safety

log = logging.getLogger("iris.mail")

MAX_THREADS = 100
_CTRL = re.compile(r"[\x00-\x1f\x7f-\x9f<>]+")
_PREFIX = re.compile(r"^\s*((re|fwd?|aw|sv)\s*:\s*)+", re.I)


@dataclass(frozen=True)
class Thread:
    key: str                  # "<provider>:<thread id>"
    provider: str             # "gmail" | "graph"
    subject: str
    sender: str               # display name
    sender_addr: str
    ts: float | None          # newest message, epoch seconds
    snippet: str
    unread: bool
    important: bool           # provider says important / starred / flagged / high importance
    has_attachments: bool
    last_from_me: bool = False    # newest message is one the owner sent (Gmail SENT label)
    count: int = 1
    labels: tuple[str, ...] = field(default_factory=tuple)
    message_ids: tuple[str, ...] = field(default_factory=tuple)
    newest_message_id: str = ""      # id of the newest message BY TIMESTAMP (list order means nothing)

    def public(self) -> dict:
        d = asdict(self)
        d["labels"], d["message_ids"] = list(self.labels), list(self.message_ids)
        return d


def clean(text: Any, cap: int) -> str:
    s = text_safety.strip(_CTRL.sub(" ", str(text or "")))
    return " ".join(s.split())[:cap]


def _epoch(value: Any) -> float | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        dt = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return (dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)).timestamp()


def _who(raw: Any) -> tuple[str, str]:
    # parse BEFORE stripping angle brackets (they delimit the address), then clean each part
    name, addr = parseaddr(text_safety.strip(re.sub(r"[\x00-\x1f\x7f-\x9f]+", " ", str(raw or "")))[:300])
    name, addr = clean(name, 80), clean(addr, 254).replace(" ", "").lower()
    return name or addr, addr


def _norm_subject(s: str) -> str:
    return _PREFIX.sub("", s).strip().casefold()


def _merge(key: str, provider: str, msgs: list[dict]) -> Thread:
    newest = max(msgs, key=lambda m: m["ts"] if m["ts"] is not None else float("-inf"))
    labels = tuple(sorted({lb for m in msgs for lb in m["labels"]}))[:20]
    return Thread(
        key=key, provider=provider, subject=newest["subject"] or "(no subject)", sender=newest["sender"],
        sender_addr=newest["addr"], ts=newest["ts"], snippet=newest["snippet"],
        unread=any(m["unread"] for m in msgs), important=any(m["important"] for m in msgs),
        has_attachments=any(m["att"] for m in msgs), last_from_me="SENT" in newest["labels"], count=len(msgs), labels=labels,
        message_ids=tuple(m["id"] for m in msgs if m["id"])[:20], newest_message_id=newest["id"] or "")


def _group(provider: str, rows: list[tuple[str, dict]]) -> list[Thread]:
    groups: dict[str, list[dict]] = {}
    for gid, row in rows:
        groups.setdefault(gid, []).append(row)
    out = [_merge(f"{provider}:{gid}", provider, msgs) for gid, msgs in groups.items()]
    out.sort(key=lambda t: t.ts if t.ts is not None else 0.0, reverse=True)
    return out


def from_gmail(messages: Any) -> list[Thread]:
    """Gmail ``gmail_search`` messages (id, thread_id, from, subject, snippet, ts, labels, is_important)."""
    rows = []
    for m in messages if isinstance(messages, list) else []:
        if not isinstance(m, dict) or not (m.get("id") or m.get("thread_id")):
            continue
        name, addr = _who(m.get("from"))
        labels = [clean(x, 40) for x in (m.get("labels") or []) if isinstance(x, str)]
        gid = clean(m.get("thread_id") or m.get("id"), 80)
        rows.append((gid, {
            "id": clean(m.get("id"), 80), "subject": clean(m.get("subject"), 200), "sender": name, "addr": addr,
            "ts": _epoch(m.get("ts")), "snippet": clean(m.get("snippet"), 240), "labels": labels,
            "unread": "UNREAD" in labels, "important": bool(m.get("is_important")) or "IMPORTANT" in labels
            or "STARRED" in labels, "att": False}))
    return _group("gmail", rows)


def from_graph(messages: Any) -> list[Thread]:
    """Graph ``ms_mail_search`` items. Threads by ``conversation_id`` when present, else by normalised subject."""
    rows = []
    for m in messages if isinstance(messages, list) else []:
        if not isinstance(m, dict) or not m.get("id"):
            continue
        name, addr = _who(m.get("from"))
        subject = clean(m.get("subject"), 200)
        gid = clean(m.get("conversation_id") or m.get("conversationId"), 80) or "subj:" + _norm_subject(subject)[:80]
        labels = [x for x in ("flagged" if m.get("flagged") else "", "focused" if m.get("focused") else "") if x]
        rows.append((gid, {
            "id": clean(m.get("id"), 120), "subject": subject, "sender": name, "addr": addr,
            "ts": _epoch(m.get("received")), "snippet": clean(m.get("preview"), 240), "labels": labels,
            "unread": m.get("is_read") is False,
            "important": bool(m.get("flagged")) or str(m.get("importance") or "").lower() == "high",
            "att": bool(m.get("has_attachments"))}))
    return _group("graph", rows)


Fetcher = Callable[[], Awaitable[list]]


async def _gmail_default() -> list:
    from hub.connectors.google import tools as gt
    r = await gt.call("gmail_search", {"query": "in:inbox newer_than:7d", "max": 40})
    if not r.get("ok"):
        raise RuntimeError(str(r.get("error") or "Gmail is not available")[:160])
    return r.get("messages") or []


async def _graph_default() -> list:
    from hub.connectors.microsoft import connector as mc
    from hub.connectors.microsoft import tools as mt
    c = mc.get_connector()
    r = await mt.ms_mail_search({"top": 40, "folder": "inbox"}, c)
    return r.get("messages") or []


async def fetch_unified(gmail: Fetcher | None = None, graph: Fetcher | None = None, *,
                        local_only: bool | None = None, limit: int = 60) -> dict:
    """``{"ok", "threads": [Thread], "notes": [str], "untrusted": True, ...}``; never raises."""
    if local_only is None:
        from hub.connectors import egress
        local_only = egress.local_only()
    notes: list[str] = []
    threads: list[Thread] = []
    if local_only:
        notes.append("local-only mode is on: mail providers are not contacted")
    else:
        for name, fetch, adapt in (("Gmail", gmail or _gmail_default, from_gmail),
                                   ("Outlook", graph or _graph_default, from_graph)):
            try:
                threads.extend(adapt(await fetch()))
            except Exception as e:  # noqa: BLE001 - one provider down/not connected must not hide the other
                log.info("%s mail unavailable: %s", name, type(e).__name__)
                notes.append(f"{name} is not available ({clean(e, 120) or type(e).__name__})")
    threads.sort(key=lambda t: t.ts if t.ts is not None else 0.0, reverse=True)
    threads = threads[:max(1, min(int(limit), MAX_THREADS))]
    return {"ok": True, "threads": threads, "notes": notes, "untrusted": True, "untrusted_source": "private"}
