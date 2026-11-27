"""Feed subscriptions (ICS / CalDAV / RSS-Atom): storage, caching, tools, deadline polling.

* Subscriptions (URL = secret, optional CalDAV credentials) live in the SecretStore, not in settings or logs.
* Fetches go only through ``fetch.py`` (SSRF-pinned). ETag / Last-Modified conditional requests; results are
  cached for ``TTL_S`` seconds and a failed refresh serves the stale copy with a note.
* Everything returned to the model came from a third party: results are flagged untrusted, source 'private'
  (strict gate). Event text is control-stripped and length-capped.
"""
from __future__ import annotations

import logging
import re
import secrets as _rand
import time
from datetime import datetime, timedelta, timezone

from hub.connectors import secrets as secret_store
from hub.connectors.feeds import caldav, fetch as fetch_mod, ics, rss
from hub.tools.web_fetch import clean_echo, mark_untrusted

log = logging.getLogger("iris.connectors.feeds")

SECRET_ID, SECRET_KEY = "feeds", "subscriptions"
MAX_FEEDS = 20
TTL_S = 900
MAX_RESULTS = 50
MAX_SEEN = 500
KINDS = ("auto", "ics", "rss")
_ID_RE = re.compile(r"^f[0-9a-f]{6}$")
_ASSIGN = re.compile(r"\b(due|deadline|assignment|quiz|exam)\b", re.IGNORECASE)
_COURSE = re.compile(r"\[([^\]]{1,40})\]\s*$")

_cache: dict[str, dict] = {}
_clock = time.monotonic
_now = lambda: datetime.now(timezone.utc)  # noqa: E731 - replaced in tests


# --------------------------------------------------------------------------- storage
def _load() -> list[dict]:
    data = secret_store.get_json(SECRET_ID, SECRET_KEY) or {}
    subs = data.get("subs")
    return [s for s in subs if isinstance(s, dict) and _ID_RE.match(str(s.get("id")))] if isinstance(subs, list) else []


def _save(subs: list[dict]) -> None:
    secret_store.set_json(SECRET_ID, SECRET_KEY, {"subs": subs})


def _public(s: dict) -> dict:
    return {"id": s["id"], "name": s.get("name", ""), "kind": s.get("kind", "ics"),
            "url": fetch_mod.mask_url(s.get("url", "")), "caldav_account": bool(s.get("user"))}


def _is_assignment(ev: ics.IcsEvent) -> bool:
    return ev.kind == "todo" or ev.uid.startswith(("event-assignment-", "assignment-")) or \
        bool(_ASSIGN.search(ev.summary))


def _event_row(sub: dict, occ: ics.Occurrence) -> dict:
    ev = occ.event
    m = _COURSE.search(ev.summary)
    row = {"feed": sub.get("name", ""), "title": ev.summary, "start": occ.start.isoformat(),
           "end": occ.end.isoformat(), "all_day": ev.all_day, "type": ev.kind, "due_item": _is_assignment(ev),
           "id": ev.uid[:80]}
    if ev.location:
        row["location"] = ev.location[:200]
    if ev.description:
        row["details"] = re.sub(r"\s+", " ", ev.description).strip()[:300]
    if ev.url.startswith(("https://", "http://")):
        row["link"] = ev.url[:300]
    if m:
        row["course"] = m.group(1)
    return row


