"""Gmail helpers (read-only). Privacy: snippets only, max 300 chars, HTML stripped.

Full bodies are returned only when ``include_body=True`` is passed explicitly.
"""
from __future__ import annotations

import base64
import html
import re
from datetime import datetime, timezone
from email.utils import parseaddr, parsedate_to_datetime

from hub.integrations.google import GoogleClient

SNIPPET_MAX = 300
BODY_MAX = 4000

_TAG_BLOCKS = re.compile(r"<(script|style|head)\b[^>]*>.*?</\1\s*>", re.I | re.S)
_BR = re.compile(r"<\s*(br|/p|/div|/li|/tr)\b[^>]*>", re.I)
_TAGS = re.compile(r"<[^>]+>")
_WS = re.compile(r"\s+")


def strip_html(text: str) -> str:
    if not text:
        return ""
    text = _TAG_BLOCKS.sub(" ", text)
    text = _BR.sub(" ", text)
    text = _TAGS.sub("", text)
    return _WS.sub(" ", html.unescape(text)).strip()


def clean_snippet(text: str, limit: int = SNIPPET_MAX) -> str:
    s = strip_html(text or "")
    if len(s) > limit:
        s = s[: limit - 1].rstrip() + "…"
    return s


def _headers(msg: dict) -> dict[str, str]:
    return {h.get("name", "").lower(): h.get("value", "") for h in (msg.get("payload") or {}).get("headers", [])}


def _decode(data: str) -> str:
    try:
        return base64.urlsafe_b64decode(data + "=" * (-len(data) % 4)).decode("utf-8", "replace")
    except Exception:
        return ""


def _extract_body(payload: dict) -> str:
    plain, htm = [], []

    def walk(p: dict) -> None:
        mime = p.get("mimeType", "")
        data = (p.get("body") or {}).get("data")
        if data and mime == "text/plain":
            plain.append(_decode(data))
        elif data and mime == "text/html":
            htm.append(_decode(data))
        for sub in p.get("parts") or []:
            walk(sub)

    walk(payload or {})
    text = "\n".join(plain) if plain else strip_html("\n".join(htm))
    return _WS.sub(" ", strip_html(text)).strip()


def _ts(msg: dict, headers: dict[str, str]) -> str | None:
    if msg.get("internalDate"):
        try:
            return datetime.fromtimestamp(int(msg["internalDate"]) / 1000, tz=timezone.utc).isoformat()
        except (ValueError, OSError):
            pass
    try:
        dt = parsedate_to_datetime(headers.get("date", ""))
        return (dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)).isoformat()
    except (TypeError, ValueError):
        return None


def normalize_message(msg: dict, *, include_body: bool = False) -> dict:
    h = _headers(msg)
    name, addr = parseaddr(h.get("from", ""))
    labels = list(msg.get("labelIds") or [])
    out = {
        "id": msg.get("id", ""),
        "thread_id": msg.get("threadId", ""),
        "from": (f"{name} <{addr}>" if name and addr else addr or name),
        "subject": h.get("subject") or "(no subject)",
        "snippet": clean_snippet(msg.get("snippet", "")),
        "ts": _ts(msg, h),
        "labels": labels,
        "is_important": "IMPORTANT" in labels or "STARRED" in labels,
    }
    if include_body:
        out["body"] = _extract_body(msg.get("payload") or {})[:BODY_MAX]
    return out


def _fetch(client: GoogleClient, query: str, max_results: int, labels: list[str] | None,
           include_body: bool) -> list[dict]:
    users = client.gmail().users()
    kwargs = {"userId": "me", "maxResults": max(1, int(max_results)), "q": query}
    if labels:
        kwargs["labelIds"] = labels
    listing = client.execute(users.messages().list(**kwargs))
    results = []
    for ref in listing.get("messages", []) or []:
        if include_body:
            req = users.messages().get(userId="me", id=ref["id"], format="full")
        else:
            req = users.messages().get(
                userId="me", id=ref["id"], format="metadata",
                metadataHeaders=["From", "Subject", "Date"],
            )
        results.append(normalize_message(client.execute(req), include_body=include_body))
    return results


def unread_summary(client: GoogleClient, max: int = 15, *, include_body: bool = False) -> list[dict]:  # noqa: A002
    return _fetch(client, "is:unread in:inbox", max, None, include_body)


def search(client: GoogleClient, query: str, max: int = 10, *, include_body: bool = False) -> list[dict]:  # noqa: A002
    return _fetch(client, query, max, None, include_body)


def unread_count(client: GoogleClient) -> int:
    data = client.execute(client.gmail().users().labels().get(userId="me", id="INBOX"))
    return int(data.get("messagesUnread", 0))
