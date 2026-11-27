"""Background poller turning Google Calendar/Gmail state into proactive signals.

Signal payload: {"kind": "calendar"|"email", "severity", "key", "title", "detail", "data"}.
Everything is injectable (client, publish, clock, tz) and the poller is a clean
no-op when Google is not configured/authorized.
"""
from __future__ import annotations

import asyncio
import inspect
import json
import logging
import os
import tempfile
from datetime import datetime, timedelta, timezone, tzinfo
from email.utils import parseaddr
from pathlib import Path
from typing import Any, Awaitable, Callable, Iterable

from hub import clock
from hub.integrations import calendar as cal
from hub.integrations import gmail
from hub.integrations.google import ApiError, GoogleClient, GoogleError, NotAuthorized, NotConfigured

log = logging.getLogger(__name__)

Publish = Callable[[dict], Any]
Clock = Callable[[], datetime]

BRIEFING_HOUR = 7
MAX_SEEN = 500


def _utcnow() -> datetime:
    return clock.get().now()


class GooglePoller:
    def __init__(
        self,
        client: GoogleClient,
        publish: Publish,
        interval: float = 180,
        *,
        clock: Clock = _utcnow,
        tz: tzinfo | None = None,
        lead_minutes: Iterable[int] = (15,),
        known_contacts: Iterable[str] = (),
        state_path: Path | str | None = None,
        briefing_hour: int = BRIEFING_HOUR,
    ):
        self.client = client
        self.publish = publish
        self.interval = interval
        self.clock = clock
        self.tz = tz
        self.lead_minutes = sorted(set(lead_minutes))
        self.known_contacts = {c.lower() for c in known_contacts}
        self.state_path = Path(state_path) if state_path else client.dir / "poller_state.json"
        self.briefing_hour = briefing_hour
        self._task: asyncio.Task | None = None
        self._state = self._load_state()

    # -- state persistence -------------------------------------------------
    def _load_state(self) -> dict:
        default = {"mail_seen": [], "mail_baselined": False, "meetings": [], "briefing_date": None}
        try:
            data = json.loads(self.state_path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                default.update({k: data[k] for k in default if k in data})
        except FileNotFoundError:
            pass
        except (OSError, ValueError) as e:
            log.warning("Ignoring unreadable poller state %s: %s", self.state_path, e)
        return default

    def _save_state(self) -> None:
        s = self._state
        s["mail_seen"] = s["mail_seen"][-MAX_SEEN:]
        s["meetings"] = s["meetings"][-MAX_SEEN:]
        try:
            self.state_path.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp = tempfile.mkstemp(dir=self.state_path.parent, suffix=".tmp")
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(s, f)
            os.replace(tmp, self.state_path)
        except OSError as e:
            log.warning("Could not save poller state: %s", e)

    # -- lifecycle ---------------------------------------------------------
    @property
    def enabled(self) -> bool:
        return self.client.is_configured() and self.client.is_authorized()

    def start(self) -> asyncio.Task:
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self.run(), name="google-poller")
        return self._task

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None

    async def run(self) -> None:
        while True:
            try:
                await self.poll_once()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("Google poll failed")
            await clock.get().sleep(self.interval)

    async def _emit(self, payload: dict) -> None:
        try:
            res = self.publish(payload)
            if inspect.isawaitable(res):
                await res
        except Exception:
            log.exception("Publishing Google signal failed")

    # -- polling -----------------------------------------------------------
    async def poll_once(self) -> list[dict]:
        """One poll cycle. Returns the signals published. Never raises on missing creds."""
        if not self.enabled:
            self.client.warn_once()
            return []
        signals: list[dict] = []
        try:
            signals += await asyncio.to_thread(self._calendar_signals)
        except (NotAuthorized, NotConfigured) as e:
            self.client.warn_once(str(e))
            return signals
        except ApiError as e:
            log.warning("Calendar poll failed: %s", e)
        try:
            signals += await asyncio.to_thread(self._email_signals)
        except (NotAuthorized, NotConfigured) as e:
            self.client.warn_once(str(e))
        except ApiError as e:
            log.warning("Gmail poll failed: %s", e)
        try:
            briefing = await asyncio.to_thread(self._briefing_signal)
            if briefing:
                signals.append(briefing)
        except GoogleError as e:
            log.warning("Briefing failed: %s", e)
        self._save_state()
        for s in signals:
            await self._emit(s)
        return signals

    # -- calendar ----------------------------------------------------------
    def _calendar_signals(self) -> list[dict]:
        now = self.clock()
        horizon = max(self.lead_minutes, default=15)
        events = cal.events_starting_within(self.client, horizon, now=self.clock)
        seen = set(self._state["meetings"])
        out = []
        for ev in events:
            start = datetime.fromisoformat(ev["start"])
            mins = (start - now).total_seconds() / 60
            # smallest lead bucket that applies, so each (event, start, lead) fires once
            lead = next((l for l in self.lead_minutes if mins <= l), None)
            if lead is None:
                continue
            key = f"cal:{ev['id']}:{ev['start']}:{lead}"
            if key in seen:
                continue
            # mark all larger leads as consumed too
            for l in self.lead_minutes:
                if l >= lead:
                    self._state["meetings"].append(f"cal:{ev['id']}:{ev['start']}:{l}")
            m = max(0, round(mins))
            out.append({
                "kind": "calendar",
                "severity": "high" if m <= 5 else "medium",
                "key": key,
                "title": f"{ev['title']} starts in {m} min",
                "detail": ev.get("location") or ev.get("meet_link") or "",
                "data": ev,
            })
        return out

    # -- email -------------------------------------------------------------
    def _is_known(self, sender: str) -> bool:
        return parseaddr(sender)[1].lower() in self.known_contacts

    def _email_signals(self) -> list[dict]:
        msgs = gmail.unread_summary(self.client, 15)
        seen = set(self._state["mail_seen"])
        new = [m for m in msgs if m["id"] not in seen]
        for m in new:
            self._state["mail_seen"].append(m["id"])
        if not self._state["mail_baselined"]:
            # first ever poll: existing unread mail is baseline, not news
            self._state["mail_baselined"] = True
            return []
        out = []
        for m in new:
            if not (m["is_important"] or self._is_known(m["from"])):
                continue
            out.append({
                "kind": "email",
                "severity": "medium" if m["is_important"] else "low",
                "key": f"mail:{m['id']}",
                "title": f"Email from {m['from']}: {m['subject']}",
                "detail": m["snippet"],
                "data": m,
            })
        return out

    # -- briefing ----------------------------------------------------------
    def _briefing_signal(self) -> dict | None:
        local = self.clock().astimezone(self.tz)
        today = local.date().isoformat()
        if local.hour < self.briefing_hour or self._state["briefing_date"] == today:
            return None
        events = cal.events_for_day(self.client, local)
        unread = gmail.unread_count(self.client)
        self._state["briefing_date"] = today
        timed = [e for e in events if not e["all_day"]]
        lines = [f"{len(events)} event(s) today, {unread} unread email(s)."]
        for e in timed[:5]:
            t = datetime.fromisoformat(e["start"]).astimezone(self.tz).strftime("%H:%M")
            lines.append(f"{t} {e['title']}")
        return {
            "kind": "calendar",
            "severity": "info",
            "key": f"briefing:{today}",
            "title": "Morning briefing",
            "detail": " ".join(lines),
            "data": {"events": events, "unread_count": unread, "date": today},
        }