# --------------------------------------------------------------------------- refresh
async def _refresh(sub: dict, *, force: bool = False) -> tuple[dict | None, str | None]:
    """(cache entry, error). On a failed refresh a stale entry is still returned with the error."""
    sid = sub["id"]
    ent = _cache.get(sid)
    if ent and not force and _clock() - ent["at"] < TTL_S:
        return ent, None
    kind = sub.get("kind", "ics")
    if kind == "caldav":
        now = _now()
        evs, err = await caldav.fetch_events(sub["url"], sub.get("user", ""), sub.get("password", ""),
                                             now - timedelta(days=30), now + timedelta(days=120))
        if err:
            return ent, err
        _cache[sid] = ent = {"at": _clock(), "events": evs, "items": [], "title": sub.get("name", ""),
                             "etag": None, "lm": None}
        return ent, None
    res = await fetch_mod.fetch(sub["url"], etag=ent and ent.get("etag"), last_modified=ent and ent.get("lm"))
    if not res["ok"]:
        return ent, res["error"]
    if res.get("not_modified") and ent:
        ent["at"] = _clock()
        return ent, None
    body = res.get("body", "")
    try:
        if kind == "ics":
            if not body.lstrip("﻿ \r\n").upper().startswith("BEGIN:VCALENDAR"):
                return ent, "the URL did not return an iCalendar feed"
            new = {"events": ics.parse_ics(body), "items": [], "title": ""}
        else:
            title, items = rss.parse_feed(body)
            new = {"events": [], "items": items, "title": title}
    except rss.FeedError as e:
        return ent, str(e)
    _cache[sid] = ent = {**new, "at": _clock(), "etag": res.get("etag"), "lm": res.get("last_modified")}
    return ent, None


def _pick(feed: object, kinds: tuple[str, ...]) -> tuple[list[dict], str | None]:
    subs = [s for s in _load() if s.get("kind", "ics") in kinds]
    if feed not in (None, ""):
        key = str(feed).strip().lower()
        subs = [s for s in subs if s["id"] == key or s.get("name", "").lower() == key]
        if not subs:
            return [], f"no such feed '{clean_echo(feed, 40)}' (see feed_list)"
    if not subs:
        return [], "no matching feeds are subscribed yet (use feed_add)"
    return subs, None


def _int(v: object, default: int, lo: int, hi: int) -> int:
    try:
        return max(lo, min(int(v), hi))
    except (TypeError, ValueError):
        return default


# --------------------------------------------------------------------------- tools
async def feed_add(args: dict) -> dict:
    url, err = fetch_mod.normalize_url(args.get("url"))
    if err or not url:
        return {"ok": False, "error": err}
    kind = str(args.get("kind") or "auto").lower()
    if kind not in KINDS:
        return {"ok": False, "error": "kind must be auto, ics or rss"}
    subs = _load()
    if len(subs) >= MAX_FEEDS:
        return {"ok": False, "error": f"at most {MAX_FEEDS} feeds; remove one first"}
    if any(s.get("url") == url for s in subs):
        return {"ok": False, "error": "that feed is already subscribed"}
    res = await fetch_mod.fetch(url)
    if not res["ok"]:
        return mark_untrusted({"ok": False, "error": res["error"]}, source="private")
    body = res.get("body", "")
    probe = body.lstrip("﻿ \r\n")
    if kind in ("auto", "ics") and probe.upper().startswith("BEGIN:VCALENDAR"):
        kind = "ics"
    elif kind in ("auto", "rss") and rss.looks_like_feed(body):
        kind = "rss"
    else:
        return {"ok": False, "error": "the URL is neither an iCalendar (.ics) nor an RSS/Atom feed"}
    try:
        if kind == "ics":
            n, title = len(ics.parse_ics(body)), ""
        else:
            title, items = rss.parse_feed(body)
            n = len(items)
    except rss.FeedError as e:
        return {"ok": False, "error": str(e)}
    name = clean_echo(args.get("name") or title or fetch_mod.mask_url(url), 60)
    sid = "f" + _rand.token_hex(3)
    subs.append({"id": sid, "name": name, "url": url, "kind": kind})
    _save(subs)
    return mark_untrusted({"ok": True, "id": sid, "name": name, "kind": kind, "entries": n,
                           "url": fetch_mod.mask_url(url)}, source="private")


async def feed_list(args: dict | None = None) -> dict:
    return mark_untrusted({"ok": True, "feeds": [_public(s) for s in _load()]}, source="private")


