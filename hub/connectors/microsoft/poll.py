"""Proactive signals from Microsoft 365: upcoming meetings, new important mail (Focused inbox), invite changes.

Uses Graph delta queries for mail and calendar so each poll is cheap. The first poll after connecting is a
silent baseline (no flood of old mail). Signals: {kind, key, severity, title, detail, data, taint}; the text
fields carry third-party strings, so they are fenced (``taint: "private"``) and the router must treat them
as untrusted. Failures degrade: 429 backs off per Retry-After, a revoked sign-in produces ONE "reconnect"
signal then a 1 h back-off, an expired delta token silently re-baselines.
"""
from __future__ import annotations

import logging
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

from hub.connectors.microsoft.connector import MicrosoftConnector, MissingScope, NotConnected, get_connector
from hub.connectors.microsoft.graph import GraphError
from hub.connectors.microsoft import tools as ms_tools

log = logging.getLogger("iris.connectors.microsoft")

MAX_SEEN = 500
MAX_EVENTS = 300
LEAD_MINUTES = (15,)
RECONNECT_BACKOFF_S = 3600
MAIL_DELTA_PAGES = 5


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


class MicrosoftPoller:
    def __init__(self, connector: MicrosoftConnector | None = None, *, clock: Callable[[], datetime] = _utcnow,
                 lead_minutes=LEAD_MINUTES, state: dict | None = None, mono: Callable[[], float] = time.monotonic):
        self._c = connector
        self.clock = clock
        self.mono = mono
        self.lead_minutes = sorted(set(lead_minutes))
        self.state: dict[str, Any] = state if state is not None else {}
        self._backoff_until = 0.0

    @property
    def c(self) -> MicrosoftConnector:
        return self._c or get_connector()

    # -- helpers
    def _seen(self) -> list:
        return self.state.setdefault("seen", [])

    def _mark(self, key: str) -> bool:
        """True the first time ``key`` is seen."""
        s = self._seen()
        if key in s:
            return False
        s.append(key)
        del s[:-MAX_SEEN]
        return True

    @staticmethod
    def _signal(kind: str, key: str, severity: str, title: str, detail: str, data: dict) -> dict:
        return {"kind": kind, "key": key, "severity": severity, "title": title[:160], "detail": detail[:400],
                "data": data, "taint": "private", "source": "microsoft"}

    async def _delta(self, first: str, params: dict | None, stored: str | None) -> tuple[list[dict], str | None]:
        url, p = (stored, None) if stored else (first, params)
        items: list[dict] = []
        for _ in range(MAIL_DELTA_PAGES):
            page = await self.c.graph.get(url, params=p) or {}
            items += [v for v in page.get("value", []) if isinstance(v, dict)]
            if page.get("@odata.deltaLink"):
                return items, page["@odata.deltaLink"]
            nxt = page.get("@odata.nextLink")
            if not nxt:
                return items, None
            url, p = nxt, None
        return items, None          # too many pages: keep what we have, retry next time

    # -- the poll
    async def poll(self) -> list[dict]:
        if self.mono() < self._backoff_until:
            return []
        try:
            self.c.require()
        except NotConnected as e:
            if "sign in again" in str(e) and self._mark("reconnect-needed"):
                self._backoff_until = self.mono() + RECONNECT_BACKOFF_S
                return [self._signal("microsoft_reconnect", "reconnect", "medium",
                                     "Microsoft needs you to sign in again",
                                     "IRIS lost access to Microsoft 365. Reconnect it in Settings; it takes 20 seconds.",
                                     {})]
            return []
        out: list[dict] = []
        granted = self.c.auth.granted_scopes()
        for name, scope, fn in (("calendar", "Calendars.Read", self._poll_meetings),
                                ("invites", "Calendars.Read", self._poll_invites),
                                ("mail", "Mail.Read", self._poll_mail)):
            from hub.connectors.microsoft import config
            if not config.scope_satisfied(scope, granted):
                continue
            try:
                out += await fn()
            except GraphError as e:
                if e.kind == "rate_limited":
                    self._backoff_until = self.mono() + 120
                    break
                if e.kind == "auth":
                    self._backoff_until = self.mono() + RECONNECT_BACKOFF_S
                    if self._mark("reconnect-needed"):
                        out.append(self._signal("microsoft_reconnect", "reconnect", "medium",
                                                "Microsoft needs you to sign in again",
                                                "Reconnect Microsoft 365 in Settings.", {}))
                    break
                if e.status == 410 or e.code in ("syncStateNotFound", "resyncRequired"):
                    self.state.pop(f"{name}_delta", None)       # expired delta token: re-baseline silently
                    continue
                log.info("microsoft poll %s failed: %s", name, e.kind)
            except MissingScope:
                continue
        return out

    async def _poll_meetings(self) -> list[dict]:
        now = self.clock()
        horizon = max(self.lead_minutes) + 5
        start = now.strftime("%Y-%m-%dT%H:%M:%SZ")
        end = (now + timedelta(minutes=horizon)).strftime("%Y-%m-%dT%H:%M:%SZ")
        items, _ = await self.c.graph.paged("/me/calendarView", params={
            "startDateTime": start, "endDateTime": end, "$select": ms_tools.EVENT_SELECT}, limit=25)
        out = []
        for e in items:
            if e.get("isCancelled") or e.get("isAllDay"):
                continue
            try:
                st = datetime.fromisoformat(str((e.get("start") or {}).get("dateTime"))[:19]).replace(tzinfo=timezone.utc)
            except ValueError:
                continue
            mins = (st - now).total_seconds() / 60
            for lead in self.lead_minutes:
                if 0 <= mins <= lead and self._mark(f"m:{e.get('id')}:{st.isoformat()}:{lead}"):
                    item = ms_tools._event_item(e)
                    out.append(self._signal(
                        "microsoft_meeting", f"meeting:{e.get('id')}:{lead}", "high",
                        f"{item['subject']} in {max(1, round(mins))} min", item["location"] or item["organizer"],
                        {"event": item}))
        return out

    async def _poll_mail(self) -> list[dict]:
        stored = self.state.get("mail_delta")
        since = (self.clock() - timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
        items, link = await self._delta(
            "/me/mailFolders/inbox/messages/delta",
            {"$select": "id,subject,from,receivedDateTime,isRead,importance,inferenceClassification,bodyPreview",
             "$filter": f"receivedDateTime ge {since}"}, stored)
        if link:
            self.state["mail_delta"] = link
        if not stored:
            for m in items:                    # baseline: remember, do not announce
                self._mark(f"mail:{m.get('id')}")
            return []
        out = []
        for m in items:
            if "@removed" in m or m.get("isRead"):
                continue
            important = m.get("inferenceClassification") == "focused" or m.get("importance") == "high"
            if important and self._mark(f"mail:{m.get('id')}"):
                item = ms_tools._mail_item(m)
                out.append(self._signal("microsoft_mail", f"mail:{m.get('id')}",
                                        "high" if m.get("importance") == "high" else "medium",
                                        f"New mail from {item['from']}: {item['subject']}", item["preview"],
                                        {"message": item}))
        return out

    async def _poll_invites(self) -> list[dict]:
        stored = self.state.get("invites_delta")
        now = self.clock()
        s, e = now.strftime("%Y-%m-%dT%H:%M:%SZ"), (now + timedelta(days=14)).strftime("%Y-%m-%dT%H:%M:%SZ")
        items, link = await self._delta("/me/calendarView/delta", {"startDateTime": s, "endDateTime": e}, stored)
        if link:
            self.state["invites_delta"] = link
        known: dict = self.state.setdefault("events", {})
        out = []
        for ev in items:
            eid = str(ev.get("id") or "")
            if not eid:
                continue
            if "@removed" in ev:
                prev = known.pop(eid, None)
                if stored and prev:
                    out.append(self._signal("microsoft_invite", f"removed:{eid}", "medium",
                                            f"Event removed: {prev[0]}", "It was deleted or cancelled.", {"id": eid}))
                continue
            item = ms_tools._event_item(ev)
            sig = (item["subject"], item["start"], item["end"], item["cancelled"])
            prev = known.get(eid)
            known[eid] = sig
            if len(known) > MAX_EVENTS:
                known.pop(next(iter(known)))
            if not stored or prev == sig:
                continue                                    # baseline, or nothing changed
            if prev is None:
                if item["is_organizer"]:
                    continue
                out.append(self._signal("microsoft_invite", f"new:{eid}", "medium", f"New invite: {item['subject']}",
                                        f"{item['start']} from {item['organizer']}", {"event": item}))
            elif item["cancelled"]:
                out.append(self._signal("microsoft_invite", f"cancel:{eid}", "medium", f"Cancelled: {item['subject']}",
                                        f"{item['start']}", {"event": item}))
            else:
                out.append(self._signal("microsoft_invite", f"chg:{eid}:{item['start']}", "medium",
                                        f"Event changed: {item['subject']}", f"Now {item['start']} to {item['end']}",
                                        {"event": item, "was": list(prev)}))
        return out
