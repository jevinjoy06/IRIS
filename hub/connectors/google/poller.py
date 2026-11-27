"""Proactive signals from Google: meetings starting soon, new important mail, invite changes, and the
connection-health notices (needs reconnect / expiring soon). Replaces the legacy ``GooglePoller`` when the
connector is connected; signal payloads keep the same shape (``kind/severity/key/title/detail/data``).

All text that comes from other people (event titles, senders, subjects, snippets) is only ever placed in
``title/detail/data`` of a signal flagged ``untrusted`` so the proactive engine treats it as private taint.
"""
from __future__ import annotations

import asyncio
import inspect
import json
import logging
import os
import tempfile
from datetime import datetime, timedelta, timezone
from email.utils import parseaddr
from pathlib import Path
from typing import Any, Callable, Iterable

from hub.connectors.google import config as cfg
from hub.connectors.google import gcal, gmailapi, util
from hub.connectors.google.account import GoogleAccount
from hub.connectors.google.errors import ApiFailure, GoogleConnectorError, NeedsReconnect
from hub.integrations import gmail as _legacy_gmail

log = logging.getLogger("iris.google")

MAX_SEEN = 500
BRIEFING_HOUR = 7
RECONNECT_BACKOFF_S = 3600
INVITE_WINDOW_DAYS = 14
Clock = Callable[[], datetime]


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def usable(acct: GoogleAccount) -> bool:
    """Worth polling: connected, or needs a reconnect notice. Not for a never-connected install."""
    try:
        return acct.is_connected() or bool(acct.state.get("needs_reconnect"))
    except Exception:  # noqa: BLE001
        return False