async def feed_remove(args: dict) -> dict:
    key = str(args.get("id") or "").strip().lower()
    subs = _load()
    keep = [s for s in subs if s["id"] != key and s.get("name", "").lower() != key]
    if len(keep) == len(subs):
        return {"ok": False, "error": f"no such feed '{clean_echo(key, 40)}'"}
    for s in subs:
        if s not in keep:
            _cache.pop(s["id"], None)
    _save(keep)
    return {"ok": True, "removed": len(subs) - len(keep)}


async def _events_across(subs: list[dict], start: datetime, end: datetime) -> tuple[list[tuple[dict, ics.Occurrence]], list[str], bool]:
    rows, notes, trunc = [], [], False
    for s in subs:
        ent, err = await _refresh(s)
        if err:
            notes.append(f"{s.get('name', s['id'])}: {err}" + (" (showing cached data)" if ent else ""))
        if not ent:
            continue
        occ, t = ics.expand(ent["events"], start, end)
        trunc = trunc or t
        rows += [(s, o) for o in occ]
    rows.sort(key=lambda r: (r[1].start, r[1].event.summary))
    return rows, notes, trunc


async def feed_upcoming(args: dict) -> dict:
    subs, err = _pick(args.get("feed"), ("ics", "caldav"))
    if err:
        return {"ok": False, "error": err}
    days = _int(args.get("days"), 7, 1, 120)
    only_due = str(args.get("only") or "").lower() in ("due", "deadlines", "assignments")
    now = _now()
    rows, notes, trunc = await _events_across(subs, now, now + timedelta(days=days))
    out = [_event_row(s, o) for s, o in rows if not only_due or _is_assignment(o.event)]
    cut = len(out) > MAX_RESULTS
    return mark_untrusted({"ok": True, "days": days, "events": out[:MAX_RESULTS], "truncated": cut or trunc,
                           **({"notes": notes} if notes else {})}, source="private")


async def feed_search(args: dict) -> dict:
    q = str(args.get("query") or "").strip().lower()
    if not q:
        return {"ok": False, "error": "query is required"}
    subs, err = _pick(args.get("feed"), ("ics", "caldav"))
    if err:
        return {"ok": False, "error": err}
    back, ahead = _int(args.get("days_back"), 30, 0, 365), _int(args.get("days_ahead"), 180, 1, 365)
    now = _now()
    rows, notes, trunc = await _events_across(subs, now - timedelta(days=back), now + timedelta(days=ahead))
    hits = [_event_row(s, o) for s, o in rows
            if q in f"{o.event.summary} {o.event.description} {o.event.location}".lower()]
    return mark_untrusted({"ok": True, "query": clean_echo(q, 80), "events": hits[:MAX_RESULTS],
                           "truncated": len(hits) > MAX_RESULTS or trunc, **({"notes": notes} if notes else {})},
                          source="private")


async def feed_news(args: dict) -> dict:
    subs, err = _pick(args.get("feed"), ("rss",))
    if err:
        return {"ok": False, "error": err}
    limit = _int(args.get("limit"), 10, 1, 30)
    out, notes = [], []
    for s in subs:
        ent, e = await _refresh(s)
        if e:
            notes.append(f"{s.get('name', s['id'])}: {e}" + (" (showing cached data)" if ent else ""))
        for it in (ent["items"] if ent else [])[:limit]:
            out.append({"feed": s.get("name", ""), "title": it.title, "summary": it.summary, "link": it.link,
                        "published": it.published})
    return mark_untrusted({"ok": True, "items": out[:limit * len(subs)], **({"notes": notes} if notes else {})},
                          source="private")


def wipe() -> None:
    """Disconnect: delete the whole subscription store (URLs, CalDAV credentials) and every cache. Idempotent."""
    try:
        secret_store.delete(SECRET_ID, SECRET_KEY)
    finally:
        _cache.clear()


