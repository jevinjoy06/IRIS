"""Connector events -> proactive signals, plus the daily/evening briefing.

``Connector.poll()`` (hub/connectors) yields small event dicts; this module turns
them into signals for the existing signal -> policy pipeline and keeps a rolling
pool of "what is relevant today" for the briefing aggregator.

Event contract (what a connector's ``poll()`` returns; dicts or objects with the same attributes):

    {"connector": "google_calendar", "type": "calendar.upcoming" | "calendar.changed"
                  | "mail.important" | "task.due" | "github.notification",
     "id": str,                       # stable per item (dedupe key)
     "title": str, "detail": str,     # third-party text: sanitised and capped here
     "when": ISO-8601,                # start (calendar) or due (task); mail/github: received
     "end": ISO-8601 (optional), "account": str (optional), "change": "moved|cancelled|new" (calendar.changed),
     "unanswered": bool (mail), "urgent": bool, "reason": str (github: review_requested, ci_failed, mention...)}

Guard rails, in order, for every event:
  1. malformed events are dropped; text is stripped of control chars / angle brackets and capped
  2. dedupe by (type, id, variant) with a TTL (a moved meeting is a new variant, a repeat is not)
  3. the first poll of a connector is a silent baseline for mail/github/task events
     (they still feed the briefing, they just do not interrupt)
  4. quiet mode / quiet hours hold everything for the briefing
  5. interruptibility: while the user is busy (``busy_fn``), only warn-level signals pass
  6. rate limits: per hour overall and per connector; the excess is folded into the briefing
Everything held or limited is still counted in the briefing, so nothing is lost, only not pushed.

Third-party text is untrusted: every signal carries ``data.untrusted = True`` so the policy never
auto-runs an ``act`` derived from it. Every signal also carries ``data.why`` (and the policy copies it
to the card as ``why``) for "Why am I seeing this".
"""
from __future__ import annotations

import asyncio
import inspect
import json
import logging
import os
import re
import tempfile
import time
from collections import deque
from datetime import date, datetime, timedelta, timezone, tzinfo
from pathlib import Path
from typing import Any, Awaitable, Callable, Iterable

log = logging.getLogger("iris.proactive.connectors")

EVENT_TYPES = {
    "calendar.upcoming": "calendar",
    "calendar.changed": "calendar",
    "mail.important": "email",
    "task.due": "task",
    "github.notification": "github",
}
# Events that should not interrupt on the very first poll after connecting.
BASELINE_TYPES = {"mail.important", "task.due", "github.notification", "calendar.changed"}

LEAD_MIN = 15  # meeting heads-up
TASK_SOON_H = 2  # "due soon" push window
MAIL_KEEP = timedelta(days=3)
TASK_OVERDUE_KEEP = timedelta(days=7)
DEDUPE_TTL = timedelta(hours=36)
MAX_SEEN = 1000
MAX_ITEMS = 300
_TEXT_CAP = 160
_STRIP = re.compile(r"[\x00-\x1f\x7f-\x9f<>]+")
URGENT_GITHUB = {"review_requested", "ci_failed", "ci_activity_failed", "security_alert"}


def clean(text: Any, cap: int = _TEXT_CAP) -> str:
    return " ".join(_STRIP.sub(" ", str(text or "")).split())[:cap]


def _get(ev: Any, key: str, default: Any = None) -> Any:
    if isinstance(ev, dict):
        return ev.get(key, default)
    return getattr(ev, key, default)


def parse_when(value: Any, tz: tzinfo | None = None) -> datetime | None:
    """ISO string / datetime -> aware datetime (naive input is taken as ``tz``)."""
    if isinstance(value, datetime):
        dt = value
    elif isinstance(value, str) and value.strip():
        try:
            dt = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        except ValueError:
            return None
    else:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=tz or datetime.now().astimezone().tzinfo)
    return dt