class ConnectorPoller:
    def __init__(self, account: GoogleAccount, publish: Callable[[dict], Any], interval: float = 180, *,
                 clock: Clock = _utcnow, tz=None, lead_minutes: Iterable[int] = (15,),
                 known_contacts: Iterable[str] = (), state_path: Path | str | None = None,
                 briefing_hour: int = BRIEFING_HOUR):
        self.acct, self.publish, self.interval, self.clock, self.tz = account, publish, interval, clock, tz
        self.lead_minutes = sorted(set(lead_minutes))
        self.known = {c.lower() for c in known_contacts}
        self.state_path = Path(state_path) if state_path else account.dir / "poll_state.json"
        self.briefing_hour = briefing_hour
        self._task: asyncio.Task | None = None
        self._state = self._load()

    # ------------------------------------------------------------------ state
    def _load(self) -> dict:
        d: dict[str, Any] = {"mail_seen": [], "mail_baselined": False, "meetings": [], "invites": {},
                             "invites_baselined": False, "briefing_date": None}
        try:
            raw = json.loads(self.state_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                d.update({k: raw[k] for k in d if k in raw})
        except FileNotFoundError:
            pass
        except (OSError, ValueError) as e:
            log.warning("Ignoring unreadable Google poll state (%s)", type(e).__name__)
        return d

    def _save(self) -> None:
        s = self._state
        s["mail_seen"], s["meetings"] = s["mail_seen"][-MAX_SEEN:], s["meetings"][-MAX_SEEN:]
        try:
            self.state_path.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp = tempfile.mkstemp(dir=self.state_path.parent, suffix=".tmp")
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(s, f)
            os.replace(tmp, self.state_path)
        except OSError as e:
            log.warning("Could not save Google poll state: %s", e)

    # ------------------------------------------------------------------ lifecycle
    def start(self) -> asyncio.Task:
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self.run(), name="google-connector-poller")
        return self._task

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None

    def next_delay(self) -> float:
        if self.acct.state.get("needs_reconnect"):
            return max(self.interval, RECONNECT_BACKOFF_S)       # stop hammering Google
        if self.acct.degraded:
            return self.interval * 2
        return self.interval

    async def run(self) -> None:
        while True:
            try:
                await self.poll_once()
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001
                log.warning("Google poll failed: %s", type(e).__name__)
            await asyncio.sleep(self.next_delay())

    async def _emit(self, payload: dict) -> None:
        try:
            res = self.publish(payload)
            if inspect.isawaitable(res):
                await res
        except Exception as e:  # noqa: BLE001
            log.warning("Publishing Google signal failed: %s", type(e).__name__)

    # ------------------------------------------------------------------ polling
    async def poll_once(self) -> list[dict]:
        """One cycle. Never raises for connector problems; returns the signals it published."""
        signals = await asyncio.to_thread(self.poll)
        for s in signals:
            await self._emit(s)
        return signals

    def poll(self) -> list[dict]:
        out = self._health_signals()
        if self.acct.state.get("needs_reconnect") or not self.acct.is_connected():
            self._save()
            return out
        caps = set(self.acct.capabilities())
        steps: list[tuple[str, str, Callable[[], list[dict]]]] = []
        if "calendar_read" in caps:
            steps += [("calendar", "calendar_read", self._meeting_signals), ("invites", "calendar_read", self._invite_signals),
                      ("briefing", "calendar_read", self._briefing_signal)]
        if "gmail_read" in caps:
            steps.append(("mail", "gmail_read", self._mail_signals))
        for name, _cap, fn in steps:
            try:
                out += fn()
            except NeedsReconnect:
                out += self._health_signals()
                break
            except (GoogleConnectorError, ApiFailure) as e:
                log.warning("Google %s poll failed: %s", name, e)
        self._save()
        return out

    # ------------------------------------------------------------------ health notices
    def _health_signals(self) -> list[dict]:
        st = self.acct.state
        out: list[dict] = []
        if st.get("needs_reconnect") and not st.get("reconnect_notified"):
            st.update(reconnect_notified=True)
            out.append({"kind": "system", "severity": "high", "key": f"google:reconnect:{int(self.clock().timestamp() // 86400)}",
                        "title": "Google needs you to sign in again",
                        "detail": "It takes 20 seconds: Settings > Connectors > Google > Reconnect.",
                        "data": {"connector": "google", "action": "reconnect"}})
        elif (not st.get("needs_reconnect") and self.acct.state_name() == "expiring_soon"
              and (self.acct.token_age_days() or 0) < cfg.TESTING_TOKEN_DAYS
              and not st.get("expiring_notified")):
            st.update(expiring_notified=True)
            days = self.acct.status().get("expires_in_days")
            out.append({"kind": "system", "severity": "medium", "key": f"google:expiring:{int(self.clock().timestamp() // 86400)}",
                        "title": "Google sign-in expires soon",
                        "detail": f"Google testing-mode sign-ins last 7 days; yours ends in about {days} day(s). "
                                  "Reconnect from Settings > Connectors > Google to avoid a gap.",
                        "data": {"connector": "google", "action": "reconnect"}})
        return out

    # ------------------------------------------------------------------ calendar
    def _window(self, hours: float) -> list[dict]:
        t0 = self.clock()
        return gcal.search(self.acct, time_min=t0 - timedelta(minutes=1), time_max=t0 + timedelta(hours=hours), max_results=100)

    def _meeting_signals(self) -> list[dict]:
        now = self.clock()
        horizon = max(self.lead_minutes, default=15)
        seen = set(self._state["meetings"])
        out = []
        for ev in self._window(horizon / 60):
            if ev["all_day"] or not ev["start"]:
                continue
            start = datetime.fromisoformat(ev["start"])
            mins = (start - now).total_seconds() / 60
            lead = next((m for m in self.lead_minutes if mins <= m), None)
            if lead is None or mins < 0:
                continue
            key = f"cal:{ev['id']}:{ev['start']}:{lead}"
            if key in seen:
                continue
            self._state["meetings"] += [f"cal:{ev['id']}:{ev['start']}:{m}" for m in self.lead_minutes if m >= lead]
            m = max(0, round(mins))
            out.append({"kind": "calendar", "severity": "high" if m <= 5 else "medium", "key": key,
                        "title": f"{ev['title']} starts in {m} min", "detail": ev.get("location") or "",
                        "data": ev, "untrusted": True})
        return out

    def _invite_signals(self) -> list[dict]:
        now = self.clock()
        params = {"timeMin": util.iso_utc(now), "timeMax": util.iso_utc(now + timedelta(days=INVITE_WINDOW_DAYS)),
                  "singleEvents": "true", "orderBy": "startTime", "maxResults": 250, "showDeleted": "true"}
        items = self.acct.paged("calendar", gcal.EVENTS, params=params, items_key="items", limit=300,
                                capability="calendar_read")
        prev: dict = self._state["invites"]
        snap: dict[str, dict] = {}
        out: list[dict] = []
        baselined = self._state["invites_baselined"]
        for raw in items:
            n = gcal.normalize(raw)
            organizer = n["organizer"] or ""
            if raw.get("status") == "cancelled":
                if baselined and raw.get("id") in prev and prev[raw["id"]].get("status") != "cancelled":
                    out.append(self._invite_sig("cancelled", n, f"{n['title']} was cancelled"))
                snap[raw["id"]] = {"status": "cancelled"}
                continue
            snap[n["id"]] = {"status": "confirmed", "start": n["start"], "end": n["end"], "resp": n["my_response"]}
            if not baselined:
                continue
            old = prev.get(n["id"])
            if old is None and n["my_response"] == "needsAction":
                out.append(self._invite_sig("new", n, f"New invite: {n['title']} from {organizer}"))
            elif old and old.get("status") == "confirmed" and (old.get("start") != n["start"] or old.get("end") != n["end"]):
                out.append(self._invite_sig("moved", n, f"{n['title']} was rescheduled", n["start"]))
        self._state["invites"] = snap
        self._state["invites_baselined"] = True
        return out

    @staticmethod
    def _invite_sig(kind: str, ev: dict, title: str, extra: str = "") -> dict:
        return {"kind": "calendar", "severity": "medium", "key": f"invite:{kind}:{ev['id']}:{extra or ev['start']}",
                "title": title, "detail": ev.get("location") or "",
                "data": {**ev, "change": kind}, "untrusted": True}

    def _briefing_signal(self) -> list[dict]:
        local = self.clock().astimezone(self.tz)
        today = local.date().isoformat()
        if local.hour < self.briefing_hour or self._state["briefing_date"] == today:
            return []
        t0 = local.replace(hour=0, minute=0, second=0, microsecond=0)
        events = gcal.search(self.acct, time_min=t0, time_max=t0 + timedelta(days=1), max_results=50)
        unread = None
        if self.acct.has_capability("gmail_read"):
            try:
                unread = int(self.acct.request("gmail", "GET", "/users/me/labels/INBOX", capability="gmail_read")
                             .get("messagesUnread", 0))
            except GoogleConnectorError:
                unread = None
        self._state["briefing_date"] = today
        timed = [e for e in events if not e["all_day"]]
        head = f"{len(events)} event(s) today" + (f", {unread} unread email(s)." if unread is not None else ".")
        lines = [head] + [f"{datetime.fromisoformat(e['start']).astimezone(self.tz).strftime('%H:%M')} {e['title']}" for e in timed[:5]]
        return [{"kind": "calendar", "severity": "info", "key": f"briefing:{today}", "title": "Morning briefing",
                 "detail": " ".join(lines), "data": {"events": events, "unread_count": unread, "date": today},
                 "untrusted": True}]

    # ------------------------------------------------------------------ mail
    def _is_known(self, sender: str) -> bool:
        return parseaddr(sender)[1].lower() in self.known

    def _mail_signals(self) -> list[dict]:
        msgs = gmailapi.search(self.acct, "is:unread in:inbox", 15)
        seen = set(self._state["mail_seen"])
        new = [m for m in msgs if m["id"] not in seen]
        self._state["mail_seen"] += [m["id"] for m in new]
        if not self._state["mail_baselined"]:
            self._state["mail_baselined"] = True          # existing unread mail is baseline, not news
            return []
        out = []
        for m in new:
            if not (m["is_important"] or self._is_known(m["from"])):
                continue
            out.append({"kind": "email", "severity": "medium" if m["is_important"] else "low", "key": f"mail:{m['id']}",
                        "title": f"Email from {m['from']}: {m['subject']}", "detail": _legacy_gmail.clean_snippet(m["snippet"]),
                        "data": m, "untrusted": True})
        return out