# --------------------------------------------------------------------------- admin (not model tools)
def add_caldav(url: str, username: str, password: str, name: str = "") -> dict:
    """Used by the Settings UI / admin API only: the model never sees or supplies CalDAV credentials."""
    u, err = fetch_mod.normalize_url(url)
    if err or not u:
        return {"ok": False, "error": err}
    subs = _load()
    if len(subs) >= MAX_FEEDS:
        return {"ok": False, "error": f"at most {MAX_FEEDS} feeds"}
    sid = "f" + _rand.token_hex(3)
    subs.append({"id": sid, "name": clean_echo(name or fetch_mod.mask_url(u), 60), "url": u, "kind": "caldav",
                 "user": username, "password": password})
    _save(subs)
    return {"ok": True, "id": sid}


# --------------------------------------------------------------------------- policy / cards
def assess(tool: str, args: dict) -> tuple[str, str] | None:
    if tool == "feed_add":
        return "outbound", "makes the hub fetch this web address on a schedule (the address is a secret)"
    if tool == "feed_remove":
        return "destructive", "removes a calendar/news subscription (its secret address is forgotten)"
    return None


def summarize(tool: str, args: dict) -> str:
    from hub.tools.http_request import ascii_host_url, visible
    if tool == "feed_add":
        shown, note = ascii_host_url(str(args.get("url") or ""))
        lines = [f"Subscribe to feed: {visible(shown)}"]
        if note:
            lines.append(note)
        if args.get("name"):
            lines.append(f"Name: {visible(str(args['name']))}")
        return "\n".join(lines)
    if tool == "feed_remove":
        return f"Remove feed: {visible(str(args.get('id') or ''))}"
    return f"{tool} {visible(str(args))}"


def log_summary(tool: str, args: dict) -> str:
    """No URL: it is a secret."""
    return f"{tool} (feed {clean_echo((args or {}).get('id') or (args or {}).get('feed') or '', 40)})"


def loggable_args(args: dict) -> dict:
    out = dict(args or {})
    if "url" in out:
        out["url"] = "[hidden]"
    return out


# --------------------------------------------------------------------------- proactive
async def poll(state: dict | None = None) -> tuple[list[dict], dict]:
    """Deadline signals: assignment/to-do style items due within 48 h (bucket 'due_today' inside 24 h). One
    signal per item per bucket, remembered in ``state['seen']``. Never raises."""
    seen: dict = dict((state or {}).get("seen") or {})
    signals: list[dict] = []
    now = _now()
    for s in _load():
        if s.get("kind") not in ("ics", "caldav"):
            continue
        try:
            ent, _err = await _refresh(s)
        except Exception as e:  # noqa: BLE001 - polling never crashes the poller
            log.warning("feed poll failed: %s", type(e).__name__)
            continue
        if not ent:
            continue
        occs, _t = ics.expand([e for e in ent["events"] if _is_assignment(e)], now, now + timedelta(hours=48))
        for o in occs:
            due_in = o.start - now
            bucket = "due_today" if due_in <= timedelta(hours=24) else "due_48h"
            key = f"{o.event.uid}@{o.start.isoformat()}:{bucket}"
            if key in seen:
                continue
            seen[key] = 1
            row = _event_row(s, o)
            signals.append({"kind": "deadline", "key": key,
                            "severity": "medium" if bucket == "due_today" else "info",
                            "title": f"Due {'within 24h' if bucket == 'due_today' else 'within 48h'}: "
                                     f"{clean_echo(o.event.summary, 100)}",
                            "detail": f"{row['start']}" + (f" ({row['course']})" if row.get("course") else ""),
                            "data": {"bucket": bucket, "feed": s.get("name", ""), "start": row["start"],
                                     "untrusted_fields": ["title"]},
                            "taint": "private"})
    while len(seen) > MAX_SEEN:
        seen.pop(next(iter(seen)))
    return signals, {"seen": seen}