def _fmt_time(dt: datetime) -> str:
    h = dt.hour % 12 or 12
    return f"{h}:{dt.minute:02d} {'am' if dt.hour < 12 else 'pm'}"


def _in_hours(hour: int, window: tuple[int, int] | None) -> bool:
    if not window:
        return False
    start, end = window
    return start <= hour < end if start <= end else (hour >= start or hour < end)


class ConnectorSignals:
    def __init__(
        self,
        publish_signal: Callable[[dict], Any],
        publish_card: Callable[[dict], Any] | None = None,
        *,
        clock: Callable[[], datetime] | None = None,
        tz: tzinfo | None = None,
        quiet_fn: Callable[[], bool] = lambda: False,
        quiet_hours_fn: Callable[[], tuple[int, int] | None] = lambda: None,
        busy_fn: Callable[[], bool] = lambda: False,
        speak_fn: Callable[[str], Any] | None = None,
        max_per_hour: int = 6,
        max_per_connector_hour: int = 3,
        morning_hour: int = 7,
        evening_hour: int = 18,
        state_path: Path | str | None = None,
    ):
        self._publish_signal = publish_signal
        self._publish_card = publish_card
        self.tz = tz or datetime.now().astimezone().tzinfo
        self._clock = clock or (lambda: datetime.now(self.tz))
        self._quiet = quiet_fn
        self._quiet_hours = quiet_hours_fn
        self._busy = busy_fn
        self._speak = speak_fn
        self.max_per_hour = max_per_hour
        self.max_per_connector_hour = max_per_connector_hour
        self.morning_hour = morning_hour
        self.evening_hour = evening_hour
        self.state_path = Path(state_path) if state_path else None
        self._seen: dict[str, float] = {}  # dedupe key -> unix ts
        self._items: dict[str, dict] = {}  # briefing pool, key -> item
        self._baselined: set[str] = set()
        self._held: list[tuple[dict, dict]] = []  # (signal, item) waiting for quiet/busy to end
        self._sent: deque[tuple[float, str]] = deque()
        self._briefed: dict[str, str] = {}  # kind -> iso date
        self.decisions: deque[dict] = deque(maxlen=200)
        self._load_state()

    # ------------------------------------------------------------ persistence

    def _load_state(self) -> None:
        if not self.state_path:
            return
        try:
            data = json.loads(self.state_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return
        except (OSError, ValueError) as e:
            log.warning("ignoring unreadable connector signal state %s: %s", self.state_path, e)
            return
        if isinstance(data, dict):
            seen = data.get("seen")
            if isinstance(seen, dict):
                self._seen = {str(k): float(v) for k, v in seen.items() if isinstance(v, (int, float))}
            self._baselined = {str(x) for x in data.get("baselined", []) if isinstance(x, str)}
            briefed = data.get("briefed")
            if isinstance(briefed, dict):
                self._briefed = {str(k): str(v) for k, v in briefed.items()}

    def _save_state(self) -> None:
        if not self.state_path:
            return
        items = sorted(self._seen.items(), key=lambda kv: kv[1])[-MAX_SEEN:]
        self._seen = dict(items)
        try:
            self.state_path.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp = tempfile.mkstemp(dir=self.state_path.parent, suffix=".tmp")
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump({"seen": self._seen, "baselined": sorted(self._baselined), "briefed": self._briefed}, f)
            os.replace(tmp, self.state_path)
        except OSError as e:
            log.warning("could not save connector signal state: %s", e)

    # ------------------------------------------------------------ normalise

    @staticmethod
    def coerce(ev: Any, connector_id: str | None = None) -> dict | None:
        """``hub.connectors.base.Event`` (kind/key/title/detail/severity/data) -> the event contract above.
        Events that already carry ``type`` pass through. The event's ``data`` supplies when/end/change/
        unanswered/urgent/reason/account; an Event with no usable time simply cannot be a time-based signal."""
        if ev is None:
            return None
        if _get(ev, "type") in EVENT_TYPES:
            out = {k: _get(ev, k) for k in ("type", "id", "title", "detail", "when", "end", "change", "unanswered",
                                             "urgent", "reason", "account", "connector")}
        else:
            kind, data = _get(ev, "kind"), _get(ev, "data") or {}
            if not isinstance(data, dict):
                data = {}
            etype = {"calendar": "calendar.changed" if data.get("change") else "calendar.upcoming",
                     "email": "mail.important", "task": "task.due", "github": "github.notification"}.get(kind)
            if etype is None:
                return None
            out = {"type": etype, "id": _get(ev, "key"), "title": _get(ev, "title"), "detail": _get(ev, "detail"),
                   "when": data.get("when") or data.get("start") or data.get("due") or data.get("received"),
                   "end": data.get("end"), "change": data.get("change"), "unanswered": data.get("unanswered", False),
                   "urgent": data.get("urgent") or _get(ev, "severity") == "warn", "reason": data.get("reason"),
                   "account": data.get("account"), "connector": data.get("connector")}
        out["connector"] = out.get("connector") or (_get(ev, "connector") if not isinstance(ev, dict) or "kind" in ev else None) or connector_id
        return out

    def handles(self, ev: Any) -> bool:
        """True when ``ev`` is one of the kinds this pipeline understands (others pass through untouched)."""
        c = self.coerce(ev)
        return bool(c) and c.get("type") in EVENT_TYPES

    def normalize(self, ev: Any, connector_id: str | None = None) -> dict | None:
        ev = self.coerce(ev, connector_id)
        if ev is None:
            return None
        etype = _get(ev, "type")
        if etype not in EVENT_TYPES:
            return None
        eid = clean(_get(ev, "id"), 200)
        title = clean(_get(ev, "title"))
        if not eid or not title:
            return None
        when = parse_when(_get(ev, "when"), self.tz)
        if etype in ("calendar.upcoming", "calendar.changed", "task.due") and when is None:
            return None
        end = parse_when(_get(ev, "end"), self.tz)
        return {
            "type": etype, "kind": EVENT_TYPES[etype], "connector": clean(_get(ev, "connector") or "connector", 60),
            "account": clean(_get(ev, "account"), 80), "id": eid, "title": title,
            "detail": clean(_get(ev, "detail")), "when": when, "end": end,
            "change": clean(_get(ev, "change"), 20).lower(), "unanswered": bool(_get(ev, "unanswered", False)),
            "urgent": bool(_get(ev, "urgent", False)), "reason": clean(_get(ev, "reason"), 40).lower(),
        }

    # ------------------------------------------------------------ rules

    def _variant(self, it: dict, now: datetime) -> str:
        t = it["type"]
        if t == "calendar.upcoming":
            return it["when"].isoformat()  # a moved meeting is a new variant
        if t == "calendar.changed":
            return f"{it['change']}:{it['when'].isoformat()}"
        if t == "task.due":
            return it["when"].isoformat() + (":late" if it["when"] < now else "")
        return ""

    def _why(self, it: dict, minutes: int | None = None) -> str:
        who = f"{it['connector']}" + (f" ({it['account']})" if it["account"] else "")
        t = it["type"]
        if t == "calendar.upcoming":
            return (f"You connected {who}. This meeting starts in about {minutes} minutes and IRIS gives a "
                    f"heads-up {LEAD_MIN} minutes ahead. Quiet mode or disabling the connector stops it.")
        if t == "calendar.changed":
            return f"You connected {who}. An event in the next day was {it['change'] or 'changed'}; IRIS tells you about changes to what is coming up."
        if t == "mail.important":
            return (f"You connected {who}. This message looks important (known sender, flagged, or marked urgent), "
                    "so IRIS surfaces it instead of making you check the inbox.")
        if t == "task.due":
            return f"You connected {who}. This task is due soon or overdue; IRIS reminds you once per deadline."
        return (f"You connected {who}. GitHub flagged this for you"
                + (f" ({it['reason'].replace('_', ' ')})" if it["reason"] else "") + ".")

    def _signal_for(self, it: dict, now: datetime) -> dict | None:
        """Severity/title for an immediate push, or None (briefing only)."""
        t, when = it["type"], it["when"]
        mins = None
        if t == "calendar.upcoming":
            mins = int((when - now).total_seconds() // 60)
            if mins < -1 or mins > LEAD_MIN:
                return None
            mins = max(mins, 0)
            title = f"{it['title']} in {mins} minutes" if mins else f"{it['title']} is starting"
            sev, detail = "warn", f"{_fmt_time(when.astimezone(self.tz))}: {it['title']}" + (f". {it['detail']}" if it["detail"] else "")
        elif t == "calendar.changed":
            if when - now > timedelta(hours=24) or when < now - timedelta(minutes=5):
                return None
            verb = {"moved": "moved", "cancelled": "cancelled", "new": "added"}.get(it["change"], "changed")
            title, sev = f"{it['title']} {verb}", "warn" if when - now < timedelta(hours=4) else "info"
            detail = f"Now {_fmt_time(when.astimezone(self.tz))}" if it["change"] != "cancelled" else "No longer on your calendar"
        elif t == "mail.important":
            title, sev = f"Important mail: {it['title']}", "warn" if it["urgent"] else "info"
            detail = it["detail"]
        elif t == "task.due":
            delta = when - now
            if delta > timedelta(hours=TASK_SOON_H):
                return None
            title = f"Overdue: {it['title']}" if delta < timedelta(0) else f"Due soon: {it['title']}"
            sev = "warn"
            detail = f"Due {_fmt_time(when.astimezone(self.tz))}" + (f". {it['detail']}" if it["detail"] else "")
        else:  # github
            title = f"GitHub: {it['title']}"
            sev = "warn" if it["reason"] in URGENT_GITHUB or it["urgent"] else "info"
            detail = it["detail"]
        key = f"{it['connector']}:{t}:{it['id']}"
        return {
            "kind": it["kind"], "severity": sev, "key": key, "title": title[:120], "detail": detail[:300],
            "data": {"untrusted": True, "untrusted_source": "connector", "connector": it["connector"],
                     "event_type": t, "why": self._why(it, mins)},
        }

    # ------------------------------------------------------------ intake

    def _prune_seen(self, now_ts: float) -> None:
        ttl = DEDUPE_TTL.total_seconds()
        if len(self._seen) > MAX_SEEN or any(now_ts - v > ttl for v in list(self._seen.values())[:5]):
            self._seen = {k: v for k, v in self._seen.items() if now_ts - v <= ttl}

    def _log(self, it: dict, outcome: str, reason: str) -> None:
        self.decisions.append({"ts": self._clock().astimezone(timezone.utc).isoformat(timespec="seconds"),
                               "key": f"{it['connector']}:{it['type']}:{it['id']}", "outcome": outcome, "reason": reason})

    def ingest(self, events: Iterable[Any], *, connector_id: str | None = None) -> list[dict]:
        """Process one poll's events. Returns the signals published right now."""
        now = self._clock()
        now_ts = time.time()
        items = [i for i in (self.normalize(e, connector_id) for e in events or []) if i]
        first = connector_id is not None and connector_id not in self._baselined
        out: list[dict] = []
        self._prune_seen(now_ts)
        for it in items:
            dkey = f"{it['connector']}|{it['type']}|{it['id']}|{self._variant(it, now)}"
            self._remember_item(it)
            if dkey in self._seen:
                self._log(it, "duplicate", "already reported")
                continue
            self._seen[dkey] = now_ts
            sig = self._signal_for(it, now)
            if sig is None:
                self._log(it, "briefing_only", "not urgent enough to interrupt")
                continue
            if first and it["type"] in BASELINE_TYPES:
                self._log(it, "baseline", "first poll after connecting: recorded, not announced")
                continue
            outcome = self._gate(sig, it, now, now_ts)
            if outcome == "emit":
                self._emit(sig, it, now_ts)
                out.append(sig)
        if connector_id is not None:
            self._baselined.add(connector_id)
        self._save_state()
        return out

    def _gate(self, sig: dict, it: dict, now: datetime, now_ts: float) -> str:
        if self._quiet() or _in_hours(now.astimezone(self.tz).hour, self._quiet_hours()):
            self._held.append((sig, it))
            self._log(it, "held_quiet", "quiet mode / quiet hours: kept for the briefing")
            return "held"
        if sig["severity"] != "warn" and self._busy():
            self._held.append((sig, it))
            self._log(it, "held_busy", "you are busy: non-urgent signal deferred")
            return "held"
        return "emit" if self._within_limits(it, now_ts) else "limited"

    def _within_limits(self, it: dict, now_ts: float) -> bool:
        while self._sent and now_ts - self._sent[0][0] >= 3600:
            self._sent.popleft()
        per_conn = sum(1 for _, c in self._sent if c == it["connector"])
        if len(self._sent) >= self.max_per_hour or per_conn >= self.max_per_connector_hour:
            self._log(it, "rate_limited", "hourly limit reached: folded into the briefing")
            return False
        return True

    def _emit(self, sig: dict, it: dict, now_ts: float) -> None:
        self._sent.append((now_ts, it["connector"]))
        try:
            self._publish_signal(sig)
        except Exception:  # noqa: BLE001 - one bad publish must not stop the poll loop
            log.exception("publishing connector signal failed")
            return
        self._log(it, "emitted", sig["data"]["why"])

    # ------------------------------------------------------------ holds

    def release_held(self) -> list[dict]:
        """Publish held signals that are still relevant once quiet/busy has ended."""
        if not self._held or self._quiet() or _in_hours(self._clock().astimezone(self.tz).hour, self._quiet_hours()):
            return []
        now, now_ts = self._clock(), time.time()
        busy = self._busy()
        keep, out = [], []
        for sig, it in self._held:
            if busy and sig["severity"] != "warn":
                keep.append((sig, it))
                continue
            fresh = self._signal_for(it, now)  # re-evaluate: a held "meeting in 10 min" may be stale
            if fresh is not None and self._within_limits(it, now_ts):
                self._emit(fresh, it, now_ts)
                out.append(fresh)
            elif fresh is None:
                self._log(it, "expired", "no longer relevant after being held")
        self._held = keep
        return out

    # ------------------------------------------------------------ briefing pool

    def _remember_item(self, it: dict) -> None:
        key = f"{it['connector']}|{it['type']}|{it['id']}"
        if it["type"] == "calendar.changed" and it["change"] == "cancelled":
            self._items.pop(f"{it['connector']}|calendar.upcoming|{it['id']}", None)
            self._items.pop(key, None)
            return
        if it["type"] == "calendar.changed":
            key = f"{it['connector']}|calendar.upcoming|{it['id']}"  # same event, new time
        self._items[key] = it
        if len(self._items) > MAX_ITEMS:
            for k in list(self._items)[: len(self._items) - MAX_ITEMS]:
                del self._items[k]

    def _prune_items(self, now: datetime) -> None:
        for k, it in list(self._items.items()):
            t, when = it["type"], it["when"]
            if t.startswith("calendar") and (it["end"] or when) < now - timedelta(hours=1):
                del self._items[k]
            elif t == "mail.important" and when and when < now - MAIL_KEEP:
                del self._items[k]
            elif t == "task.due" and when < now - TASK_OVERDUE_KEEP:
                del self._items[k]
            elif t == "github.notification" and when and when < now - MAIL_KEEP:
                del self._items[k]

    def dismiss(self, connector: str, type_: str, id_: str) -> None:
        self._items.pop(f"{connector}|{type_}|{id_}", None)

    def build_briefing(self, kind: str = "morning", now: datetime | None = None) -> dict:
        """Aggregate what matters. ``kind`` is 'morning' (today) or 'evening' (what is left + tomorrow)."""
        now = (now or self._clock()).astimezone(self.tz)
        self._prune_items(now)
        today: date = now.date()
        day = today if kind == "morning" else today + timedelta(days=1)
        end_of_day = datetime.combine(today, datetime.max.time(), tzinfo=self.tz)
        sections: list[dict] = []

        def local(dt: datetime) -> datetime:
            return dt.astimezone(self.tz)

        events = sorted((i for i in self._items.values() if i["type"].startswith("calendar")
                         and local(i["when"]).date() == day and (kind != "morning" or (i["end"] or i["when"]) >= now)),
                        key=lambda i: i["when"])
        if kind == "evening":
            left = [i for i in self._items.values() if i["type"].startswith("calendar")
                    and local(i["when"]).date() == today and i["when"] >= now]
            if left:
                sections.append(self._section("Still today", sorted(left, key=lambda i: i["when"]), "calendar"))
        if events:
            sections.append(self._section("On today" if kind == "morning" else "Tomorrow", events, "calendar"))

        due_cut = end_of_day if kind == "morning" else end_of_day + timedelta(days=1)
        tasks = sorted((i for i in self._items.values() if i["type"] == "task.due" and i["when"] <= due_cut),
                       key=lambda i: i["when"])
        if tasks:
            sections.append(self._section("Due", tasks, "task", now))
        mail = sorted((i for i in self._items.values() if i["type"] == "mail.important" and i["unanswered"]),
                      key=lambda i: i["when"] or now, reverse=True)
        if mail:
            sections.append(self._section("Unanswered important mail", mail[:5], "email"))
        gh = [i for i in self._items.values() if i["type"] == "github.notification"]
        if gh:
            sections.append(self._section("GitHub", gh[:5], "github"))

        title = "Your day ahead" if kind == "morning" else "Wrapping up the day"
        count = sum(len(s["items"]) for s in sections)
        spoken = self._spoken(title, sections)
        return {"kind": kind, "title": title, "date": today.isoformat(), "sections": sections,
                "count": count, "empty": count == 0, "spoken": spoken,
                "why": ("You asked IRIS to watch your connected accounts. This is a once-a-day summary of "
                        "what is on your calendar, what is due and which important mail is unanswered; "
                        "nothing in it left your machine except the requests to those accounts.")}

    def _section(self, heading: str, items: list[dict], kind: str, now: datetime | None = None) -> dict:
        rows = []
        for i in items:
            when = i["when"].astimezone(self.tz) if i["when"] else None
            text = i["title"]
            if kind == "calendar" and when:
                text = f"{_fmt_time(when)} {i['title']}"
            elif kind == "task" and when:
                text = f"{i['title']}, {'overdue' if now and when < now else 'due ' + _fmt_time(when)}"
            elif kind == "email" and i["detail"]:
                text = f"{i['title']} ({i['detail']})"
            rows.append({"text": text[:200], "connector": i["connector"], "id": i["id"], "type": i["type"]})
        return {"heading": heading, "kind": kind, "items": rows}

    @staticmethod
    def _spoken(title: str, sections: list[dict]) -> str:
        if not sections:
            return "Nothing needs you right now."
        parts = [title + "."]
        for s in sections:
            texts = [r["text"] for r in s["items"][:4]]
            more = len(s["items"]) - len(texts)
            parts.append(f"{s['heading']}: " + "; ".join(texts) + (f"; and {more} more" if more > 0 else "") + ".")
        return " ".join(parts)

    def briefing_card(self, briefing: dict) -> dict:
        lines = [f"{s['heading']}: " + "; ".join(r["text"] for r in s["items"][:3]) for s in briefing["sections"]]
        return {"id": f"briefing-{briefing['kind']}-{briefing['date']}",
                "ts": self._clock().astimezone(timezone.utc).isoformat(timespec="seconds"),
                "level": "info", "kind": "briefing", "title": briefing["title"],
                "body": "\n".join(lines)[:600], "reason": briefing["why"], "why": briefing["why"],
                "briefing": briefing["sections"], "actions": [{"id": "dismiss", "label": "Dismiss"}]}

    # ------------------------------------------------------------ ticking

    async def _call(self, fn: Callable, *a: Any) -> Any:
        res = fn(*a)
        return await res if inspect.isawaitable(res) else res

    async def tick(self) -> dict | None:
        """Release held signals and deliver the morning/evening briefing when due. Never raises."""
        try:
            self.release_held()
            now = self._clock().astimezone(self.tz)
            if self._quiet() or _in_hours(now.hour, self._quiet_hours()):
                return None
            kind = None
            if self.morning_hour <= now.hour < self.evening_hour:
                kind = "morning"
            elif now.hour >= self.evening_hour:
                kind = "evening"
            if kind is None or self._briefed.get(kind) == now.date().isoformat():
                return None
            self._briefed[kind] = now.date().isoformat()
            self._save_state()
            briefing = self.build_briefing(kind, now)
            if briefing["empty"]:
                return None
            await self.deliver(briefing)
            return briefing
        except Exception:  # noqa: BLE001
            log.exception("connector briefing tick failed")
            return None

    async def deliver(self, briefing: dict, mode: str = "card") -> None:
        """``mode``: 'card', 'speak' or 'both'."""
        if mode in ("card", "both") and self._publish_card is not None:
            await self._call(self._publish_card, self.briefing_card(briefing))
        if mode in ("speak", "both") and self._speak is not None:
            await self._call(self._speak, briefing["spoken"])


# --------------------------------------------------------------------------- poll loop

class ConnectorPoller:
    """Polls connectors (anything with ``id`` and ``poll()``) and feeds ``ConnectorSignals``.

    ``source()`` returns the connectors that are connected and allowed right now (the registry decides:
    disabled, needs-reconnect and local-only-blocked connectors are simply not returned). A connector
    whose poll raises is backed off, never retried in a tight loop.
    """

    def __init__(self, signals: ConnectorSignals, source: Callable[[], Iterable[Any]], *, interval: float = 180.0,
                 sleep: Callable[[float], Awaitable[None]] = asyncio.sleep, max_backoff: float = 3600.0):
        self.signals = signals
        self.source = source
        self.interval = interval
        self._sleep = sleep
        self.max_backoff = max_backoff
        self._fail: dict[str, int] = {}
        self._next: dict[str, float] = {}
        self._task: asyncio.Task | None = None

    async def poll_once(self, now: float | None = None) -> int:
        now = time.monotonic() if now is None else now
        total = 0
        try:
            connectors = list(self.source() or [])
        except Exception:  # noqa: BLE001
            log.exception("connector source failed")
            connectors = []
        for c in connectors:
            cid = str(getattr(c, "id", "") or getattr(c, "name", "") or "")
            if not cid or now < self._next.get(cid, 0.0):
                continue
            try:
                res = c.poll()
                events = await res if inspect.isawaitable(res) else res
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001
                n = self._fail[cid] = self._fail.get(cid, 0) + 1
                self._next[cid] = now + min(self.interval * (2 ** n), self.max_backoff)
                log.warning("connector %s poll failed (%s); backing off", cid, type(e).__name__)
                continue
            self._fail.pop(cid, None)
            self._next.pop(cid, None)
            total += len(self.signals.ingest(list(events or []), connector_id=cid))
        await self.signals.tick()
        return total

    def start(self) -> asyncio.Task:
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._run(), name="connector-poller")
        return self._task

    async def _run(self) -> None:
        while True:
            try:
                await self.poll_once()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                log.exception("connector poll cycle failed")
            await self._sleep(self.interval)

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
            self._task = None
